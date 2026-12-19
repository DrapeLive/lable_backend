"""HTTP policy for the isolated local Tally qualification backend."""

from json import loads
from re import fullmatch

from django.conf import settings
from django.http import JsonResponse
from rest_framework.exceptions import APIException

from apps.accounts.authentication import HTTPJWTAuthentication
from apps.items.models import ItemVariant

from .master_sync import ACTUAL_SETUP, PARTIAL_ACTUAL, actual_profile_allowed, financial_year_switch_configured, require_actual_database
from .models import TallySyncRun


_OPTIONAL_REVIEW = {
    "/api/tally/overview/", "/api/tally/connections/", "/api/tally/connector-keys/", "/api/tally/indian-states/",
    "/api/tally/voucher-types/", "/api/tally/stock-masters/", "/api/tally/units/", "/api/tally/gst-registrations/",
    "/api/tally/stock-master-configurations/", "/api/tally/invoice-sync/",
    "/api/items/categories/", "/api/items/variants/all/",
}
_INVOICE = r"/api/orders/invoices/[0-9]+/"
_OPTIONAL_ACTIONS = {"claim_optional_invoice", "recheck_optional_invoice", "report_optional_invoice",
                     "recover_optional_readback", "claim_optional_regularization", "report_optional_regularization"}
_CUSTOMER_REVIEW = {"/api/sync/state/", "/api/tally/overview/", "/api/tally/connections/",
                    "/api/tally/connector-keys/", "/api/tally/groups/", "/api/tally/sync-requests/",
                    "/api/tally/sync-runs/"}
_HOSTED_REVIEW = {
    "/api/tally/agents/", "/api/tally/assignments/", "/api/tally/customer-groups/",
    "/api/tally/customer-mapping/", "/api/tally/customer-migration/", "/api/tally/ledgers/unmatched/",
    "/api/tally/diagnostics/", "/api/tally/incidents/", "/api/tally/management-audit/",
    "/api/tally/stock-masters/", "/api/tally/stock-groups/", "/api/tally/master-sync-status/",
    "/api/tally/stock-master-configurations/", "/api/tally/units/", "/api/tally/voucher-types/",
    "/api/tally/gst-registrations/", "/api/tally/indian-states/", "/api/tally/ledger-sync/", "/api/tally/invoice-sync/",
}
_MASTER_PAGE = r"/api/tally/sync/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/(master-pages|finalize)/"
_LEDGER_DOCUMENT = r"/api/tally/ledgers/[0-9]+/(?:statement|vouchers/[0-9]+)/"
_COMMERCIAL_PREFIXES = ("/api/orders/", "/api/items/", "/api/customers/", "/api/agents/")
_COMMERCIAL_READS = {"/api/auth/profile/", "/api/sync/state/", "/api/sync/changes/", "/api/sync/snapshot/"}
_COMMERCIAL_POSTS = {"/api/auth/verify-pin/", "/api/sync/ws-ticket/", "/api/notification/register-token/",
                     "/api/notification/unregister-token/"}


def _commercial_route(request, baseline):
    path, method = request.path, request.method
    if fullmatch(_INVOICE, path):
        return method in {"GET", "HEAD", "OPTIONS"} or (
            method == "POST" and (baseline.get("optional_sales") or {}).get("prepare") is True
        )
    if path.startswith(_COMMERCIAL_PREFIXES):
        return method in {"GET", "HEAD", "OPTIONS", "POST", "PATCH", "PUT", "DELETE"}
    if method in {"GET", "HEAD", "OPTIONS"}:
        return (path in _COMMERCIAL_READS or path.startswith(("/api/dashboard/", "/api/transports/"))
                or fullmatch(r"/api/tally/invoices/[0-9]+/readiness/", path) is not None)
    return method == "POST" and (path in _COMMERCIAL_POSTS or (
        path == "/api/tally/invoice-sync/" and (baseline.get("optional_sales") or {}).get("prepare") is True
    ))


