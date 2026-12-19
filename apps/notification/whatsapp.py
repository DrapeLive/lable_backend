import json
import re

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
import requests
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdmin
from apps.business.subscriptions import feature_enabled, require_feature

from .models import WhatsAppConfiguration, WhatsAppDelivery


def enqueue_status(order, brand_id, event):
    if not order.customer.whatsapp_opt_in or not feature_enabled(brand_id, "whatsapp"):
        return
    config = WhatsAppConfiguration.objects.filter(brand_id=brand_id, enabled=True).first()
    if config:
        WhatsAppDelivery.objects.get_or_create(
            order_id=order.pk, event=event,
            defaults={"configuration": config, "customer_id": order.customer_id},
        )


def credential(config):
    value = settings.WHATSAPP_SENDERS.get(config.phone_number_id, {})
    if value.get("brand_id") != config.brand_id:
        return None
    return value.get("token")


@shared_task
def deliver_whatsapp_statuses():
    for pk in WhatsAppDelivery.objects.filter(state="PENDING").order_by("pk").values_list("pk", flat=True)[:100]:
        if WhatsAppDelivery.objects.filter(pk=pk, state="PENDING").update(state="SENDING") != 1:
            continue
        delivery = WhatsAppDelivery.objects.select_related("configuration__brand", "customer").get(pk=pk)
        config, customer = delivery.configuration, delivery.customer
        token = credential(config)
        number = customer.contact
        if (
            not config.enabled or not config.brand.is_active or not token
            or not customer.whatsapp_opt_in or not customer.is_active
            or customer.company_id != config.brand_id
            or not feature_enabled(config.brand_id, "whatsapp")
            or not re.fullmatch(r"\+[1-9]\d{7,14}", number)
        ):
            delivery.state = "SKIPPED"
        else:
            template = config.placed_template if delivery.event == "PLACED" else config.dispatched_template
            try:
                response = requests.post(
                    f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{config.phone_number_id}/messages",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "messaging_product": "whatsapp", "to": number[1:], "type": "template",
                        "template": {"name": template, "language": {"code": config.language},
                            "components": [{"type": "body", "parameters": [
                                {"type": "text", "text": str(delivery.order_id)},
                            ]}]},
                        "biz_opaque_callback_data": str(delivery.pk),
                    },
                    timeout=15,
                )
                if response.ok:
                    delivery.provider_id = response.json()["messages"][0]["id"]
                    WhatsAppDelivery.objects.filter(pk=pk, state="SENDING").update(
                        state="ACCEPTED", provider_id=delivery.provider_id,
                    )
                    continue
                delivery.state = "FAILED" if response.status_code < 500 else "UNCONFIRMED"
            except (requests.RequestException, ValueError, KeyError, IndexError):
                # A timeout may follow provider acceptance. Leave this message
                # for webhook reconciliation rather than sending it twice.
                delivery.state = "UNCONFIRMED"
        WhatsAppDelivery.objects.filter(pk=pk, state="SENDING").update(state=delivery.state)


class ConfigurationSerializer(serializers.ModelSerializer):
    class Meta:
        model = WhatsAppConfiguration
        fields = ("phone_number_id", "placed_template", "dispatched_template", "language", "enabled")
        extra_kwargs = {"phone_number_id": {"validators": []}}

    def validate_phone_number_id(self, value):
        if not re.fullmatch(r"[0-9]{1,32}", value):
            raise serializers.ValidationError("Enter the WhatsApp phone number ID.")
        sender = settings.WHATSAPP_SENDERS.get(value, {})
        if sender.get("brand_id") != self.context["brand_id"] or not sender.get("token"):
            raise serializers.ValidationError("This sender is not provisioned for your company.")
        return value


class WhatsAppConfigurationView(APIView):
    permission_classes = [IsAdmin]

    def get(self, request):
        require_feature(request.user.brand_id, "whatsapp")
        config = WhatsAppConfiguration.objects.filter(brand_id=request.user.brand_id).first()
        return Response(ConfigurationSerializer(config).data if config else None)

    @transaction.atomic
    def put(self, request):
        require_feature(request.user.brand_id, "whatsapp")
        from apps.business.models import Brand

        Brand.objects.select_for_update().get(pk=request.user.brand_id, is_active=True)
        config = WhatsAppConfiguration.objects.filter(brand_id=request.user.brand_id).first()
        serializer = ConfigurationSerializer(config, data=request.data, context={"brand_id": request.user.brand_id})
        serializer.is_valid(raise_exception=True)
        serializer.save(brand_id=request.user.brand_id)
        return Response(serializer.data)


@csrf_exempt
def whatsapp_webhook(request):
    if request.method == "GET":
        if (
            request.GET.get("hub.mode") == "subscribe" and settings.WHATSAPP_VERIFY_TOKEN
            and constant_time_compare(request.GET.get("hub.verify_token", ""), settings.WHATSAPP_VERIFY_TOKEN)
        ):
            return HttpResponse(request.GET.get("hub.challenge", ""), content_type="text/plain")
        return HttpResponse(status=403)
    if request.method != "POST":
        return HttpResponse(status=405)
    import hmac

    secret = settings.WHATSAPP_APP_SECRET
    signature = "sha256=" + hmac.digest(secret.encode(), request.body, "sha256").hex()
    if not secret or not constant_time_compare(request.headers.get("X-Hub-Signature-256", ""), signature):
        return HttpResponse(status=403)
    try:
        event = json.loads(request.body)
    except ValueError:
        return HttpResponse(status=400)
    predecessors = {
        "SENT": ["SENDING", "ACCEPTED", "UNCONFIRMED"],
        "DELIVERED": ["SENDING", "ACCEPTED", "UNCONFIRMED", "SENT"],
        "READ": ["SENDING", "ACCEPTED", "UNCONFIRMED", "SENT", "DELIVERED"],
        "FAILED": ["SENDING", "ACCEPTED", "UNCONFIRMED", "SENT"],
    }
    for entry in event.get("entry", ()):
        for change in entry.get("changes", ()):
            value = change.get("value", {})
            sender = value.get("metadata", {}).get("phone_number_id")
            for status in value.get("statuses", ()):
                state = str(status.get("status", "")).upper()
                provider_id = status.get("id")
                if state not in predecessors or not sender or not provider_id:
                    continue
                rows = WhatsAppDelivery.objects.filter(
                    configuration__phone_number_id=sender, state__in=predecessors[state],
                )
                reference = str(status.get("biz_opaque_callback_data", ""))
                if reference.isascii() and reference.isdecimal() and len(reference) < 19:
                    rows = rows.filter(pk=reference, provider_id__in=("", provider_id))
                else:
                    rows = rows.filter(provider_id=provider_id)
                rows.update(state=state, provider_id=provider_id)
    return HttpResponse(status=200)
