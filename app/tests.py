import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import override_settings
from rest_framework.test import APITestCase

from .gitea import GitOperationError
from .models import Artifact, Deployment, DeploymentRevision

# Test-only RSA key pair, generated in memory. The service itself only ever holds a public key.
_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = _PRIVATE_KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
PUBLIC_PEM = _PRIVATE_KEY.public_key().public_bytes(
    serialization.Encoding.PEM,
    serialization.PublicFormat.SubjectPublicKeyInfo,
).decode()

DIGEST = "sha256:" + "a" * 64


def make_token(user_id):
    payload = {"user_id": user_id, "exp": datetime.now(timezone.utc) + timedelta(hours=1)}
    return jwt.encode(payload, PRIVATE_PEM, algorithm="RS256")


def artifact_payload(**overrides):
    data = {
        "build_id": str(uuid.uuid4()),
        "application_id": 42,
        "image_repository": "3omar0/mates-front",
        "image_tag": "a82f91c",
        "image_digest": DIGEST,
        "commit_sha": "a82f91c",
        "application_type": "react",
        "port": 3000,
    }
    data.update(overrides)
    return data


def create_artifact(owner_id=17, **overrides):
    data = artifact_payload(**overrides)
    data["build_id"] = uuid.UUID(data["build_id"])
    return Artifact.objects.create(owner_id=owner_id, **data)


@override_settings(JWT_PUBLIC_KEY=PUBLIC_PEM)
class BaseAPITestCase(APITestCase):
    def login(self, user_id):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(user_id)}")


class ArtifactTests(BaseAPITestCase):
    def test_requires_authentication(self):
        response = self.client.get("/api/artifacts/")
        self.assertEqual(response.status_code, 401)

    def test_create_artifact_uses_jwt_user_as_owner(self):
        self.login(17)
        response = self.client.post(
            "/api/artifacts/", artifact_payload(owner_id=999), format="json"
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["owner_id"], 17)
        self.assertEqual(Artifact.objects.get().owner_id, 17)

    def test_duplicate_build_id_returns_409(self):
        self.login(17)
        payload = artifact_payload()
        self.assertEqual(self.client.post("/api/artifacts/", payload, format="json").status_code, 201)
        self.assertEqual(self.client.post("/api/artifacts/", payload, format="json").status_code, 409)

    def test_invalid_digest_is_rejected(self):
        self.login(17)
        response = self.client.post(
            "/api/artifacts/", artifact_payload(image_digest="latest"), format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_retrieve_other_users_artifact_is_forbidden(self):
        artifact = create_artifact(owner_id=17)
        self.login(18)
        response = self.client.get(f"/api/artifacts/{artifact.pk}/")
        self.assertEqual(response.status_code, 403)

    def test_retrieve_own_artifact(self):
        artifact = create_artifact(owner_id=17)
        self.login(17)
        response = self.client.get(f"/api/artifacts/{artifact.pk}/")
        self.assertEqual(response.status_code, 200)

    def test_list_only_returns_own_artifacts_and_filters_by_application(self):
        create_artifact(owner_id=17, application_id=42)
        create_artifact(owner_id=17, application_id=43)
        create_artifact(owner_id=18, application_id=42)

        self.login(17)
        response = self.client.get("/api/artifacts/")
        self.assertEqual(len(response.data), 2)
        self.assertTrue(all(item["owner_id"] == 17 for item in response.data))

        response = self.client.get("/api/artifacts/?application_id=42")
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["application_id"], 42)


