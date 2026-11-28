import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import jwt
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase

from . import services
from .gitea import GitOperationError
from .models import Artifact, Deployment, DeploymentRevision
from .tasks import RetryableDeployError, deploy_image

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

JWT_ISSUER = "auth-service"
JWT_AUDIENCE = "infraops"


def make_token(user_id, **overrides):
    payload = {
        "user_id": user_id,
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "token_type": "access",
        "exp": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    payload.update(overrides)
    # A claim set to None is removed, to test tokens that lack it.
    payload = {key: value for key, value in payload.items() if value is not None}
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


def task_kwargs(**overrides):
    """Keyword arguments exactly as the Build Service sends them."""
    data = artifact_payload(owner_id=17, request_id="req-1")
    data.update(overrides)
    return data


@override_settings(
    JWT_PUBLIC_KEY=PUBLIC_PEM,
    JWT_ISSUER=JWT_ISSUER,
    JWT_AUDIENCE=JWT_AUDIENCE,
)
class BaseAPITestCase(APITestCase):
    def login(self, user_id, **token_overrides):
        token = make_token(user_id, **token_overrides)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")


class JWTAuthenticationTests(BaseAPITestCase):
    def test_valid_access_token_is_accepted(self):
        self.login(17)
        self.assertEqual(self.client.get("/api/artifacts/").status_code, 200)

    def test_wrong_issuer_is_rejected(self):
        self.login(17, iss="someone-else")
        self.assertEqual(self.client.get("/api/artifacts/").status_code, 401)

    def test_wrong_audience_is_rejected(self):
        self.login(17, aud="another-audience")
        self.assertEqual(self.client.get("/api/artifacts/").status_code, 401)

    def test_missing_issuer_or_audience_is_rejected(self):
        self.login(17, iss=None)
        self.assertEqual(self.client.get("/api/artifacts/").status_code, 401)
        self.login(17, aud=None)
        self.assertEqual(self.client.get("/api/artifacts/").status_code, 401)

    def test_refresh_token_is_rejected(self):
        self.login(17, token_type="refresh")
        self.assertEqual(self.client.get("/api/artifacts/").status_code, 401)

    def test_missing_token_type_is_rejected(self):
        self.login(17, token_type=None)
        self.assertEqual(self.client.get("/api/artifacts/").status_code, 401)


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

        env_patcher = patch("app.services.fetch_env_vars", return_value={})
        self.mock_env = env_patcher.start()
        self.addCleanup(env_patcher.stop)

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
            {
                "namespace.yaml",
                "deployment.yaml",
                "service.yaml",
                "httproute.yaml",
                "secret.yaml",
                "kustomization.yaml",
            },
        )
        self.assertIn(f"image: 3omar0/mates-front@{DIGEST}", kwargs["files"]["deployment.yaml"])
        self.mock_env.assert_called_once_with(42, 17)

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

    def test_env_var_failure_marks_deployment_failed(self):
        self.mock_env.side_effect = services.DeploymentError("Could not reach the Application Service.")
        artifact = create_artifact(owner_id=17)
        self.login(17)

        response = self.deploy(artifact)

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["status"], "FAILED")
        self.assertIn("Application Service", response.data["error_message"])
        self.assertEqual(DeploymentRevision.objects.get().status, "FAILED")
        self.mock_git.assert_not_called()  # nothing is pushed without the env vars

    def test_env_vars_are_rendered_into_secret_and_checksum(self):
        self.mock_env.return_value = {"DB_PASSWORD": "p&ss\"word", "API_URL": "http://x"}
        artifact = create_artifact(owner_id=17)
        self.login(17)

        response = self.deploy(artifact)

        self.assertEqual(response.status_code, 202)
        files = self.mock_git.call_args.kwargs["files"]
        secret = files["secret.yaml"]
        self.assertIn("kind: Secret", secret)
        self.assertIn("name: app-42-env", secret)
        self.assertIn("namespace: app-42-dev", secret)
        self.assertIn('"API_URL": "http://x"', secret)
        self.assertIn('"DB_PASSWORD": "p\\u0026ss\\"word"', secret)
        self.assertIn("  - secret.yaml", files["kustomization.yaml"])

        deployment_yaml = files["deployment.yaml"]
        self.assertIn("envFrom:", deployment_yaml)
        self.assertIn("name: app-42-env", deployment_yaml)
        self.assertIn('value: "3000"', deployment_yaml)
        checksum_line = [l for l in deployment_yaml.splitlines() if "env-checksum" in l]
        self.assertEqual(len(checksum_line), 1)

    def test_empty_env_vars_render_valid_empty_secret(self):
        artifact = create_artifact(owner_id=17)
        self.login(17)

        self.deploy(artifact)

        secret = self.mock_git.call_args.kwargs["files"]["secret.yaml"]
        self.assertTrue(secret.endswith("stringData: {}\n"), secret)

    def test_env_checksum_changes_when_env_vars_change(self):
        artifact = create_artifact(owner_id=17)
        self.login(17)

        self.mock_env.return_value = {"A": "1"}
        self.deploy(artifact)
        first = self.mock_git.call_args.kwargs["files"]["deployment.yaml"]
        self.deploy(artifact)
        same = self.mock_git.call_args.kwargs["files"]["deployment.yaml"]
        self.mock_env.return_value = {"A": "2"}
        self.deploy(artifact)
        changed = self.mock_git.call_args.kwargs["files"]["deployment.yaml"]

        self.assertEqual(first, same)
        self.assertNotEqual(first, changed)


