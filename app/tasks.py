"""Celery consumer for artifacts published by the Build Service."""

import logging

from celery import shared_task
from django.conf import settings
from django.db import IntegrityError, transaction

from . import services
from .models import Artifact, DeploymentStatus
from .serializers import InternalArtifactSerializer

logger = logging.getLogger(__name__)


class RetryableDeployError(Exception):
    """Raised when a deploy failed for a reason that a later attempt may fix
    (Gitea/Git or Application Service problems)."""


@shared_task(
    name="deployments.deploy_image",
    autoretry_for=(RetryableDeployError,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
    retry_jitter=True,
)
def deploy_image(
    *,
    build_id,
    application_id,
    owner_id,
    image_repository,
    image_tag,
    image_digest,
    commit_sha,
    application_type,
    port,
    request_id=None,  # accepted for tracing only; deduplication uses build_id
):
    serializer = InternalArtifactSerializer(
        data={
            "build_id": build_id,
            "application_id": application_id,
            "owner_id": owner_id,
            "image_repository": image_repository,
            "image_tag": image_tag,
            "image_digest": image_digest,
            "commit_sha": commit_sha,
            "application_type": application_type,
            "port": port,
        }
    )
    if not serializer.is_valid():
        # Retrying cannot fix an invalid payload, so drop the message.
        logger.warning(
            "Ignoring invalid deployments.deploy_image message "
            "(build_id=%s request_id=%s): %s",
            build_id,
            request_id,
            serializer.errors,
        )
        return

    data = dict(serializer.validated_data)
    build_uuid = data.pop("build_id")

    # Idempotent: a duplicate delivery or a retry reuses the existing artifact.
    try:
        with transaction.atomic():
            artifact, _ = Artifact.objects.get_or_create(build_id=build_uuid, defaults=data)
    except IntegrityError:
        # Lost a race with a concurrent delivery of the same build.
        artifact = Artifact.objects.get(build_id=build_uuid)

    try:
        deployment = services.deploy_artifact(
            user_id=data["owner_id"],
            application_id=data["application_id"],
            environment=settings.DEFAULT_ENVIRONMENT,
            artifact_id=artifact.pk,
        )
    except (
        services.ArtifactNotFound,
        services.NotOwner,
        services.ApplicationMismatch,
    ) as exc:
        # Permanent: the same message would fail the same way on every retry.
        logger.warning(
            "Deployment of build %s rejected (request_id=%s): %s", build_uuid, request_id, exc
        )
        return

    if deployment.status == DeploymentStatus.FAILED:
        # deploy_artifact recorded the failure on the deployment/revision and did
        # not raise. Let Celery retry; each attempt adds a DeploymentRevision.
        raise RetryableDeployError(
            f"Deployment {deployment.pk} failed: {deployment.error_message}"
        )

    logger.info(
        "Deployment %s for build %s is %s", deployment.pk, build_uuid, deployment.status
    )