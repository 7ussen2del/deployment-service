from rest_framework.permissions import BasePermission


class IsOwner(BasePermission):
    """Object-level check: obj.owner_id must equal the authenticated user's id."""

    def has_object_permission(self, request, view, obj):
        return obj.owner_id == request.user.user_id