class RedeployTests(BaseAPITestCase):
    def setUp(self):
        patcher = patch("app.services.gitea.commit_manifests", return_value=True)
        self.mock_git = patcher.start()
        self.addCleanup(patcher.stop)

        env_patcher = patch("app.services.fetch_env_vars", return_value={"A": "1"})
        self.mock_env = env_patcher.start()
        self.addCleanup(env_patcher.stop)

        self.artifact = create_artifact(owner_id=17)
        self.login(17)
        first = self.client.post(
            "/api/deployments/",
            {"application_id": 42, "environment": "dev", "artifact_id": self.artifact.pk},
            format="json",
        )
        self.deployment_id = first.data["id"]

    def test_redeploy_rerenders_with_new_env_vars_and_same_artifact(self):
        self.mock_env.return_value = {"A": "2"}

        response = self.client.post(f"/api/deployments/{self.deployment_id}/redeploy/")

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["status"], "SYNCING")
        self.assertEqual(response.data["artifact_id"], self.artifact.pk)
        self.assertEqual(Deployment.objects.count(), 1)
        self.assertEqual(DeploymentRevision.objects.count(), 2)
        self.assertIn('"A": "2"', self.mock_git.call_args.kwargs["files"]["secret.yaml"])
        self.assertEqual(self.mock_git.call_args.kwargs["directory"], "apps/17/42/dev")

    def test_redeploy_failure_returns_502(self):
        self.mock_env.side_effect = services.DeploymentError("Could not reach the Application Service.")

        response = self.client.post(f"/api/deployments/{self.deployment_id}/redeploy/")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["status"], "FAILED")
        self.assertEqual(DeploymentRevision.objects.count(), 2)

    def test_redeploy_other_users_deployment_is_forbidden(self):
        calls_before = self.mock_git.call_count
        self.login(18)

        response = self.client.post(f"/api/deployments/{self.deployment_id}/redeploy/")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.mock_git.call_count, calls_before)

    def test_redeploy_unknown_deployment_is_404(self):
        self.assertEqual(self.client.post("/api/deployments/9999/redeploy/").status_code, 404)

    def test_redeploy_requires_authentication(self):
        self.client.credentials()
        self.assertEqual(
            self.client.post(f"/api/deployments/{self.deployment_id}/redeploy/").status_code, 401
        )


