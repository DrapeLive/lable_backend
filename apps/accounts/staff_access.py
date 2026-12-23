"""Access policy for company sub-admins.

Permissions are stored on the user as a JSON matrix and are read from the
database for every request.  A sub-admin therefore loses or gains access as
soon as an administrator saves a change; no new token is required.
"""

from functools import wraps

from rest_framework.exceptions import APIException
from rest_framework.permissions import BasePermission


MODULE_ACTIONS = {
    "customers": ("view", "create", "edit", "delete"),
    "agents": ("view", "create", "edit", "delete"),
    "stock": ("view", "create", "edit", "delete"),
    "orders": ("view", "create", "edit", "delete"),
    "reports": ("view",),
}
ADMIN_ONLY_MODULES = frozenset({"reports"})
MODULES = tuple(MODULE_ACTIONS)


def empty_permissions():
    return {
        module: {action: False for action in actions}
        for module, actions in MODULE_ACTIONS.items()
    }


def full_permissions():
    return {
        module: {action: True for action in actions}
        for module, actions in MODULE_ACTIONS.items()
    }


def normalize_permissions(value, *, strict=False):
    """Return a complete, validated permission matrix.

    With ``strict=True`` unknown modules/actions and non-boolean values raise
    ``ValueError``.  Non-strict mode is used when reading persisted data so a
    legacy or hand-edited value can never break authentication.
    """

    def fail(message):
        if strict:
            raise ValueError(message)
        return empty_permissions()

    if value is None:
        result = empty_permissions()
    elif not isinstance(value, dict):
        return fail("Access permissions must be an object.")
    else:
        unknown_modules = sorted(set(value) - set(MODULE_ACTIONS))
        if unknown_modules and strict:
            return fail(f"Unknown access area: {unknown_modules[0]}.")
        result = empty_permissions()
        for module, actions in MODULE_ACTIONS.items():
            if module in ADMIN_ONLY_MODULES:
                if strict and module in value:
                    return fail(f"Unknown access area: {module}.")
                continue
            raw = value.get(module)
            if raw is None:
                continue
            if not isinstance(raw, dict):
                return fail(f"Permissions for {module} must be an object.")
            unknown_actions = sorted(set(raw) - set(actions))
            if unknown_actions and strict:
                return fail(
                    f"Unknown permission for {module}: {unknown_actions[0]}."
                )
            for action in actions:
                if action not in raw:
                    continue
                if type(raw[action]) is not bool:
                    return fail(
                        f"Permission {module}.{action} must be true or false."
                    )
                result[module][action] = raw[action]

    # Write access is meaningless without view access.  Normalise it so the
    # API, database and app always agree.
    for module, actions in MODULE_ACTIONS.items():
        allowed = result[module]
        if any(allowed[action] for action in actions if action != "view"):
            allowed["view"] = True
    return result


def permissions_for(user):
    """Return the effective permission matrix for any authenticated user."""

    if not getattr(user, "is_authenticated", False):
        return empty_permissions()
    if getattr(user, "is_superuser", False) or getattr(user, "role", None) == "ADMIN":
        return full_permissions()
    if getattr(user, "role", None) == "SUB_ADMIN":
        return normalize_permissions(getattr(user, "subadmin_permissions", None))
    return empty_permissions()


def can(user, module, action):
    if module not in MODULE_ACTIONS or action not in MODULE_ACTIONS[module]:
        return False
    return permissions_for(user)[module][action]


def can_any(user, *requirements):
    """``requirements`` are ``"module.action"`` strings (OR semantics)."""

    for requirement in requirements:
        try:
            module, action = requirement.split(".", 1)
        except (AttributeError, ValueError):
            continue
        if can(user, module, action):
            return True
    return False


class StaffPermissionDenied(APIException):
    status_code = 403
    default_code = "staff_permission_denied"

    def __init__(self, detail=None):
        super().__init__(
            detail
            if detail is not None
            else {
                "detail": "Your administrator has not granted access to this action.",
                "code": self.default_code,
            },
            code=self.default_code,
        )


def enforce_staff_access(request, rules):
    """Enforce an OR-list of ``module.action`` requirements for sub-admins.

    Admins and agents are untouched; agent access is governed by the existing
    role and object rules.  A sub-admin with no matching permission receives a
    403 with a stable ``staff_permission_denied`` code.
    """

    user = request.user
    if getattr(user, "role", None) != "SUB_ADMIN":
        return
    options = tuple(rules or ())
    if not options or not can_any(user, *options):
        raise StaffPermissionDenied()


class ExcludeSubAdmin(BasePermission):
    """Deny company sub-admins (used by API-only and admin-only surfaces)."""

    def has_permission(self, request, view):
        return getattr(request.user, "role", None) != "SUB_ADMIN"


def staff_access(*rules):
    """Decorate a function-based DRF view with sub-admin access rules."""

    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            enforce_staff_access(request, rules)
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


class StaffAccessMixin:
    """Apply explicit sub-admin rules to a DRF view or viewset.

    Subclasses declare ``staff_access_rules``.  Keys may be viewset action
    names (preferred) or uppercase HTTP methods for plain APIViews.  For a
    sub-admin, an action/method with no rule is denied (fail closed).
    """

    staff_access_rules = None

    def staff_access_for_request(self):
        rules = self.staff_access_rules
        if not rules:
            return ()
        action = getattr(self, "action", None)
        if action and action in rules:
            return rules[action]
        try:
            method = self.request.method.upper()
        except AttributeError:
            return ()
        return rules.get(method, ())

    def check_permissions(self, request):
        super().check_permissions(request)
        enforce_staff_access(request, self.staff_access_for_request())
