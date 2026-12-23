from re import fullmatch

from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.response import Response


OPERATOR_ROLES = ("ADMIN", "SUB_ADMIN")
SCOPED_BUSINESSES = ("gents", "kids")


class IsAgent(BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.role == "AGENT"


class IsAgentOrAdmin(BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.role in (*OPERATOR_ROLES, "AGENT")


class IsAdmin(BasePermission):
    def has_permission(self, request, view):

        return request.user.is_authenticated and request.user.role == "ADMIN"


class IsCompanyOperator(BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.role in OPERATOR_ROLES


class IsSuperuser(BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.is_superuser


class IsAdminOrSelfAgent(BasePermission):
    def has_permission(self, request, view):
        return request.user and request.user.is_authenticated

    def has_object_permission(self, request, view, obj):
        if request.user.role in ("ADMIN", "SUB_ADMIN"):
            return obj.user.brand_id == request.user.brand_id

        return obj.user == request.user


def operator_company(request, required=True):
    """Company scope for an administrator or an authorized sub-administrator.

    Sub-admins are always pinned to their own brand and cannot use the
    ``company`` request parameter to select another tenant.  Admin behaviour
    keeps using the stricter ``admin_company`` helper.
    """
    user = request.user
    if not getattr(user, "is_authenticated", False) or getattr(user, "role", None) not in OPERATOR_ROLES:
        raise PermissionDenied("Administrator access is required.")
    if user.role == "ADMIN":
        from apps.tally.permissions import admin_company

        return admin_company(request, required=required)
    company_id = request.query_params.get("company") or (
        request.data.get("company") if hasattr(request, "data") else None
    )
    if company_id not in (None, ""):
        if str(company_id) != str(user.brand_id):
            raise PermissionDenied("You cannot access another company.")
        try:
            from apps.business.models import Brand

            if not Brand.objects.filter(pk=company_id, is_active=True).exists():
                raise ValidationError({"company": "Unknown company."})
        except (TypeError, ValueError):
            raise ValidationError({"company": "Unknown company."})
    if not user.brand_id or user.brand is None or not user.brand.is_active:
        raise PermissionDenied("Your account is not linked to an active company.")
    return user.brand


def admin_business(user):
    """Return the business string for an admin user, or None for non-admins.

    Legacy accounts still store the old "xlapparals" value. Treat any value
    outside the item business choices as unscoped so those admins keep seeing
    their orders instead of an empty list.
    """
    if getattr(user, "role", None) not in OPERATOR_ROLES:
        return None
    return user.business if user.business in SCOPED_BUSINESSES else None


def check_admin_pin(request, *, required=False):
    user = request.user
    if required:
        if not user.is_authenticated or not user.is_active or user.role != "ADMIN":
            return Response({"error": "An active administrator is required."}, status=403)
    else:
        if user.is_superuser or user.role == "AGENT":
            return None
        if user.role not in OPERATOR_ROLES:
            return Response({"error": "Forbidden"}, status=403)
    raw_pin = request.data.get("pin")
    if required and (not isinstance(raw_pin, str) or not fullmatch(r"[0-9]{6}", raw_pin)):
        return Response({"error": "Enter your six-digit security PIN."}, status=403)
    if not raw_pin:
        return Response({"error": "PIN is required to delete."}, status=403)
    if not user.check_pin(raw_pin):
        return Response({"error": "Incorrect PIN."}, status=403)
    return None