def fake_response(status_code=200, json_body=None, json_error=False):
    response = MagicMock()
    response.status_code = status_code
    if json_error:
        response.json.side_effect = ValueError("not json")
    else:
        response.json.return_value = json_body
    return response


@override_settings(APP_SERVICE_URL="http://application-service:3000/", APP_SERVICE_TOKEN="s3cret")
class FetchEnvVarsTests(TestCase):
    def test_success_calls_internal_endpoint_with_bearer_and_timeout(self):
        body = {"owner_id": 17, "vars": {"A": "1", "_B2": "x"}}
        with patch("app.services.requests.get", return_value=fake_response(200, body)) as get:
            result = services.fetch_env_vars(42, 17)

        self.assertEqual(result, {"A": "1", "_B2": "x"})
        get.assert_called_once_with(
            "http://application-service:3000/internal/applications/42/env/",
            headers={"Authorization": "Bearer s3cret"},
            timeout=10,
        )

    def test_empty_vars_are_valid(self):
        with patch("app.services.requests.get", return_value=fake_response(200, {"owner_id": 17, "vars": {}})):
            self.assertEqual(services.fetch_env_vars(42, 17), {})

    def test_network_error_raises_deployment_error_without_leaking_details(self):
        with patch("app.services.requests.get", side_effect=requests.ConnectionError("boom s3cret")):
            with self.assertRaises(services.DeploymentError) as ctx:
                services.fetch_env_vars(42, 17)
        self.assertNotIn("s3cret", str(ctx.exception))

    def test_timeout_raises_deployment_error(self):
        with patch("app.services.requests.get", side_effect=requests.Timeout()):
            with self.assertRaises(services.DeploymentError):
                services.fetch_env_vars(42, 17)

    def test_non_200_raises_deployment_error(self):
        for code in (401, 404, 500):
            with patch("app.services.requests.get", return_value=fake_response(code, {})):
                with self.assertRaises(services.DeploymentError):
                    services.fetch_env_vars(42, 17)

    def test_invalid_json_raises_deployment_error(self):
        with patch("app.services.requests.get", return_value=fake_response(200, json_error=True)):
            with self.assertRaises(services.DeploymentError):
                services.fetch_env_vars(42, 17)

    def test_owner_mismatch_raises_deployment_error(self):
        with patch("app.services.requests.get", return_value=fake_response(200, {"owner_id": 99, "vars": {"A": "1"}})):
            with self.assertRaises(services.DeploymentError):
                services.fetch_env_vars(42, 17)

    def test_missing_owner_id_is_treated_as_mismatch(self):
        with patch("app.services.requests.get", return_value=fake_response(200, {"vars": {"A": "1"}})):
            with self.assertRaises(services.DeploymentError):
                services.fetch_env_vars(42, 17)

    def test_invalid_key_raises_deployment_error(self):
        for bad_key in ("1ABC", "A-B", "A B", "", "A\n", "A=1"):
            body = {"owner_id": 17, "vars": {bad_key: "x"}}
            with patch("app.services.requests.get", return_value=fake_response(200, body)):
                with self.assertRaises(services.DeploymentError, msg=repr(bad_key)):
                    services.fetch_env_vars(42, 17)

    def test_non_string_value_or_non_dict_vars_raise_deployment_error(self):
        for bad_vars in ({"A": 1}, {"A": None}, ["A=1"], None):
            body = {"owner_id": 17, "vars": bad_vars}
            with patch("app.services.requests.get", return_value=fake_response(200, body)):
                with self.assertRaises(services.DeploymentError, msg=repr(bad_vars)):
                    services.fetch_env_vars(42, 17)

    @override_settings(APP_SERVICE_URL="", APP_SERVICE_TOKEN="")
    def test_not_configured_raises_deployment_error_without_http_call(self):
        with patch("app.services.requests.get") as get:
            with self.assertRaises(services.DeploymentError):
                services.fetch_env_vars(42, 17)
        get.assert_not_called()


