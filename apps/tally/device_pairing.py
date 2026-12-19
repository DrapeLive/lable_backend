from secrets import compare_digest

from django.conf import settings
from django.db import connection
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from apps.business.datasets import commercial_operation

from . import fleet
from .connection_lifecycle import guid
from .models import TallyAgent, TallyFleetState
from .operating_scope import AccountingAdminWriteMixin, operational_connections
from .permissions import IsTallyAdmin, admin_company
from .scheduling import WorkBlocked, active_request_administrator
from .setup_pairing import issue_setup_code, redeem_setup_code
from .source_reviews import successor_for_invitation


def discovery_pairing_enabled():
    return connection.vendor == "postgresql" and getattr(settings, "TALLY_DISCOVERY_PAIRING_ENABLED", False)


class AdminDevicePairingView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def commercial_brand(self, request):
        if not isinstance(request.data, dict):
            raise ValidationError("Enter the device ID shown in the Windows connector.")
        return super().commercial_brand(request)

    def post(self, request):
        brand = admin_company(request)
        if not active_request_administrator(request.user.pk, brand.pk):
            raise PermissionDenied("An active workspace administrator is required.")
        action = request.data.get("action", "issue")
        if action == "prepare_company":
            selected = guid(request.data.get("company_guid"))
            device = guid(request.data.get("device"))
            if not discovery_pairing_enabled() or not self._commercial_locked.available:
                raise PermissionDenied("Company discovery is unavailable for this workspace.")
            if not selected or not device:
                raise ValidationError("Select the Tally company and identify this device.")
            successor = successor_for_invitation(brand.pk, self._commercial_locked, selected, request.data.get("company_name"))
            return issue_setup_code(brand, request.user, device, self._commercial_locked, company_guid=selected,
                                    successor=successor)
        if discovery_pairing_enabled() and action == "issue" and not operational_connections(brand.pk).exists():
            device = guid(request.data.get("device"))
            if not device or not device.int or not self._commercial_locked.available:
                raise ValidationError("Enter the device ID shown in the Windows connector.")
            return issue_setup_code(brand, request.user, device, self._commercial_locked)

        fleet.require_synthetic()
        connections = list(operational_connections(brand.pk).filter(dataset_observed_guid__isnull=False)[:2])
        state = fleet.state_for(connections[0]) if len(connections) == 1 else None
        if not state:
            raise NotFound("Complete managed fleet setup for the approved company first.")
        if state.pause or not fleet.current_credential(state):
            raise WorkBlocked("Pairing is held for this workspace.")
        if action == "revoke":
            invitation = str(guid(request.data.get("invitation")))
            row = state.installations.get(invitation, {})
            pending = row.get("device") and row.get("invitation")
            unstarted = row.get("paired") and not row.get("window") and not row.get("last_window")
            if not pending and not unstarted:
                raise NotFound("The code or unstarted installation is unavailable for cancellation.")
            del state.installations[invitation]
            state.save(update_fields=["installations"])
            fleet.audit(state, "DEVICE_PAIRING_REVOKED", request.user, enrollment=invitation)
            return Response(status=204)
        device = guid(request.data.get("device"))
        if action != "issue" or not device or not device.int:
            raise ValidationError("Enter the device ID shown in the Windows connector.")
        if any(row.get("installation") == str(device) for row in state.installations.values()):
            raise WorkBlocked("This device is already enrolled. Use the approved recovery.")
        state.installations = {key: row for key, row in state.installations.items()
            if not row.get("device") or not row.get("invitation")
            or (row["expires_at"] > timezone.now().isoformat() and row["attempts"] < 5 and row["device"] != str(device))}
        invite = fleet.enrollment(state, request.user, device=device)
        key = invite["enrollment"]
        return Response({"code": f"sfp1.{state.pk}.{key}.{invite['invitation']}", "invitation": key,
                         "expires_at": state.installations[key]["expires_at"]},
                        status=201, headers={"Cache-Control": "private, no-store"})


class PairingThrottle(SimpleRateThrottle):
    scope = "tally_device_pairing"
    rate = "12/min"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": request.META.get("REMOTE_ADDR", "unknown")}


