import hashlib
import json
import logging
import re

import requests
from django.conf import settings
from django.db import transaction
from jinja2 import Environment as JinjaEnvironment
from jinja2 import FileSystemLoader, StrictUndefined, TemplateError

from . import gitea
from .models import Artifact, Deployment, DeploymentRevision, DeploymentStatus

logger = logging.getLogger(__name__)

# output filename -> template name
MANIFEST_TEMPLATES = {
    "namespace.yaml": "namespace.yaml.j2",
    "deployment.yaml": "deployment.yaml.j2",
    "service.yaml": "service.yaml.j2",
    "httproute.yaml": "httproute.yaml.j2",
    "secret.yaml": "secret.yaml.j2",
    "kustomization.yaml": "kustomization.yaml.j2",
}

ENV_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
APP_SERVICE_TIMEOUT_SECONDS = 10


class DeploymentError(Exception):
    pass


class ArtifactNotFound(DeploymentError):
    pass


class NotOwner(DeploymentError):
    pass


class ApplicationMismatch(DeploymentError):
    pass


# --------------------------------------------------------------------------
# Naming
# --------------------------------------------------------------------------
def build_names(application_id: int, environment: str) -> dict:
    """Single place for deterministic resource naming."""
    resource_name = f"app-{application_id}"
    return {
        "namespace": f"app-{application_id}-{environment}",
        "resource_name": resource_name,
        "host": f"{resource_name}-{environment}.{settings.GITOPS_BASE_DOMAIN}",
    }


def gitops_directory(owner_id: int, application_id: int, environment: str) -> str:
    return f"apps/{owner_id}/{application_id}/{environment}"


