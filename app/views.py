from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .models import Artifact, Deployment, DeploymentStatus, Environment
from .permissions import IsOwner
from .serializers import (
    ArtifactSerializer,
    DeploymentCreateSerializer,
    DeploymentDetailSerializer,
    DeploymentRevisionSerializer,
    DeploymentSerializer,
)


def _positive_int_param(request, name):
    raw = request.query_params.get(name)
    if raw is None:
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise ValidationError({name: "Must be a positive integer."})
    return int(raw)


# --------------------------------------------------------------------------
# Artifacts
# --------------------------------------------------------------------------
class ArtifactListCreateView(generics.ListCreateAPIView):
    serializer_class = ArtifactSerializer

    def get_queryset(self):
        queryset = Artifact.objects.filter(owner_id=self.request.user.user_id)
        application_id = _positive_int_param(self.request, "application_id")
        if application_id is not None:
            queryset = queryset.filter(application_id=application_id)
        return queryset  # model Meta ordering: newest first

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        conflict = Response(
            {"detail": "An artifact with this build_id already exists."},
            status=status.HTTP_409_CONFLICT,
        )
        if Artifact.objects.filter(build_id=serializer.validated_data["build_id"]).exists():
            return conflict

        try:
            with transaction.atomic():
                serializer.save(owner_id=request.user.user_id)
        except IntegrityError:
            return conflict

        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ArtifactDetailView(generics.RetrieveAPIView):
    queryset = Artifact.objects.all()
    serializer_class = ArtifactSerializer
    permission_classes = [IsAuthenticated, IsOwner]


# --------------------------------------------------------------------------
# Deployments
# --------------------------------------------------------------------------
class DeploymentListCreateView(APIView):
    def get(self, request):
        queryset = Deployment.objects.select_related("artifact").filter(
            owner_id=request.user.user_id
        )

        application_id = _positive_int_param(request, "application_id")
        if application_id is not None:
            queryset = queryset.filter(application_id=application_id)

        environment = request.query_params.get("environment")
        if environment is not None:
            if environment not in Environment.values:
                raise ValidationError({"environment": "Must be 'dev' or 'prod'."})
            queryset = queryset.filter(environment=environment)

        return Response(DeploymentSerializer(queryset, many=True).data)

    def post(self, request):
        serializer = DeploymentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            deployment = services.deploy_artifact(
                user_id=request.user.user_id,
                application_id=data["application_id"],
                environment=data["environment"],
                artifact_id=data["artifact_id"],
            )
        except services.ArtifactNotFound as exc:
            return Response({"artifact_id": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
        except services.ApplicationMismatch as exc:
            return Response({"artifact_id": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
        except services.NotOwner as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)

        deployment = Deployment.objects.select_related("artifact").get(pk=deployment.pk)
        body = DeploymentSerializer(deployment).data

        if deployment.status == DeploymentStatus.SYNCING:
            return Response(body, status=status.HTTP_202_ACCEPTED)
        # GitOps update failed: Git was not updated, so do not report SYNCING.
        return Response(body, status=status.HTTP_502_BAD_GATEWAY)


class DeploymentDetailView(generics.RetrieveAPIView):
    queryset = Deployment.objects.select_related("artifact")
    serializer_class = DeploymentDetailSerializer
    permission_classes = [IsAuthenticated, IsOwner]


class DeploymentRevisionListView(APIView):
    permission_classes = [IsAuthenticated, IsOwner]

    def get(self, request, pk):
        deployment = get_object_or_404(Deployment, pk=pk)
        self.check_object_permissions(request, deployment)

        revisions = deployment.revisions.select_related("artifact").order_by(
            "-created_at", "-id"
        )
        return Response(DeploymentRevisionSerializer(revisions, many=True).data)


class DeploymentRedeployView(APIView):
    """Re-render and push the manifests of the current artifact, e.g. after the
    user changed env vars in the Application Service (no new build needed)."""

    permission_classes = [IsAuthenticated, IsOwner]

    def post(self, request, pk):
        deployment = get_object_or_404(Deployment, pk=pk)
        self.check_object_permissions(request, deployment)

        try:
            deployment = services.deploy_artifact(
                user_id=request.user.user_id,
                application_id=deployment.application_id,
                environment=deployment.environment,
                artifact_id=deployment.artifact_id,
            )
        except (services.ArtifactNotFound, services.ApplicationMismatch) as exc:
            return Response({"artifact_id": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
        except services.NotOwner as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)

        deployment = Deployment.objects.select_related("artifact").get(pk=deployment.pk)
        body = DeploymentSerializer(deployment).data

        if deployment.status == DeploymentStatus.SYNCING:
            return Response(body, status=status.HTTP_202_ACCEPTED)
        # Env var lookup or GitOps update failed: do not report SYNCING.
        return Response(body, status=status.HTTP_502_BAD_GATEWAY)