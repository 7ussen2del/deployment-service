from django.contrib import admin

from .models import Artifact, Deployment, DeploymentRevision


@admin.register(Artifact)
class ArtifactAdmin(admin.ModelAdmin):
    list_display = ("id", "application_id", "owner_id", "image_repository", "commit_sha", "created_at")
    search_fields = ("commit_sha", "image_repository")


@admin.register(Deployment)
class DeploymentAdmin(admin.ModelAdmin):
    list_display = ("id", "application_id", "owner_id", "environment", "status", "updated_at")
    list_filter = ("environment", "status")


@admin.register(DeploymentRevision)
class DeploymentRevisionAdmin(admin.ModelAdmin):
    list_display = ("id", "deployment", "commit_sha", "status", "created_at")
    list_filter = ("status",)