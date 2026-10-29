from django.db import models

APPLICATION_TYPES = ["django", "flask", "node", "react"]


class Artifact(models.Model):
    """An already-built, immutable container image. IDs are plain integers (no cross-service FKs)."""

    build_id = models.UUIDField(unique=True)
    application_id = models.BigIntegerField(db_index=True)
    owner_id = models.BigIntegerField(db_index=True)

    image_repository = models.CharField(max_length=255)
    image_tag = models.CharField(max_length=100)
    image_digest = models.CharField(max_length=100)

    commit_sha = models.CharField(max_length=40, db_index=True)
    application_type = models.CharField(max_length=20)
    port = models.PositiveIntegerField()

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"Artifact {self.pk} app={self.application_id} {self.commit_sha}"


class Environment(models.TextChoices):
    DEV = "dev", "Dev"
    PROD = "prod", "Prod"


class DeploymentStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    SYNCING = "SYNCING", "Syncing"
    HEALTHY = "HEALTHY", "Healthy"
    FAILED = "FAILED", "Failed"


class Deployment(models.Model):
    """Current deployment of one application in one environment."""

    application_id = models.BigIntegerField(db_index=True)
    owner_id = models.BigIntegerField(db_index=True)
    environment = models.CharField(max_length=10, choices=Environment.choices)
    artifact = models.ForeignKey(
        Artifact, on_delete=models.PROTECT, related_name="deployments"
    )

    namespace = models.CharField(max_length=63)
    resource_name = models.CharField(max_length=63)
    host = models.CharField(max_length=255)

    status = models.CharField(
        max_length=10,
        choices=DeploymentStatus.choices,
        default=DeploymentStatus.PENDING,
    )
    error_message = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["application_id", "environment"],
                name="unique_deployment_per_app_environment",
            )
        ]

    def __str__(self):
        return f"Deployment {self.pk} app={self.application_id} env={self.environment}"


class DeploymentRevision(models.Model):
    """One entry per deploy attempt; keeps history for a future rollback feature."""

    deployment = models.ForeignKey(
        Deployment, on_delete=models.CASCADE, related_name="revisions"
    )
    artifact = models.ForeignKey(
        Artifact, on_delete=models.PROTECT, related_name="revisions"
    )
    commit_sha = models.CharField(max_length=40)
    image_digest = models.CharField(max_length=100)
    status = models.CharField(
        max_length=10,
        choices=DeploymentStatus.choices,
        default=DeploymentStatus.PENDING,
    )
    error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"Revision {self.pk} of deployment {self.deployment_id}"