# --------------------------------------------------------------------------
# Environment variables (synchronous lookup in the Application Service)
# --------------------------------------------------------------------------
def fetch_env_vars(application_id: int, owner_id: int) -> dict:
    """Read the application's env vars from the Application Service.

    Error messages are stored on the deployment and exposed by the API, so they
    never contain the token, the response body or any variable value.
    """
    if not (settings.APP_SERVICE_URL and settings.APP_SERVICE_TOKEN):
        raise DeploymentError("Application Service is not configured.")

    url = (
        f"{settings.APP_SERVICE_URL.rstrip('/')}"
        f"/internal/applications/{application_id}/env/"
    )
    try:
        response = requests.get(
            url,
            headers={"Authorization": f"Bearer {settings.APP_SERVICE_TOKEN}"},
            timeout=APP_SERVICE_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        raise DeploymentError("Could not reach the Application Service.")

    if response.status_code != 200:
        raise DeploymentError(
            f"Application Service returned HTTP {response.status_code} for env vars."
        )

    try:
        body = response.json()
    except ValueError:
        raise DeploymentError("Application Service returned an invalid response.")
    if not isinstance(body, dict):
        raise DeploymentError("Application Service returned an invalid response.")

    # Fail closed: a missing or different owner_id is a mismatch.
    try:
        response_owner_id = int(body.get("owner_id"))
    except (TypeError, ValueError):
        response_owner_id = None
    if response_owner_id != owner_id:
        raise DeploymentError("Application Service reported a different owner for this application.")

    env_vars = body.get("vars")
    if not isinstance(env_vars, dict):
        raise DeploymentError("Application Service returned invalid env vars.")

    for key, value in env_vars.items():
        if not isinstance(key, str) or not ENV_VAR_NAME_RE.fullmatch(key):
            raise DeploymentError("Application Service returned an invalid env var name.")
        if not isinstance(value, str):
            # Secret.stringData only accepts strings.
            raise DeploymentError(f"Env var {key} must have a string value.")

    return env_vars


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------
def build_context(artifact: Artifact, environment: str, names: dict, env_vars: dict) -> dict:
    """Explicit values only; Django model instances are never passed to Jinja."""
    env_checksum = hashlib.sha256(
        json.dumps(env_vars, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        "owner_id": artifact.owner_id,
        "application_id": artifact.application_id,
        "environment": environment,
        "namespace": names["namespace"],
        "resource_name": names["resource_name"],
        "host": names["host"],
        "image_repository": artifact.image_repository,
        "image_tag": artifact.image_tag,
        "image_digest": artifact.image_digest,
        "commit_sha": artifact.commit_sha,
        "port": artifact.port,
        "gateway_name": settings.GATEWAY_NAME,
        "gateway_namespace": settings.GATEWAY_NAMESPACE,
        "env_vars": env_vars,
        "env_checksum": env_checksum,
    }


def render_manifests(context: dict) -> dict:
    """Returns {filename: rendered YAML}."""
    jinja = JinjaEnvironment(
        loader=FileSystemLoader(str(settings.MANIFEST_TEMPLATES_DIR)),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        autoescape=False,  # YAML, not HTML; inputs are validated by the serializers
    )
    # `tojson` renders env var values as YAML-safe double-quoted strings. Keep
    # non-ASCII characters as-is (JSON \u surrogate pairs are not safe in YAML).
    jinja.policies["json.dumps_kwargs"] = {"sort_keys": True, "ensure_ascii": False}
    return {
        filename: jinja.get_template(template).render(**context)
        for filename, template in MANIFEST_TEMPLATES.items()
    }


# --------------------------------------------------------------------------
# Main flow
# --------------------------------------------------------------------------
def _finish(deployment, revision, status, error=""):
    revision.status = status
    revision.error_message = error
    revision.save(update_fields=["status", "error_message"])

    deployment.status = status
    deployment.error_message = error
    deployment.save(update_fields=["artifact", "status", "error_message", "updated_at"])


def deploy_artifact(*, user_id: int, application_id: int, environment: str, artifact_id: int) -> Deployment:
    """Create/update the deployment and push its manifests to the GitOps repo.

    Returns the Deployment with status SYNCING (push OK) or FAILED (env var lookup
    or push failed).
    """
    try:
        artifact = Artifact.objects.get(pk=artifact_id)
    except Artifact.DoesNotExist:
        raise ArtifactNotFound("Artifact not found.")

    if artifact.owner_id != user_id:
        raise NotOwner("This artifact does not belong to you.")
    if artifact.application_id != application_id:
        raise ApplicationMismatch("Artifact does not belong to the requested application.")

    names = build_names(application_id, environment)

    with transaction.atomic():
        deployment, created = Deployment.objects.select_for_update().get_or_create(
            application_id=application_id,
            environment=environment,
            defaults={
                "owner_id": user_id,
                "artifact": artifact,
                "namespace": names["namespace"],
                "resource_name": names["resource_name"],
                "host": names["host"],
                "status": DeploymentStatus.PENDING,
            },
        )
        if deployment.owner_id != user_id:
            raise NotOwner("This deployment does not belong to you.")

        if not created:
            deployment.status = DeploymentStatus.PENDING
            deployment.error_message = ""
            deployment.save(update_fields=["status", "error_message", "updated_at"])

        revision = DeploymentRevision.objects.create(
            deployment=deployment,
            artifact=artifact,
            commit_sha=artifact.commit_sha,
            image_digest=artifact.image_digest,
            status=DeploymentStatus.PENDING,
        )

    # Git work happens outside the DB transaction so a slow push holds no locks.
    try:
        env_vars = fetch_env_vars(application_id, user_id)
        context = build_context(artifact, environment, names, env_vars)
        files = render_manifests(context)
        gitea.commit_manifests(
            directory=gitops_directory(user_id, application_id, environment),
            files=files,
            message=(
                f"deploy: app {application_id} to {environment} "
                f"({artifact.commit_sha[:12]})"
            ),
        )
    except (gitea.GitOperationError, TemplateError, DeploymentError) as exc:
        logger.warning("Deployment %s failed: %s", deployment.pk, exc)
        _finish(deployment, revision, DeploymentStatus.FAILED, str(exc)[:500])
        return deployment

    # Only now does the deployment point at the new artifact.
    deployment.artifact = artifact
    _finish(deployment, revision, DeploymentStatus.SYNCING)
    return deployment