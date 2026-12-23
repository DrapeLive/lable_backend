from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdmin, IsAgentOrAdmin
from apps.accounts.staff_access import StaffAccessMixin
from apps.business.models import Brand

from .models import ItemType, SizeRange
from .services import touch_catalog
from .size_charts import range_data, ranges_for_type


class RangeInput(serializers.Serializer):
    label = serializers.CharField(max_length=80)
    use = serializers.ChoiceField(choices=SizeRange.Use.choices)
    members = serializers.ListField(child=serializers.CharField(max_length=60), allow_empty=False)


class ChartInput(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    code = serializers.SlugField(max_length=60)
    sizes = serializers.ListField(child=serializers.CharField(max_length=60), allow_empty=False)
    ranges = RangeInput(many=True, allow_empty=False)

    def validate(self, data):
        sizes = data["sizes"]
        if len(set(sizes)) != len(sizes):
            raise serializers.ValidationError({"sizes": "Each size must be unique."})
        labels = set()
        for entry in data["ranges"]:
            key = (entry["use"], entry["label"])
            members = entry["members"]
            if key in labels or len(set(members)) != len(members) or not set(members).issubset(sizes):
                raise serializers.ValidationError({"ranges": "Use unique labels per operation and distinct configured sizes."})
            labels.add(key)
        if {use for use, label in labels} != set(SizeRange.Use.values):
            raise serializers.ValidationError({"ranges": "Configure at least one range for each operation."})
        return data


def chart_payload(item_type, *, include_members=False):
    result = {
        "id": item_type.pk, "code": item_type.code, "name": item_type.name,
        "item_creation_sizes": [], "order_creation_sizes": [],
    }
    if include_members:
        result["sizes"] = item_type.sizes
    for row in ranges_for_type(item_type):
        entry = range_data(row)
        if include_members:
            entry["members"] = row.members
        result[f"{row.use}_creation_sizes"].append(entry)
    return result


class ItemTypeView(StaffAccessMixin, APIView):
    http_method_names = ["get", "post", "head", "options"]
    staff_access_rules = {
        "GET": ["stock.view", "orders.view", "orders.create", "orders.edit",
                "agents.view", "agents.edit"],
    }

    def get_permissions(self):
        if self.request.method == "GET" and self.request.query_params.get("configure") != "1":
            return [IsAgentOrAdmin()]
        return [IsAdmin()]

    def tenant_types(self, request):
        if not request.user.brand_id:
            raise PermissionDenied("An active company is required.")
        return ItemType.objects.filter(brand_id=request.user.brand_id, is_active=True)

    def get(self, request, item_type_id=None):
        queryset = self.tenant_types(request)
        configure = request.query_params.get("configure") == "1"
        if item_type_id is not None:
            return Response(chart_payload(get_object_or_404(queryset, pk=item_type_id), include_members=configure))
        return Response([chart_payload(item_type, include_members=configure) for item_type in queryset])

    @transaction.atomic
    def post(self, request):
        return self.save_chart(request)

    @transaction.atomic
    def put(self, request, item_type_id):
        return self.save_chart(request, item_type_id)

    def save_chart(self, request, item_type_id=None):
        queryset = self.tenant_types(request)
        # Serialize chart creation and updates within the same company.
        Brand.objects.select_for_update().get(pk=request.user.brand_id, is_active=True)
        serializer = ChartInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        configurations = values.pop("ranges")
        item_type = None
        if item_type_id is not None:
            item_type = get_object_or_404(queryset.select_for_update(), pk=item_type_id)
            if item_type.code != values["code"]:
                raise serializers.ValidationError({"code": "The item type code cannot change."})
            if not set(item_type.sizes).issubset(values["sizes"]):
                raise serializers.ValidationError({"sizes": "Keep existing sizes and remove them from ranges instead."})
            item_type.name = values["name"]
            item_type.sizes = values["sizes"]
            item_type.save(update_fields=["name", "sizes"])
        else:
            if ItemType.objects.filter(brand_id=request.user.brand_id, code=values["code"]).exists():
                raise serializers.ValidationError({"code": "Choose a code that has never been used by this company."})
            item_type = ItemType.objects.create(brand_id=request.user.brand_id, **values)

        existing = {(row.use, row.label): row for row in ranges_for_type(item_type)}
        for position, entry in enumerate(configurations):
            previous = existing.pop((entry["use"], entry["label"]), None)
            if previous and previous.members == entry["members"]:
                if previous.position != position:
                    previous.position = position
                    previous.save(update_fields=["position"])
                continue
            if previous:
                previous.is_active = False
                previous.save(update_fields=["is_active"])
            SizeRange.objects.create(item_type=item_type, position=position, **entry)
        if existing:
            SizeRange.objects.filter(pk__in=[row.pk for row in existing.values()]).update(is_active=False)
        for item in item_type.item_set.only("pk", "brand_id"):
            touch_catalog(item)
        return Response(chart_payload(item_type, include_members=True), status=200 if item_type_id else 201)


class ItemTypeDetailView(ItemTypeView):
    http_method_names = ["get", "put", "delete", "head", "options"]

    @transaction.atomic
    def delete(self, request, item_type_id):
        from apps.tally.models import TallyMappingRule, TallyStockMasterConfiguration

        queryset = self.tenant_types(request)
        company = get_object_or_404(
            Brand.objects.select_for_update(no_key=True), pk=request.user.brand_id, is_active=True,
        )
        chart = get_object_or_404(queryset.select_for_update(), pk=item_type_id)
        if chart.item_set.filter(is_deleted=False).exists():
            detail = "This size chart is used by products, including archived products."
        elif chart.categories.exists():
            detail = "Change or clear this default size chart in Item Categories before deleting it."
        else:
            # Accounting rows store the chart ID as a textual key.
            key_pattern = rf"^size-chart:0*{chart.pk}$"
            stock_mapping = TallyStockMasterConfiguration.objects.filter(
                company=company, is_active=True, category__regex=key_pattern,
            ).exists()
            invoice_rule = TallyMappingRule.objects.filter(
                company=company, is_active=True,
            ).filter(
                Q(category_filter__regex=key_pattern)
                | Q(match_condition__category__regex=key_pattern)
                | Q(match_condition__item_category__regex=key_pattern)
            ).exists()
            if not stock_mapping and not invoice_rule:
                # Keep the chart and its ranges for deleted products and order history.
                chart.is_active = False
                chart.save(update_fields=["is_active"])
                return Response(status=status.HTTP_204_NO_CONTENT)
            detail = "Remove this size chart from active Tally stock mappings or invoice rules before deleting it."

        return Response(
            {"code": "size_chart_in_use", "detail": detail},
            status=status.HTTP_409_CONFLICT,
        )
