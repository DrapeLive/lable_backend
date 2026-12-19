from django.utils import timezone
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed

from .models import TallyAgent, TallyConnectorApiKey


class TallyAgentAuthentication(BaseAuthentication):
    allow_preparation = False
    allow_archived_workspace = False

    def authenticate_header(self, request):
        return "Bearer"

    def authenticate(self, request):
        token = _bearer_token(request)
        if token is not None and token.startswith("sfit_"):
            from .device_pairing import paired_agent

            agent = paired_agent(request, token, allow_archived=self.allow_archived_workspace)
            if agent is None or not agent.company.is_active:
                raise AuthenticationFailed("Invalid or revoked installation token.")
            request.tally_paired_installation = True
            TallyAgent.objects.filter(pk=agent.pk).update(last_seen_at=timezone.now())
            return (None, agent)
        if token is None or not token.startswith("sfat_"):
            return None

        prefix = self._prefix(token)
        if not prefix:
            raise AuthenticationFailed("Invalid agent token.")

        agent = (
            TallyAgent.objects.select_related("connection__company")
            .filter(token_prefix=prefix, is_active=True)
            .first()
        )
        if agent is None or not agent.company.is_active or not agent.check_token(token):
            raise AuthenticationFailed("Invalid agent token.")
        if agent.is_preparation_only and not self.allow_preparation:
            raise AuthenticationFailed("This connector credential is restricted to identity verification.")
        if not agent.connection.is_enabled or agent.connection.retired_at is not None or agent.connection.status == "DISABLED":
            raise AuthenticationFailed("Tally connection is disabled.")

        TallyAgent.objects.filter(pk=agent.pk).update(last_seen_at=timezone.now())
        return (None, agent)

    @staticmethod
    def _prefix(token):
        parts = token.split("_", 2)
        if len(parts) != 3 or parts[0] != "sfat" or not parts[1]:
            return ""
        return parts[1]


class TallyObservationAuthentication(TallyAgentAuthentication):
    allow_preparation = True


class TallyWorkspaceAuthentication(TallyObservationAuthentication):
    allow_archived_workspace = True


class TallyApiKeyAuthentication(BaseAuthentication):
    def authenticate_header(self, request):
        return "Bearer"

    def authenticate(self, request):
        token = request.headers.get("X-Api-Key") or _bearer_token(request)
        if not token or not token.startswith("sfk_"):
            return None

        prefix = self._prefix(token)
        if not prefix:
            raise AuthenticationFailed("Invalid API key.")

        api_key = (
            TallyConnectorApiKey.objects.select_related("company")
            .filter(key_prefix=prefix)
            .first()
        )
        if api_key is None or not api_key.company.is_active or not api_key.check_key(token):
            raise AuthenticationFailed("Invalid or expired API key.")

        TallyConnectorApiKey.objects.filter(pk=api_key.pk).update(
            last_used_at=timezone.now()
        )
        return (None, api_key)

    @staticmethod
    def _prefix(token):
        parts = token.split("_", 2)
        if len(parts) != 3 or parts[0] != "sfk" or not parts[1]:
            return ""
        return parts[1]


def _bearer_token(request):
    parts = get_authorization_header(request).split()
    if not parts or parts[0].lower() != b"bearer" or len(parts) != 2:
        return None
    try:
        return parts[1].decode()
    except UnicodeError:
        raise AuthenticationFailed("Invalid authorization token.")
