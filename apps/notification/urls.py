from django.urls import path

from .views import (
    OrderNotificationSettingsView,
    RegisterDeviceTokenView,
    SaveSubscriptionView,
    UnregisterDeviceTokenView,
)

from .whatsapp import WhatsAppConfigurationView, whatsapp_webhook

urlpatterns = [
    path("whatsapp/", WhatsAppConfigurationView.as_view()),
    path("whatsapp/webhook/", whatsapp_webhook),
    path("save-subscription/", SaveSubscriptionView.as_view()),
    path("register-token/", RegisterDeviceTokenView.as_view()),
    path("unregister-token/", UnregisterDeviceTokenView.as_view()),
    path("order-notifications/", OrderNotificationSettingsView.as_view(), name="order-notification-settings"),
]
