import csv
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins, serializers
from rest_framework.exceptions import APIException
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from .models import Brand, CompanySubscription, PaymentEntry, SubscriptionPlan
from .platform import PlatformViewSet, audit

BUSINESS_TZ = ZoneInfo("Asia/Kolkata")
MAX_PAISE = 999_999_999_999


def today():
    return timezone.localdate(timezone=BUSINESS_TZ)


class PaymentConflict(APIException):
    status_code = 409


class PaymentSerializer(serializers.ModelSerializer):
    brand_name = serializers.CharField(source="brand.name")
    recorded_by = serializers.CharField(source="actor.username")

    class Meta:
        model = PaymentEntry
        fields = (
            "id", "brand", "brand_name", "kind", "method", "amount_paise", "received_on",
            "reference", "notes", "original", "plan", "paid_through", "recorded_by", "created_at",
        )
        read_only_fields = fields


class PaymentInput(serializers.Serializer):
    request_id = serializers.UUIDField()
    brand = serializers.PrimaryKeyRelatedField(queryset=Brand.objects.all())
    kind = serializers.ChoiceField(choices=PaymentEntry.Kind.choices, default=PaymentEntry.Kind.PAYMENT)
    amount_paise = serializers.IntegerField(min_value=1, max_value=MAX_PAISE)
    method = serializers.ChoiceField(choices=PaymentEntry.Method.choices)
    received_on = serializers.DateField()
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    notes = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    original = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    plan = serializers.PrimaryKeyRelatedField(
        queryset=SubscriptionPlan.objects.exclude(pk=SubscriptionPlan.Code.FREE),
        required=False, allow_null=True, default=None,
    )
    paid_through = serializers.DateField(required=False, allow_null=True, default=None)

    def validate(self, data):
        if data["received_on"] > today():
            raise serializers.ValidationError({"received_on": "Enter today's date or an earlier date."})
        payment = data["kind"] == PaymentEntry.Kind.PAYMENT
        if payment and data["original"] is not None:
            raise serializers.ValidationError({"original": "Only adjustments can reference a payment."})
        if not payment and (not data["original"] or not data["notes"]):
            raise serializers.ValidationError({"detail": "Choose an original payment and enter a reason."})
        if data["method"] in (PaymentEntry.Method.UPI, PaymentEntry.Method.BANK) and not data["reference"]:
            raise serializers.ValidationError({"reference": "Enter the transfer reference."})
        if bool(data["plan"]) != bool(data["paid_through"]) or (not payment and data["plan"]):
            raise serializers.ValidationError({"paid_through": "A renewal requires a payment, paid plan, and end date."})
        return data


def renew_from_payment(actor, brand, plan, paid_through):
    now = timezone.now()
    current_date = timezone.localdate(now, timezone=BUSINESS_TZ)
    if not current_date <= paid_through <= current_date + timedelta(days=3650):
        raise serializers.ValidationError({"paid_through": "Choose a date from today to ten years from now."})
    end = datetime.combine(paid_through + timedelta(days=1), time.min, tzinfo=BUSINESS_TZ)
    current = CompanySubscription.objects.select_for_update().filter(brand=brand).first()
    if current and current.plan_id != SubscriptionPlan.Code.FREE and current.ends_at is None:
        raise PaymentConflict("This company has a no-expiry paid plan. Change the subscription separately.")
    previous = current.plan_id if current else SubscriptionPlan.Code.FREE
    extends_current = bool(
        current and previous == plan.pk and current.starts_at <= now
        and current.ends_at and current.ends_at > now
    )
    if extends_current and end <= current.ends_at:
        raise PaymentConflict("Choose an end date later than the current subscription expiry.")
    CompanySubscription.objects.update_or_create(
        brand=brand, defaults={"plan": plan, "starts_at": current.starts_at if extends_current else now, "ends_at": end},
    )
    audit(actor, "subscription_renewed_from_payment", brand, previous=previous, plan=plan.pk,
          paid_through=paid_through.isoformat())