def _commercial_actor(request, brand_id, *, roles=("ADMIN", "AGENT")):
    try:
        authenticated = HTTPJWTAuthentication().authenticate(request)
    except APIException:
        authenticated = None
    if authenticated is None:
        return JsonResponse({"detail": "Sign in to the test workspace."}, status=401,
                            headers={"WWW-Authenticate": 'Bearer realm="api"'})
    actor, _ = authenticated
    if actor.is_superuser or actor.brand_id != brand_id or actor.role not in roles:
        return JsonResponse({"detail": "This account is outside the test workspace."}, status=403)
    return None


def _object_body(request):
    try:
        data = loads(request.body)
    except (ValueError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _optional_route(request, baseline):
    path, method = request.path, request.method
    connection_path = f"/api/tally/connections/{baseline['connection']}/"
    if method in {"GET", "OPTIONS"}:
        return (path in _OPTIONAL_REVIEW or fullmatch(_INVOICE, path)
                or path == f"{connection_path}accounting-readiness/"
                or fullmatch(r"/api/tally/(invoices/[0-9]+/readiness|invoice-sync/[0-9]+/reconcile)/", path))
    if method == "PATCH":
        return path == connection_path
    return method == "POST" and (path == "/api/tally/invoice-sync/" or fullmatch(_INVOICE, path))


def _hosted_review(request, baseline, financial_approvals):
    path = request.path
    connection_path = f"/api/tally/connections/{baseline['connection']}/"
    if request.GET.get("part") == "vouchers" and fullmatch(r"/api/tally/ledgers/[0-9]+/", path):
        if "POSTED_MOVEMENTS" in financial_approvals:
            return True
        optional = baseline.get("optional_sales") or {}
        request.tally_recent_invoices_only = optional.get("prepare") is True and optional.get("manual_execution") is True
        return request.tally_recent_invoices_only
    if (path in _HOSTED_REVIEW or fullmatch(r"/api/tally/(groups|ledgers|stock-master-configurations)/[0-9]+/", path)
            or fullmatch(r"/api/tally/(?:diagnostics/[0-9a-f]{64}|incidents/[0-9a-f-]{36})/", path)):
        return True
    if path.startswith(connection_path):
        return fullmatch(r"(?:test-authorization|accounting-readiness|optional-voucher-policy|rule-resolver-preview|"
                         r"(?:mapping-rules|tax-ledger-rules)(?:/[0-9]+)?)/", path[len(connection_path):]) is not None
    if fullmatch(r"/api/tally/vouchers/(?:[0-9]+/)?", path):
        return "POSTED_MOVEMENTS" in financial_approvals
    if (path in {"/api/tally/outstanding/summary/", "/api/tally/outstanding/customers/"}
            or fullmatch(r"/api/tally/customers/[0-9]+/outstanding/", path)):
        report = request.GET.get("report")
        return report is None or (report == "financial" and (
            "OUTSTANDING" in financial_approvals or (request.GET.get("part") != "bills"
                                                     and bool(financial_approvals.keys() & {"POSTED_MOVEMENTS", "LEDGER_BALANCE"}))
        ))
    return False


def local_qualification_only(get_response):
    reads = {"/health/", "/api/tally/connector/context/", "/api/tally/connector/workspace/",
             "/api/tally/connector/sync-requests/"}
    review = {"/api/auth/profile/", "/api/customers/", "/api/tally/ledgers/"}
    login = "/api/auth/login/"
    writes = {"/api/tally/sync/start/", "/api/tally/sync/master-checkpoints/", "/api/tally/sync-requests/",
              "/api/tally/device-pairing/", "/api/tally/connector/device-pairing/"}
    fleet_actions = {"enroll", "status", "open", "close", "ack", "actual_master_scope",
                     "start_master", "recover_actual_master"}

    def middleware(request):
        host = request.META.get("HTTP_HOST")
        https_host = getattr(settings, "TALLY_ACTUAL_HTTPS_HOST", "")
        hosted = bool(https_host and host == https_host and request.META.get("HTTP_X_FORWARDED_PROTO") == "https"
                      and request.META.get("HTTP_CF_RAY"))
        if not hosted and (host != "127.0.0.1:8014" or any(key in request.META
                for key in ("HTTP_CF_RAY", "HTTP_CF_CONNECTING_IP", "HTTP_FORWARDED", "HTTP_X_FORWARDED_FOR",
                            "HTTP_X_FORWARDED_HOST", "HTTP_X_FORWARDED_PROTO"))):
            return JsonResponse({"detail": "Use the isolated loopback origin."}, status=403)
        try:
            baseline = require_actual_database()
        except APIException:
            return JsonResponse({"detail": "The isolated qualification database is held."}, status=403)
        if request.method == "GET" and request.path == "/health/":
            return get_response(request)
        if not {"connection", "dataset", "agent", "workspace_revision", "company", "company_guid",
                "endpoint", "components"} <= baseline.keys() or not baseline["components"]:
            return JsonResponse({"detail": "The source identity and independent reference are pending."}, status=403)
        commercial_brand = baseline.get("commercial_testing_brand")
        if type(commercial_brand) is int and financial_year_switch_configured(commercial_brand):
            path, method = request.path, request.method
            if method == "POST" and path == "/api/tally/connector/prepared-masters/":
                return get_response(request)
            if ((method == "GET" and path == "/api/tally/workspaces/")
                    or (method in {"GET", "POST"} and fullmatch(r"/api/tally/workspaces/[1-9][0-9]*/", path))
                    or (method == "POST" and path == f"/api/tally/connections/{baseline['connection']}/fleet/"
                        and _object_body(request).get("action") in ("status", "resume"))):
                denied = _commercial_actor(request, commercial_brand, roles=("ADMIN",))
                return denied if denied is not None else get_response(request)
        if hosted and type(commercial_brand) is int and commercial_brand > 0:
            if request.method == "POST" and request.path == login:
                request.tally_commercial_testing_brand = commercial_brand
                return get_response(request)
            if ((request.method == "POST" and request.path == "/api/tally/assignments/")
                    or (request.method == "DELETE" and fullmatch(r"/api/tally/assignments/[1-9][0-9]*/", request.path))):
                denied = _commercial_actor(request, commercial_brand, roles=("ADMIN",))
                return denied if denied is not None else get_response(request)
            if _commercial_route(request, baseline):
                denied = _commercial_actor(request, commercial_brand)
                return denied if denied is not None else get_response(request)
            image = fullmatch(r"/media/(items/[0-9]+/[a-f0-9]{32}\.(?:jpe?g|png|webp))", request.path)
            if image and request.method in {"GET", "HEAD"} and ItemVariant.objects.filter(
                item__brand_id=commercial_brand, image=image[1],
            ).exists():
                return get_response(request)
        customer_review = request.path in review or fullmatch(r"/api/customers/[0-9]+/", request.path)
        financial_approvals = baseline.get("financial_approvals", {})
        if hosted and request.method == "GET":
            if request.path == "/api/agents/":
                return get_response(request)
            if request.path == "/api/orders/" and request.GET.keys() <= {"customer", "page", "page_size"}:
                customers = request.GET.getlist("customer")
                if len(customers) == 1 and fullmatch(r"[1-9][0-9]{0,17}", customers[0]):
                    request.tally_hosted_customer_history = True
                    return get_response(request)
        if request.method == "GET" and fullmatch(_LEDGER_DOCUMENT, request.path):
            optional = baseline.get("optional_sales") or {}
            if financial_approvals or (optional.get("prepare") is True and optional.get("manual_execution") is True):
                request.tally_statement_components = financial_approvals.keys()
                request.tally_recent_invoices_only = "POSTED_MOVEMENTS" not in financial_approvals
                return get_response(request)
        if hosted and request.method == "GET" and _hosted_review(request, baseline, financial_approvals):
            request.tally_hosted_review = True
            return get_response(request)
        optional = baseline.get("optional_sales")
        optional = optional if isinstance(optional, dict) and optional.get("prepare") is True else {}
        if (hosted and request.method == "PATCH" and baseline.get("profile") == ACTUAL_SETUP
                and optional and not optional.get("job_id")
                and request.path == f"/api/tally/connections/{baseline['connection']}/"):
            request.tally_hosted_invoice_draft = True
            return get_response(request)
        if not hosted and optional and _optional_route(request, baseline):
            return get_response(request)
        if not hosted and request.method == "GET" and (
            fullmatch(r"/api/tally/outstanding/(summary|customers|agents|agent)/", request.path)
            or fullmatch(r"/api/tally/customers/[0-9]+/outstanding/", request.path)
        ):
            if "OUTSTANDING" in financial_approvals or (request.GET.get("report") == "financial"
                and request.GET.get("part") != "bills"
                and financial_approvals.keys() & {"POSTED_MOVEMENTS", "LEDGER_BALANCE"}):
                return get_response(request)
        if request.method == "GET" and (request.path in reads or request.path in _CUSTOMER_REVIEW or customer_review):
            return get_response(request)
        if request.method == "OPTIONS" and (customer_review or request.path in (login, "/api/tally/device-pairing/")):
            return get_response(request)
        if request.method == "POST":
            if hosted and request.path == login:
                data = _object_body(request)
                identity = data.get("email") or data.get("username")
                if isinstance(identity, str) and identity.strip().casefold() == baseline["https_login"].casefold():
                    return get_response(request)
            elif request.path == "/api/tally/connector/fleet/":
                action = _object_body(request).get("action")
                job_id = optional.get("job_id")
                if hosted and action == "queue_actual_master":
                    request.tally_hosted_desktop_sync = True
                    return get_response(request)
                if isinstance(action, str):
                    if action in fleet_actions and (not hosted or action != "enroll"):
                        return get_response(request)
                    from .invoice_setup_verification import ACTIONS
                    from .ledger_voucher_sync import ACTIONS as VOUCHER_ACTIONS

                    if action in ACTIONS or (action in VOUCHER_ACTIONS and hosted and baseline.get("restored_connector") is True):
                        runtime = baseline.get("manual_customer_refresh") or {}
                        if runtime.get("installation") and runtime["installation"] == request.headers.get("X-Tally-Installation"):
                            return get_response(request)
                    if action in _OPTIONAL_ACTIONS and optional.get("manual_execution") is True and not job_id:
                        runtime = baseline.get("manual_customer_refresh") or {}
                        if (runtime.get("installation") and runtime["installation"] == request.headers.get("X-Tally-Installation")
                                and runtime.get("data_directory") and runtime.get("provider_version")):
                            return get_response(request)
                    if action in _OPTIONAL_ACTIONS and type(job_id) is int and job_id > 0:
                        installation = request.headers.get("X-Tally-Installation")
                        if not hosted or (
                            installation and installation == optional.get("installation")
                            and fullmatch(r"[0-9a-f]{64}", str(optional.get("approval_sha256", "")))
                            and optional.get("data_directory") and optional.get("provider_version")
                        ):
                            return get_response(request)
            elif hosted and request.path == "/api/tally/sync/start/":
                data = _object_body(request)
                master = data.get("master_capture")
                if (isinstance(master, dict) and master.get("profile") in PARTIAL_ACTUAL
                        and actual_profile_allowed(baseline, master["profile"])
                        and "financial_capture" not in data):
                    return get_response(request)
            elif match := fullmatch(_MASTER_PAGE, request.path):
                if not hosted or TallySyncRun.objects.filter(
                    sync_id=match[1], connection_id=baseline["connection"], workspace_revision=baseline["workspace_revision"],
                    snapshot__reconciliation__master_capture__source__version__in=PARTIAL_ACTUAL,
                ).exists():
                    return get_response(request)
            elif (request.path == login or request.path in writes
                  or fullmatch(r"/api/tally/connector/sync-requests/[0-9]+/report/", request.path)):
                return get_response(request)
            elif not hosted and financial_approvals and fullmatch(r"/api/tally/sync/[0-9a-f-]{36}/(ledgers|vouchers)/", request.path):
                return get_response(request)
        return JsonResponse({"detail": "This route is held during isolated Tally qualification."}, status=403)

    return middleware
