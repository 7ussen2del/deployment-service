from django.urls import path

from . import views

urlpatterns = [
    path("artifacts/", views.ArtifactListCreateView.as_view()),
    path("artifacts/<int:pk>/", views.ArtifactDetailView.as_view()),
    path("deployments/", views.DeploymentListCreateView.as_view()),
    path("deployments/<int:pk>/", views.DeploymentDetailView.as_view()),
    path("deployments/<int:pk>/revisions/", views.DeploymentRevisionListView.as_view()),
    path("deployments/<int:pk>/redeploy/", views.DeploymentRedeployView.as_view()),
]