class DeploymentTests(BaseAPITestCase):
    def setUp(self):
        patcher = patch("app.services.gitea.commit_manifests", return_value=True)
        self.mock_git = patcher.start()
        self.addCleanup(patcher.stop)

    def deploy(self, artifact, **overrides):
        data = {"application_id": 42, "environment": "dev", "artifact_id": artifact.pk}
        data.update(overrides)
        return self.client.post("/api/deployments/", data, format="json")

    def test_deploy_owned_artifact(self):
        artifact = create_artifact(owner_id=17)
        self.login(17)

        response = self.deploy(artifact)

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["status"], "SYNCING")
        self.assertEqual(response.data["commit_sha"], "a82f91c")
        self.assertEqual(response.data["image_digest"], DIGEST)
        self.assertEqual(response.data["namespace"], "app-42-dev")
        self.assertEqual(response.data["host"], "app-42-dev.devyopsy.local")
        self.assertEqual(DeploymentRevision.objects.count(), 1)

        kwargs = self.mock_git.call_args.kwargs
        self.assertEqual(kwargs["directory"], "apps/17/42/dev")
        self.assertEqual(
            set(kwargs["files"]),
            {"namespace.yaml", "deployment.yaml", "service.yaml", "httproute.yaml", "kustomization.yaml"},
        )
        self.assertIn(f"image: 3omar0/mates-front@{DIGEST}", kwargs["files"]["deployment.yaml"])

    def test_redeploy_updates_same_deployment_and_adds_revision(self):
        first = create_artifact(owner_id=17, commit_sha="a82f91c")
        second = create_artifact(owner_id=17, commit_sha="b71dd21", image_tag="b71dd21")
        self.login(17)

        self.deploy(first)
        response = self.deploy(second)

        self.assertEqual(response.status_code, 202)
        self.assertEqual(Deployment.objects.count(), 1)
        self.assertEqual(Deployment.objects.get().artifact_id, second.pk)

        revisions = self.client.get(f"/api/deployments/{response.data['id']}/revisions/")
        self.assertEqual(revisions.status_code, 200)
        self.assertEqual([r["commit_sha"] for r in revisions.data], ["b71dd21", "a82f91c"])

    def test_deploy_rejected_for_other_users_artifact(self):
        artifact = create_artifact(owner_id=17)
        self.login(18)

        response = self.deploy(artifact)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(Deployment.objects.count(), 0)
        self.mock_git.assert_not_called()

    def test_deploy_rejected_when_application_does_not_match(self):
        artifact = create_artifact(owner_id=17, application_id=42)
        self.login(17)

        response = self.deploy(artifact, application_id=99)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(Deployment.objects.count(), 0)
        self.mock_git.assert_not_called()

    def test_invalid_environment(self):
        artifact = create_artifact(owner_id=17)
        self.login(17)

        response = self.deploy(artifact, environment="staging")

        self.assertEqual(response.status_code, 400)
        self.assertIn("environment", response.data)

    def test_unknown_artifact(self):
        self.login(17)
        response = self.client.post(
            "/api/deployments/",
            {"application_id": 42, "environment": "dev", "artifact_id": 9999},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_git_failure_marks_deployment_failed(self):
        self.mock_git.side_effect = GitOperationError("git push failed: boom")
        artifact = create_artifact(owner_id=17)
        self.login(17)

        response = self.deploy(artifact)

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["status"], "FAILED")
        self.assertIn("boom", response.data["error_message"])
        self.assertEqual(DeploymentRevision.objects.get().status, "FAILED")

    def test_list_and_retrieve_deployments_are_scoped_to_user(self):
        artifact = create_artifact(owner_id=17)
        self.login(17)
        deployment_id = self.deploy(artifact).data["id"]

        response = self.client.get("/api/deployments/?environment=dev")
        self.assertEqual(len(response.data), 1)

        detail = self.client.get(f"/api/deployments/{deployment_id}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["artifact"]["id"], artifact.pk)

        self.login(18)
        self.assertEqual(self.client.get("/api/deployments/").data, [])
        self.assertEqual(self.client.get(f"/api/deployments/{deployment_id}/").status_code, 403)
        self.assertEqual(
            self.client.get(f"/api/deployments/{deployment_id}/revisions/").status_code, 403
        )