class ManifestRenderingTests(TestCase):
    def render(self, env_vars):
        artifact = create_artifact(owner_id=17)
        names = services.build_names(42, "dev")
        context = services.build_context(artifact, "dev", names, env_vars)
        return context, services.render_manifests(context)

    def test_checksum_is_stable_and_order_independent(self):
        first, _ = self.render({"A": "1", "B": "2"})
        second, _ = self.render({"B": "2", "A": "1"})
        third, _ = self.render({"A": "1", "B": "3"})
        self.assertEqual(first["env_checksum"], second["env_checksum"])
        self.assertNotEqual(first["env_checksum"], third["env_checksum"])

    def test_secret_output_is_sorted_and_quotes_keys_and_special_values(self):
        _, files = self.render({"Z": "last", "ON": "yes", "MULTI": "a\nb", "UNI": "caf\u00e9"})
        lines = files["secret.yaml"].splitlines()
        keys = [l.strip().split(":")[0] for l in lines if l.startswith('  "')]
        self.assertEqual(keys, ['"MULTI"', '"ON"', '"UNI"', '"Z"'])
        self.assertIn('"MULTI": "a\\nb"', files["secret.yaml"])
        self.assertIn('"ON": "yes"', files["secret.yaml"])
        self.assertIn('"UNI": "caf\u00e9"', files["secret.yaml"])

    def test_secret_values_never_appear_in_other_manifests(self):
        _, files = self.render({"TOKEN": "super-secret-value"})
        for name, content in files.items():
            if name != "secret.yaml":
                self.assertNotIn("super-secret-value", content, name)


