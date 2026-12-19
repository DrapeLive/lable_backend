from django.urls import path

from .views import (
    BrowserCsrfView,
    BrowserLogoutView,
    ForgotPasswordView,
    LoginView,
    LogoutView,
    ProfileView,
    RefreshSessionView,
    ResetPasswordView,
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
    path("security-pin/", SetOperatorPinView.as_view(), name="security-pin"),
    path("verify-pin/", VerifyPinView.as_view(), name="verify-pin"),
]
