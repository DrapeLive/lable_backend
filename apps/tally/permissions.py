from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import BasePermission

from apps.business.models import Brand

from .models import TallyAgent, TallyConnectorApiKey


class IsTallyAgent(BasePermission):
    message = "A valid Tally agent token is required."

    def has_permission(self, request, view):
        return isinstance(request.auth, TallyAgent) and request.auth.is_active


class IsTallyConnector(BasePermission):
    message = "A valid Tally agent token or API key is required."

    def has_permission(self, request, view):
        auth = request.auth
        if isinstance(auth, TallyAgent):
            return auth.is_active
        return isinstance(auth, TallyConnectorApiKey) and auth.is_active


class IsTallyAdmin(BasePermission):
    message = "Admin access is required."

    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.role == "ADMIN")


def user_company_id(company):
    return getattr(company, "id", None)


def admin_company(request, required=True):
    if not request.user.is_authenticated or request.user.role != "ADMIN":
        raise PermissionDenied("Admin access is required.")

    company_id = request.query_params.get("company") or request.data.get("company")
    user_company = request.user.brand

    if company_id:
        try:
            company = Brand.objects.get(pk=company_id)
        except (Brand.DoesNotExist, ValueError, TypeError):
            raise ValidationError({"company": "Unknown company."})
        if not request.user.is_superuser and user_company_id(user_company) != company.id:
            raise PermissionDenied("You cannot access another company.")
        return company

    if user_company is not None:
        return user_company

    if request.user.is_superuser:
        active = list(Brand.objects.filter(is_active=True).order_by("id")[:2])
        if len(active) == 1:
            return active[0]
        if not required:
            return None
        raise ValidationError(
            {"company": "Select a company with the company query parameter."}
        )

    raise PermissionDenied("Your admin account is not linked to a company.")
