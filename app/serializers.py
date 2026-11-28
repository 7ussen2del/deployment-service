from rest_framework import serializers

from .models import (
    APPLICATION_TYPES,
    Artifact,
    Deployment,
    DeploymentRevision,
    Environment,
)


class ArtifactSerializer(serializers.ModelSerializer):
    # Explicit fields so we control validation. The regexes also keep values
    # safe to render into YAML.
    build_id = serializers.UUIDField()
    application_id = serializers.IntegerField(min_value=1)
    image_repository = serializers.RegexField(
        r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$", max_length=255
    )
    image_tag = serializers.RegexField(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$", max_length=100)
    image_digest = serializers.RegexField(r"^sha256:[0-9a-f]{64}$", max_length=100)
    commit_sha = serializers.RegexField(r"^[0-9a-fA-F]{7,40}$", max_length=40)
    application_type = serializers.ChoiceField(choices=APPLICATION_TYPES)
    port = serializers.IntegerField(min_value=1, max_value=65535)

    class Meta:
        model = Artifact
        fields = [
            "id",
            "build_id",
            "application_id",
            "owner_id",
            "image_repository",
            "image_tag",
            "image_digest",
            "commit_sha",
            "application_type",
            "port",
            "created_at",
        ]
        # owner_id is read-only: any value sent by the client is ignored,
        # ownership always comes from the JWT.
        read_only_fields = ["id", "owner_id", "created_at"]


class InternalArtifactSerializer(ArtifactSerializer):
    """Validates the payload of the Build Service's `deployments.deploy_image` message.

    Same field rules as ArtifactSerializer, but owner_id is writable because there
    is no JWT on a Celery message: ownership comes from the Build Service payload.
    """

    owner_id = serializers.IntegerField(min_value=1)

    class Meta(ArtifactSerializer.Meta):
        read_only_fields = ["id", "created_at"]


class DeploymentCreateSerializer(serializers.Serializer):
    application_id = serializers.IntegerField(min_value=1)
    environment = serializers.ChoiceField(choices=Environment.choices)
    artifact_id = serializers.IntegerField(min_value=1)


class DeploymentSerializer(serializers.ModelSerializer):
    artifact_id = serializers.IntegerField(read_only=True)
    commit_sha = serializers.CharField(source="artifact.commit_sha", read_only=True)
    image_digest = serializers.CharField(source="artifact.image_digest", read_only=True)

    class Meta:
        model = Deployment
        fields = [
            "id",
            "application_id",
            "environment",
            "artifact_id",
            "commit_sha",
            "image_digest",
            "namespace",
            "resource_name",
            "host",
            "status",
            "error_message",
            "created_at",
            "updated_at",
        ]


class DeploymentDetailSerializer(DeploymentSerializer):
    artifact = ArtifactSerializer(read_only=True)

    class Meta(DeploymentSerializer.Meta):
        fields = DeploymentSerializer.Meta.fields + ["artifact"]


class DeploymentRevisionSerializer(serializers.ModelSerializer):
    artifact_id = serializers.IntegerField(read_only=True)
    image_tag = serializers.CharField(source="artifact.image_tag", read_only=True)

    class Meta:
        model = DeploymentRevision
        fields = [
            "id",
            "artifact_id",
            "commit_sha",
            "image_tag",
            "image_digest",
            "status",
            "error_message",
            "created_at",
        ]