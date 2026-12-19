from re import fullmatch

from rest_framework.permissions import BasePermission
from rest_framework.response import Response


class IsAgent(BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.role == "AGENT"


class IsAgentOrAdmin(BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.role in ("AGENT", "ADMIN")


class IsAdmin(BasePermission):
    def has_permission(self, request, view):

        print(f"Role {request.user.role}")
        return request.user.is_authenticated and request.user.role == "ADMIN"


class IsSuperuser(BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.is_superuser


class IsAdminOrSelfAgent(BasePermission):
    def has_permission(self, request, view):
        return request.user and request.user.is_authenticated

    def has_object_permission(self, request, view, obj):
        if request.user.role == "ADMIN":
            return True

        return obj.user == request.user


def admin_business(user):
    """Return the business string for an admin user, or None for non-admins.

    Legacy accounts still store the old "xlapparals" value. Treat any value
    outside the item business choices as unscoped so those admins keep seeing
    their orders instead of an empty list.
    """
    if getattr(user, "role", None) != "ADMIN":
        return None
    return user.business if user.business in ("gents", "kids") else None


def check_admin_pin(request, *, required=False):
    user = request.user
    if required:
        if not user.is_authenticated or not user.is_active or user.role != "ADMIN":
            return Response({"error": "An active administrator is required."}, status=403)
    else:
        if user.is_superuser or user.role == "AGENT":
            return None
        if user.role != "ADMIN":
            return Response({"error": "Forbidden"}, status=403)
    raw_pin = request.data.get("pin")
    if required and (not isinstance(raw_pin, str) or not fullmatch(r"[0-9]{6}", raw_pin)):
        return Response({"error": "Enter your six-digit security PIN."}, status=403)
    if not raw_pin:
        return Response({"error": "PIN is required to delete."}, status=403)
    if not user.check_pin(raw_pin):
        return Response({"error": "Incorrect PIN."}, status=403)
    return None