class RedeemDevicePairingView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [PairingThrottle]

    def post(self, request):
        denied = {"detail": "The pairing code is invalid, expired or no longer available."}
        if not isinstance(request.data, dict):
            return Response(denied, status=403)
        code = request.data.get("code")
        device = guid(request.data.get("device"))
        if isinstance(code, str) and code.startswith("sfp2."):
            if not discovery_pairing_enabled():
                return Response(denied, status=403)
            return redeem_setup_code(request.data, device, denied["detail"])
        fleet.require_synthetic()
        parts = code.split(".", 3) if isinstance(code, str) and len(code) <= 120 else []
        if (len(parts) != 4 or parts[0] != "sfp1" or not device or not device.int
                or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 18
                or not guid(parts[2]) or not 30 <= len(parts[3]) <= 90):
            return Response(denied, status=403)
        _, state_id, key, proof = parts
        brand = TallyFleetState.objects.filter(pk=int(state_id)).values_list("connection__company_id", flat=True).first()
        if brand is None:
            return Response(denied, status=403)
        with commercial_operation(brand):
            state = TallyFleetState.objects.select_for_update().filter(pk=int(state_id), connection__company_id=brand,
                connection_id__in=operational_connections(brand)).first()
            entry = state.installations.get(key, {}) if state and not state.pause and fleet.current_credential(state) else {}
            if not entry.get("device") or not entry.get("invitation") or entry["attempts"] >= 5 or entry["expires_at"] <= timezone.now().isoformat():
                return Response(denied, status=403)
            if (not compare_digest(entry["invitation"], fleet.digest(proof)) or not compare_digest(entry["device"], str(device))):
                entry["attempts"] += 1
                state.save(update_fields=["installations"])
                return Response(denied, status=403)
            agent = TallyAgent.objects.get(pk=state.scope["registration"])
            installed = fleet.enroll(state, agent, {"enrollment": key, "invitation": proof,
                "installation": str(device), "protocol": fleet.PROTOCOL}, device_pairing=True)
            state.installations[key]["paired"] = True
            state.save(update_fields=["installations"])
            return Response({**installed, "token": f"sfit_{state.pk}_{key}_{installed['secret']}",
                             "company_guid": state.scope["company_guid"], "company": state.connection.name,
                             "business": state.connection.company.name},
                            status=201, headers={"Cache-Control": "private, no-store"})


def paired_agent(request, token, *, allow_archived=False):
    from rest_framework.exceptions import AuthenticationFailed

    parts = token.split("_", 3) if len(token) <= 140 else []
    if (len(parts) != 4 or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 18
            or not guid(parts[2]) or not 30 <= len(parts[3]) <= 90):
        raise AuthenticationFailed("Invalid installation token.")
    _, state_id, key, secret = parts
    state = TallyFleetState.objects.select_related("connection__company", "connection__dataset").filter(pk=int(state_id)).first()
    entry = state.installations.get(key, {}) if state else {}
    if (not entry.get("paired") or entry.get("revoked") or not entry.get("secret")
            or not compare_digest(entry["secret"], fleet.digest(secret))
            or request.headers.get("X-Tally-Installation") != key
            or request.headers.get("X-Tally-Installation-Key") != secret):
        raise AuthenticationFailed("Invalid or revoked installation token.")
    archived = False
    if allow_archived and request.method == "GET" and request.query_params.get("sync_status") != "true":
        from . import company_onboarding
        from .master_sync import financial_year_switch_configured

        technical = state.connection
        approved = (company_onboarding.governed(technical.pk) if company_onboarding.enabled()
                    else financial_year_switch_configured(technical.company_id))
        archived = (approved and technical.is_enabled
                    and not technical.retired_at and technical.status != "DISABLED" and technical.dataset_id
                    and technical.dataset.status == "ARCHIVED" and state.pause.get("purpose") == "RETIREMENT")
    if (not fleet.current_credential(state, historical=archived)
            or not archived and not operational_connections(state.scope["brand"]).filter(pk=state.connection_id).exists()):
        raise AuthenticationFailed("Invalid or revoked installation token.")
    return TallyAgent.objects.select_related("connection__company").filter(pk=state.scope["registration"],
        is_active=True, revoked_at__isnull=True).first()