@override_settings(DEFAULT_ENVIRONMENT="dev")
class DeployImageTaskTests(TestCase):
    def setUp(self):
        patcher = patch("app.services.gitea.commit_manifests", return_value=True)
        self.mock_git = patcher.start()
        self.addCleanup(patcher.stop)

        env_patcher = patch("app.services.fetch_env_vars", return_value={"A": "1"})
        self.mock_env = env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def test_task_contract(self):
        from deploy import celery_app

        self.assertEqual(deploy_image.name, "deployments.deploy_image")
        self.assertEqual(celery_app.conf.task_default_queue, "deployment")
        self.assertIn("deployments.deploy_image", celery_app.tasks)

    def test_creates_artifact_and_syncing_deployment(self):
        kwargs = task_kwargs()

        deploy_image(**kwargs)

        artifact = Artifact.objects.get()
        self.assertEqual(str(artifact.build_id), kwargs["build_id"])
        self.assertEqual(artifact.owner_id, 17)
        self.assertEqual(artifact.application_id, 42)
        self.assertEqual(artifact.image_digest, DIGEST)

        deployment = Deployment.objects.get()
        self.assertEqual(deployment.environment, "dev")
        self.assertEqual(deployment.status, "SYNCING")
        self.assertEqual(deployment.artifact_id, artifact.pk)
        self.assertEqual(deployment.owner_id, 17)
        self.assertEqual(DeploymentRevision.objects.get().status, "SYNCING")
        self.mock_env.assert_called_once_with(42, 17)
        self.assertEqual(self.mock_git.call_args.kwargs["directory"], "apps/17/42/dev")

    def test_same_build_id_twice_creates_one_artifact(self):
        kwargs = task_kwargs()

        deploy_image(**kwargs)
        deploy_image(**kwargs)

        self.assertEqual(Artifact.objects.count(), 1)
        self.assertEqual(Deployment.objects.count(), 1)
        self.assertEqual(Deployment.objects.get().status, "SYNCING")

    def test_request_id_is_optional_and_ignored(self):
        kwargs = task_kwargs()
        del kwargs["request_id"]

        deploy_image(**kwargs)

        self.assertEqual(Artifact.objects.count(), 1)

    def test_invalid_payload_is_dropped_without_exception_or_records(self):
        for overrides in (
            {"image_digest": "latest"},
            {"owner_id": 0},
            {"owner_id": "abc"},
            {"application_type": "cobol"},
            {"port": 70000},
            {"build_id": "not-a-uuid"},
        ):
            with self.assertLogs("app.tasks", level="WARNING"):
                result = deploy_image(**task_kwargs(**overrides))
            self.assertIsNone(result)

        self.assertEqual(Artifact.objects.count(), 0)
        self.assertEqual(Deployment.objects.count(), 0)
        self.mock_git.assert_not_called()

    def test_git_failure_raises_retryable_error_and_keeps_failed_state(self):
        self.mock_git.side_effect = GitOperationError("git push failed: boom")

        with self.assertRaises(RetryableDeployError):
            deploy_image(**task_kwargs())

        self.assertEqual(Artifact.objects.count(), 1)
        deployment = Deployment.objects.get()
        self.assertEqual(deployment.status, "FAILED")
        self.assertIn("boom", deployment.error_message)

    def test_env_var_fetch_failure_raises_retryable_error(self):
        self.mock_env.side_effect = services.DeploymentError("Could not reach the Application Service.")

        with self.assertRaises(RetryableDeployError):
            deploy_image(**task_kwargs())

        self.assertEqual(Deployment.objects.get().status, "FAILED")
        self.mock_git.assert_not_called()

    def test_retry_reuses_artifact_and_adds_revision(self):
        kwargs = task_kwargs()
        self.mock_git.side_effect = GitOperationError("git push failed: boom")
        with self.assertRaises(RetryableDeployError):
            deploy_image(**kwargs)

        self.mock_git.side_effect = None
        deploy_image(**kwargs)

        self.assertEqual(Artifact.objects.count(), 1)
        self.assertEqual(Deployment.objects.count(), 1)
        self.assertEqual(Deployment.objects.get().status, "SYNCING")
        self.assertEqual(Deployment.objects.get().error_message, "")
        self.assertEqual(
            list(DeploymentRevision.objects.order_by("id").values_list("status", flat=True)),
            ["FAILED", "SYNCING"],
        )

    def test_artifact_owned_by_someone_else_is_permanent_and_not_retried(self):
        existing = create_artifact(owner_id=18)  # same build_id, different owner
        kwargs = task_kwargs(build_id=str(existing.build_id), owner_id=17)

        with self.assertLogs("app.tasks", level="WARNING"):
            result = deploy_image(**kwargs)

        self.assertIsNone(result)
        self.assertEqual(Artifact.objects.count(), 1)
        self.assertEqual(Deployment.objects.count(), 0)
        self.mock_git.assert_not_called()

    def test_artifact_for_another_application_is_permanent_and_not_retried(self):
        existing = create_artifact(owner_id=17, application_id=42)
        kwargs = task_kwargs(build_id=str(existing.build_id), application_id=99)

        with self.assertLogs("app.tasks", level="WARNING"):
            result = deploy_image(**kwargs)

        self.assertIsNone(result)
        self.assertEqual(Deployment.objects.count(), 0)
        self.mock_git.assert_not_called()

    def test_env_vars_are_rendered_into_secret(self):
        self.mock_env.return_value = {"DB_PASSWORD": "hunter2"}

        deploy_image(**task_kwargs())

        files = self.mock_git.call_args.kwargs["files"]
        self.assertIn('"DB_PASSWORD": "hunter2"', files["secret.yaml"])
        self.assertIn("secretRef", files["deployment.yaml"])

    @override_settings(DEFAULT_ENVIRONMENT="prod")
    def test_uses_default_environment_setting(self):
        deploy_image(**task_kwargs())

        self.assertEqual(Deployment.objects.get().environment, "prod")