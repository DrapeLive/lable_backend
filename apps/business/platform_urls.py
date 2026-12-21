from django.contrib.auth.views import PasswordResetConfirmView
from django.urls import include, path
from django.shortcuts import render
from rest_framework.routers import SimpleRouter

from .platform import CompanyViewSet, PlanViewSet, SubAdminView, TenantSubscriptionView
from .payments import PaymentViewSet, PlatformOverview
from .platform_sessions import PlatformSessionView, PlatformTokenView


class LegacyInvitationView(PasswordResetConfirmView):
    def get_user(self, uidb64):
        user = super().get_user(uidb64)
        return user if user and not user.firebase_uid else None

router = SimpleRouter()
router.register("companies", CompanyViewSet)
router.register("plans", PlanViewSet)
router.register("payments", PaymentViewSet)

def invitation_complete(request):
    return render(request, "platform/invitation.html", {"completed": True})


urlpatterns = [
    path("api/platform/session/", PlatformSessionView.as_view(), name="platform-session"),
    path("api/platform/token/", PlatformTokenView.as_view(), name="platform-token"),
    path("api/platform/overview/", PlatformOverview.as_view({"get": "list"}), name="platform-overview"),
    path("api/platform/payments/export/", PaymentViewSet.as_view({"get": "export"}), name="platform-payment-export"),
    path("api/platform/", include(router.urls)),
    path("api/subscription/", TenantSubscriptionView.as_view(), name="tenant-subscription"),
    path("api/sub-admins/", SubAdminView.as_view()),
    path("api/sub-admins/<int:user_id>/", SubAdminView.as_view()),
    path("invite/<uidb64>/<token>/", LegacyInvitationView.as_view(
        template_name="platform/invitation.html", success_url="/invite/complete/",
    ), name="platform-invitation"),
    path("invite/complete/", invitation_complete, name="platform-invitation-complete"),
]
