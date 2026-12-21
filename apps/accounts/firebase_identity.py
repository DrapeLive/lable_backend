"""The Firebase password authority. Uses a separate SDK app from FCM."""

from threading import Lock

import firebase_admin
import requests
from django.conf import settings
from firebase_admin import auth, credentials, exceptions
from rest_framework.exceptions import APIException


class FirebaseUnavailable(APIException):
    status_code = 503
    default_code = "identity_unavailable"
    default_detail = "Sign-in is temporarily unavailable. Please try again."


class FirebaseRejected(Exception):
    pass


_APP_NAME = "stockflow-auth"
_APP_LOCK = Lock()
_BASE_URL = "https://identitytoolkit.googleapis.com/v1"


def firebase_app():
    if not settings.FIREBASE_AUTH_ENABLED:
        raise FirebaseUnavailable()
    with _APP_LOCK:
        try:
            return firebase_admin.get_app(_APP_NAME)
        except ValueError:
            try:
                credential = (
                    credentials.Certificate(settings.FIREBASE_AUTH_CREDENTIALS)
                    if settings.FIREBASE_AUTH_CREDENTIALS else credentials.ApplicationDefault()
                )
                if not settings.FIREBASE_AUTH_EMULATOR_HOST and (
                    credential.project_id and credential.project_id != settings.FIREBASE_PROJECT_ID
                ):
                    raise FirebaseUnavailable()
                return firebase_admin.initialize_app(
                    credential, {"projectId": settings.FIREBASE_PROJECT_ID, "httpTimeout": 8}, name=_APP_NAME,
                )
            except Exception:
                raise FirebaseUnavailable() from None


def _identity_request(operation, payload):
    firebase_app()
    url = f"{_BASE_URL}/accounts:{operation}"
    if settings.FIREBASE_AUTH_EMULATOR_HOST:
        url = f"http://{settings.FIREBASE_AUTH_EMULATOR_HOST}/identitytoolkit.googleapis.com/v1/accounts:{operation}"
    try:
        response = requests.post(
            url, params={"key": settings.FIREBASE_AUTH_API_KEY}, json=payload,
            timeout=(3, 8), allow_redirects=False,
        )
        data = response.json()
    except (requests.RequestException, ValueError):
        raise FirebaseUnavailable() from None
    if not isinstance(data, dict):
        raise FirebaseUnavailable()
    if response.status_code == 200:
        return data
    error = data.get("error")
    reason = error.get("message") if isinstance(error, dict) else None
    if reason in {"INVALID_LOGIN_CREDENTIALS", "INVALID_PASSWORD", "EMAIL_NOT_FOUND", "USER_DISABLED"}:
        raise FirebaseRejected()
    raise FirebaseUnavailable()


def authenticate_password(user, password):
    response = _identity_request("signInWithPassword", {
        "email": user.email, "password": password, "returnSecureToken": True,
    })
    token = response.get("idToken")
    if not isinstance(token, str):
        raise FirebaseUnavailable()
    try:
        claims = auth.verify_id_token(token, app=firebase_app(), check_revoked=True)
    except (auth.RevokedIdTokenError, auth.UserDisabledError, auth.InvalidIdTokenError):
        raise FirebaseRejected() from None
    except (exceptions.FirebaseError, ValueError):
        raise FirebaseUnavailable() from None
    email = claims.get("email")
    provider = claims.get("firebase")
    if (
        claims.get("uid") != user.firebase_uid
        or claims.get("email_verified") is not True
        or not isinstance(email, str) or email.casefold() != user.email.casefold()
        or not isinstance(provider, dict) or provider.get("sign_in_provider") != "password"
        or type(claims.get("auth_time")) is not int
    ):
        raise FirebaseRejected()
    if not session_is_current(user, claims["auth_time"]):
        raise FirebaseRejected()
    return claims["auth_time"]


def get_user(uid):
    try:
        return auth.get_user(uid, app=firebase_app())
    except auth.UserNotFoundError:
        return None
    except (exceptions.FirebaseError, ValueError):
        raise FirebaseUnavailable() from None


def session_is_current(user, auth_time):
    if type(auth_time) is not int or user.firebase_sync_pending:
        return False
    remote = get_user(user.firebase_uid)
    return bool(
        remote and not remote.disabled and remote.email_verified
        and (remote.email or "").casefold() == user.email.casefold()
        # Firebase timestamps have second precision. A sign-in in the same
        # second as a password change must retry with a later auth_time.
        and auth_time * 1000 > (remote.tokens_valid_after_timestamp or 0)
    )


def send_reset(user, continue_url, client_ip):
    remote = get_user(user.firebase_uid)
    if (
        not remote or remote.disabled or not remote.email_verified
        or (remote.email or "").casefold() != user.email.casefold()
    ):
        raise FirebaseRejected()
    _identity_request("sendOobCode", {
        "requestType": "PASSWORD_RESET", "email": user.email, "continueUrl": continue_url,
        "canHandleCodeInApp": False, "returnOobLink": False, "userIp": client_ip,
    })


def create_disabled(uid, email, password):
    try:
        return auth.create_user(
            uid=uid, email=email, password=password, email_verified=True, disabled=True, app=firebase_app(),
        )
    except (auth.EmailAlreadyExistsError, auth.UidAlreadyExistsError, ValueError):
        raise FirebaseRejected() from None
    except exceptions.FirebaseError:
        raise FirebaseUnavailable() from None


def update_user(uid, **changes):
    try:
        return auth.update_user(uid, app=firebase_app(), **changes)
    except (auth.EmailAlreadyExistsError, auth.UserNotFoundError, ValueError):
        raise FirebaseRejected() from None
    except exceptions.FirebaseError:
        raise FirebaseUnavailable() from None


def revoke(uid):
    try:
        auth.revoke_refresh_tokens(uid, app=firebase_app())
    except auth.UserNotFoundError:
        return
    except (exceptions.FirebaseError, ValueError):
        raise FirebaseUnavailable() from None
