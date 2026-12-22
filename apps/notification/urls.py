from django.urls import path

from .views import (
    OrderNotificationSettingsView,
    RegisterDeviceTokenView,
    SaveSubscriptionView,
    UnregisterDeviceTokenView,
)

urlpatterns = [
    path("save-subscription/", SaveSubscriptionView.as_view()),
    path("register-token/", RegisterDeviceTokenView.as_view()),
    path("unregister-token/", UnregisterDeviceTokenView.as_view()),
    path("order-notifications/", OrderNotificationSettingsView.as_view(), name="order-notification-settings"),
]