@transaction.atomic
def post_payment(actor, data):
    brand = Brand.objects.select_for_update().get(pk=data["brand"].pk)
    values = {**data, "brand": brand, "original_id": data["original"]}
    del values["original"]
    previous = PaymentEntry.objects.filter(brand=brand, request_id=data["request_id"]).first()
    if previous:
        if any(getattr(previous, key) != value for key, value in values.items()):
            raise PaymentConflict("This request reference was used for a different transaction.")
        return previous, False

    if values["kind"] == PaymentEntry.Kind.PAYMENT and values["reference"]:
        duplicate = PaymentEntry.objects.filter(
            brand=brand, kind=PaymentEntry.Kind.PAYMENT, method=values["method"],
            reference__iexact=values["reference"],
        ).exclude(adjustments__kind=PaymentEntry.Kind.CORRECTION)
        if duplicate.exists():
            raise PaymentConflict("A payment with this method and reference is already recorded for the company.")

    if values["original_id"]:
        original = get_object_or_404(
            PaymentEntry.objects.select_for_update(),
            pk=values["original_id"], brand=brand, kind=PaymentEntry.Kind.PAYMENT,
        )
        adjusted = original.adjustments.aggregate(amount=Sum("amount_paise"))["amount"] or 0
        if values["received_on"] < original.received_on:
            raise serializers.ValidationError({"received_on": "An adjustment cannot predate its original payment."})
        if values["amount_paise"] > original.amount_paise - adjusted:
            raise PaymentConflict("The adjustment exceeds the remaining payment amount.")
        if values["kind"] == PaymentEntry.Kind.CORRECTION and (
            adjusted or values["amount_paise"] != original.amount_paise
        ):
            raise PaymentConflict("A correction reverses an untouched payment in full. Use a refund for partial amounts.")

    if values["plan"]:
        renew_from_payment(actor, brand, values["plan"], values["paid_through"])
    payment = PaymentEntry.objects.create(actor=actor, **values)
    audit(actor, "payment_entry_recorded", brand, payment_id=payment.pk, kind=payment.kind,
          amount_paise=payment.amount_paise)
    return payment, True


class LedgerPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


class LedgerFilters(serializers.Serializer):
    search = serializers.CharField(max_length=120, required=False, allow_blank=True)
    company = serializers.IntegerField(min_value=1, required=False)
    kind = serializers.ChoiceField(choices=PaymentEntry.Kind.choices, required=False)
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)

    def validate(self, data):
        if data.get("start") and data.get("end") and data["start"] > data["end"]:
            raise serializers.ValidationError({"end": "Choose a date on or after the start date."})
        return data


def totals(queryset):
    result = queryset.aggregate(
        received_paise=Sum("amount_paise", filter=Q(kind="payment"), default=0),
        refunded_paise=Sum("amount_paise", filter=Q(kind="refund"), default=0),
        corrected_paise=Sum("amount_paise", filter=Q(kind="correction"), default=0),
    )
    return {**result, "net_paise": result["received_paise"] - result["refunded_paise"] - result["corrected_paise"]}


def csv_cell(value):
    return "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value


class PaymentViewSet(PlatformViewSet, mixins.RetrieveModelMixin):
    queryset = PaymentEntry.objects.select_related("brand", "actor", "plan")
    serializer_class = PaymentSerializer
    pagination_class = LedgerPagination

    def filtered(self):
        serializer = LedgerFilters(data=self.request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        rows = self.get_queryset()
        if data.get("company"):
            rows = rows.filter(brand_id=data["company"])
        if data.get("kind"):
            rows = rows.filter(kind=data["kind"])
        if data.get("start"):
            rows = rows.filter(received_on__gte=data["start"])
        if data.get("end"):
            rows = rows.filter(received_on__lte=data["end"])
        if data.get("search"):
            term = data["search"]
            rows = rows.filter(Q(brand__name__icontains=term) | Q(reference__icontains=term))
        return rows

    def list(self, request):
        rows = self.filtered()
        response = self.get_paginated_response(self.get_serializer(self.paginate_queryset(rows), many=True).data)
        response.data["totals"] = totals(rows)
        return response

    def create(self, request):
        serializer = PaymentInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        payment, created = post_payment(request.user, serializer.validated_data)
        return Response(self.get_serializer(payment).data, status=201 if created else 200)

    def export(self, request):
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response.headers["Content-Disposition"] = 'attachment; filename="stock-flow-payments.csv"'
        response.headers["Cache-Control"] = "no-store"
        writer = csv.writer(response)
        writer.writerow(("ID", "Company", "Entry", "Amount (paise)", "Method", "Date", "Reference",
                         "Notes", "Original ID", "Plan", "Paid through", "Recorded by"))
        for row in self.filtered().iterator(chunk_size=1000):
            writer.writerow(map(csv_cell, (
                row.pk, row.brand.name, row.kind, row.amount_paise, row.method,
                row.received_on, row.reference, row.notes, row.original_id,
                row.plan_id, row.paid_through, row.actor.username,
            )))
        return response


class PlatformOverview(PlatformViewSet):
    def list(self, request):
        now = timezone.now()
        local_today = today()
        companies = Brand.objects.aggregate(active=Count('pk', filter=Q(is_active=True)),
                                            suspended=Count('pk', filter=Q(is_active=False)))
        expiring = CompanySubscription.objects.filter(
            brand__is_active=True, plan_id__in=("gold", "diamond"),
            starts_at__lte=now, ends_at__gt=now, ends_at__lte=now + timedelta(days=30),
        ).select_related("brand").order_by("ends_at", "pk")
        return Response({
            "companies": companies,
            "payments": totals(PaymentEntry.objects.filter(received_on__gte=local_today.replace(day=1),
                                                           received_on__lte=local_today)),
            "renewal_count": expiring.count(),
            "renewals": [
                {"brand": row.brand_id, "name": row.brand.name, "plan": row.plan_id, "ends_at": row.ends_at}
                for row in expiring[:12]
            ],
        })
