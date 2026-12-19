from django.urls import path

from .views import (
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
]
