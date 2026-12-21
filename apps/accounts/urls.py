from django.urls import path

from .recovery_views import ForgotPasswordView, ManagedResetView, ResetPasswordView, StartFirebaseEmailChangeView

from .views import (
    BrowserCsrfView,
    BrowserLogoutView,
    LoginView,
    LogoutView,
    ProfileView,
    RefreshSessionView,
    SetOperatorPinView,
    VerifyPinView,
)

urlpatterns = [
    path("login/", LoginView.as_view(), name="login"),
    path("refresh/", RefreshSessionView.as_view(), name="refresh-session"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("browser-csrf/", BrowserCsrfView.as_view(), name="browser-csrf"),
    path("browser-logout/", BrowserLogoutView.as_view(), name="browser-logout"),
    path("profile/", ProfileView.as_view(), name="profile"),
    path("forgot-password/", ForgotPasswordView.as_view(), name="forgot-password"),
    path("reset-password/", ResetPasswordView.as_view(), name="reset-password"),
    path("users/<int:user_id>/password-reset/", ManagedResetView.as_view(), name="managed-password-reset"),
    path("change-firebase-email/", StartFirebaseEmailChangeView.as_view(), name="change-firebase-email"),
    path("users/<int:user_id>/change-firebase-email/", StartFirebaseEmailChangeView.as_view(), name="managed-change-firebase-email"),
    path("security-pin/", SetOperatorPinView.as_view(), name="security-pin"),
    path("verify-pin/", VerifyPinView.as_view(), name="verify-pin"),
]
