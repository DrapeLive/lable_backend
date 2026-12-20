from datetime import timedelta

from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import Token

from apps.accounts.authentication import HTTPJWTAuthentication, active_access


class PlatformAccessToken(Token):
    token_type = "platform"
    lifetime = timedelta(hours=1)


class PlatformAuthentication(HTTPJWTAuthentication):
    def get_validated_token(self, raw_token):
        try:
            token = PlatformAccessToken(raw_token)
        except TokenError:
            return super().get_validated_token(raw_token)
        if not (session := token.get("session")) or not active_access(session):
            raise AuthenticationFailed("This session has ended.")
        return token
