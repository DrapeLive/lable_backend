from django.db.models import F, Q
from datetime import timedelta

from django.conf import settings

from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from apps.items.media import variant_media_url
from apps.agents.models import Agent
from apps.business.datasets import operating_context
from apps.business.models import Brand
from apps.customers.models import Customer
from apps.items.models import ItemVariant

from .models import DispatchInvoice, Order, OrderItem
from decimal import Decimal
from .utils import get_piece_count, line_piece_count, order_range_fields


class SimpleCustomerSerializer(serializers.ModelSerializer):
    class Meta:
        model = Customer
        fields = ["id", "name", "contact", "address", "gst"]


class SimpleAgentSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source="user.username")

    class Meta:
        model = Agent
        fields = ["id", "username", "contact"]


class SimpleBrandSerializer(serializers.ModelSerializer):
    logo_url = serializers.SerializerMethodField()

    class Meta:
        model = Brand
        fields = [
            "id",
            "name",
            "phone",
            "email",
            "address_line1",
            "address_line2",
            "gst",
            "logo_url",
        ]

    def get_logo_url(self, obj):
        request = self.context.get("request")
        if obj.logo and request:
            return request.build_absolute_uri(obj.logo.url)
        return None


class OrderItemSerializer(serializers.ModelSerializer):
    item_name_display = serializers.CharField(source="item_name", read_only=True)
    item_price_display = serializers.DecimalField(
        source="item_price", max_digits=10, decimal_places=2, read_only=True
    )
    variant_image_display = serializers.URLField(source="variant_image", read_only=True)
    variant_display_order = serializers.CharField(
        source="variant.display_order", read_only=True
    )
    variant_qr_code = serializers.CharField(
        source="variant.qr_code", read_only=True, allow_null=True
    )
    size_display = serializers.CharField(source="size", read_only=True)
    piece_count = serializers.SerializerMethodField()
    size_range_id = serializers.IntegerField(required=False, min_value=1, allow_null=True)

    class Meta:
        model = OrderItem
        fields = [
            "id",
            "item",
            "variant",
            "size_group",
            "size_range_id",
            "item_type",
            "item_name",
            "item_name_display",
            "item_price",
            "item_price_display",
            "variant_image",
            "variant_image_display",
            "variant_display_order",
            "variant_qr_code",
            "size",
            "size_display",
            "quantity",
            "stock_reserved",
            "packed_quantity",
            "piece_count",
        ]
        read_only_fields = ("order", "item_name", "item_price", "variant_image", "size", "stock_reserved")

    def validate(self, attrs):
        instance = self.instance
        if instance is not None:
            quantity = attrs.get("quantity", instance.quantity)
            range_id = attrs.get("size_range_id")
            label = attrs.get("size_group", instance.size_group)
            if range_id is not None and range_id != instance.size_range_id:
                pieces = order_range_fields(instance.item, attrs).get("pieces_per_set") or line_piece_count(instance)
            elif instance.size_range_id or label == instance.size_group:
                pieces = line_piece_count(instance)
            else:
                pieces = get_piece_count(label, instance.item_type or "gents")
            packed = attrs.get("packed_quantity", instance.packed_quantity) or 0
            if packed < 0 or packed > quantity * pieces:
                raise serializers.ValidationError({"packed_quantity": "Packed quantity must be between zero and ordered pieces."})
        return attrs

    def get_piece_count(self, obj):
        return line_piece_count(obj)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")

        variant_image = data.get("variant_image")

        if not variant_image and request:
            if instance.variant and instance.variant.image:
                variant_image = variant_media_url(request, instance.variant.image.url)
                data["variant_image"] = variant_image
        elif variant_image and request:
            data["variant_image"] = variant_media_url(request, variant_image)
        if data.get("variant_image_display") and request:
            data["variant_image_display"] = variant_media_url(request, data["variant_image_display"])

        return data


class OrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)

    customer = serializers.PrimaryKeyRelatedField(
        queryset=Customer.objects.filter(is_active=True), write_only=True
    )

    agent_details = SimpleAgentSerializer(source="agent", read_only=True)

    customer_details = SimpleCustomerSerializer(source="customer", read_only=True)

    created_by = serializers.PrimaryKeyRelatedField(read_only=True)

    total_sets = serializers.SerializerMethodField()
    total_pieces = serializers.SerializerMethodField()
    dispatch_history = serializers.SerializerMethodField()
    has_partial_dispatch_remainder = serializers.SerializerMethodField()
    dispatch_invoice_id = serializers.SerializerMethodField()
    dispatch_invoice_number = serializers.SerializerMethodField()

    class Meta:
        model = Order
        exclude = ("dataset", "draft_workspace_revision")
        read_only_fields = ("created_by", "split_from")

    def validate_customer(self, customer):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is not None:
            from apps.tally.customer_workflow import validate_customer_access
            validate_customer_access(user, customer)
        return customer

    def validate_agent(self, agent):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is not None and user.role == "AGENT" and self.instance is None:
            return user.agent
        if user is not None and user.is_superuser and user.brand_id is None:
            return agent
        if agent is not None and user is not None and (
            agent.user.brand_id != user.brand_id or user.brand_id is None
            or (user.role == "AGENT" and agent.user_id != user.pk)
        ):
            raise serializers.ValidationError("Agent unavailable in this tenant.")
        return agent

    def validate(self, attrs):
        customer = attrs.get("customer", self.instance.customer if self.instance else None)
        agent = attrs.get("agent", self.instance.agent if self.instance else None)
        if self.instance and customer is not None and customer.dataset_id != self.instance.dataset_id:
            raise serializers.ValidationError({"customer": "Customer must belong to the order's dataset."})
        if self.instance and self.instance.dataset_id and customer.pk != self.instance.customer_id:
            raise serializers.ValidationError({"customer": "A dataset-bound order must retain its customer."})
        if customer is not None and agent is not None:
            company_id = customer.company_id or (customer.agent.user.brand_id if customer.agent_id else None)
            if company_id is None or agent.user.brand_id != company_id:
                raise serializers.ValidationError({"agent": "Agent unavailable in the customer's tenant."})
        return attrs

    def create(self, validated_data):
        return super().create({**validated_data, "dataset_id": validated_data["customer"].dataset_id})

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # A split order represents the remainder of the original customer
        # order. Expose the root order date even for older split rows whose
        # stored created_at was set to the split time.
        created_at = self.original_created_at(instance)
        if created_at != instance.created_at:
            data["created_at"] = self.fields["created_at"].to_representation(created_at)
        return data

    @staticmethod
    def original_created_at(instance):
        root = instance
        seen_ids = {root.pk}
        while root.split_from_id:
            if root.split_from_id in seen_ids:
                return instance.created_at
            root = root.split_from
            seen_ids.add(root.pk)
        return root.created_at

    def get_total_sets(self, obj):
        return sum(i.quantity for i in obj.items.all())

    def get_dispatch_invoice_id(self, obj):
        invoice = getattr(obj, "dispatch_invoice", None)
        return invoice.id if invoice else None

    def get_dispatch_invoice_number(self, obj):
        invoice = getattr(obj, "dispatch_invoice", None)
        return invoice.invoice_number if invoice else None

    def get_total_pieces(self, obj):
        total = 0
        for i in obj.items.all():
            piece_count = line_piece_count(i)
            total += i.quantity * piece_count
        return total

    def get_dispatch_history(self, obj):
        """Return dispatched ancestors for pending orders created by splits."""
        history = []
        seen_ids = {obj.pk}
        parent = obj
        while parent.split_from_id:
            parent = parent.split_from
            if parent.pk in seen_ids:
                break
            seen_ids.add(parent.pk)
            if parent.status == "DISPATCHED":
                history.append(
                    {
                        "id": parent.pk,
                        "dispatched_at": parent.dispatched_at,
                        "total_price": str(
                            sum(
                                (item.item_price or 0)
                                * item.quantity
                                * line_piece_count(item)
                                for item in parent.items.all()
                            )
                        ),
                    }
                )
        history.reverse()
        return history

    def get_has_partial_dispatch_remainder(self, obj):
        """Keep the indicator while any partial-dispatch remainder is active."""
        stack = [obj]
        seen_ids = set()
        active_statuses = {"PENDING", "PACKED", "EDITING"}
        while stack:
            current = stack.pop()
            if current.pk in seen_ids:
                continue
            seen_ids.add(current.pk)
            if (
                current.split_from_id
                and current.status in active_statuses
            ):
                return True
            stack.extend(current.split_orders.all())
        return False


class AdminDraftOrderSerializer(OrderSerializer):
    """OrderSerializer plus the derived draft expiry (no stored field).

    Used only by the admin abandoned-drafts list so existing order payloads
    stay byte-identical.
    """

    expires_at = serializers.SerializerMethodField()

    def get_expires_at(self, obj):
        return (obj.created_at + timedelta(minutes=30)).isoformat()


class AddOrderItemSerializer(serializers.Serializer):
    qr_code = serializers.UUIDField()
    quantity = serializers.IntegerField(min_value=1, max_value=100000)
    size_group = serializers.CharField(required=False, max_length=80)
    size_range_id = serializers.IntegerField(required=False, min_value=1)
    size = serializers.CharField(required=False, default="")

    def validate(self, attrs):

        try:
            request = self.context["request"]
            variant = ItemVariant.objects.select_related("item").get(
                qr_code=attrs["qr_code"], item__brand_id=request.user.brand_id,
            )
        except ItemVariant.DoesNotExist:
            raise serializers.ValidationError("Invalid QR Code")

        if variant.item.is_deleted:
            raise serializers.ValidationError("This item has been deleted")

        attrs["variant"] = variant
        attrs["item"] = variant.item

        request = self.context.get("request")
        image_url = getattr(variant.image, "url", None) if variant.image else None
        if request and image_url:
            attrs["variant_image"] = request.build_absolute_uri(image_url)
        else:
            attrs["variant_image"] = None

        attrs["item_name"] = variant.item.name
        attrs["item_price"] = variant.item.price

        return attrs


class LocalOrderLineSerializer(serializers.Serializer):
    qr_code = serializers.UUIDField()
    size_group = serializers.CharField(required=False, max_length=80)
    size_range_id = serializers.IntegerField(required=False, min_value=1)
    quantity = serializers.IntegerField(min_value=1, max_value=100000)
    expected_price = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0)


class LocalOrderSubmissionSerializer(serializers.Serializer):
    operation = serializers.UUIDField()
    customer = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    items = LocalOrderLineSerializer(many=True, allow_empty=False, max_length=50)
    expected_delivery_date = serializers.DateField(required=False, allow_null=True)
    preferred_transport = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    notes = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=200)


class UnpackedOrderItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    item_name = serializers.CharField()
    variant_display_order = serializers.CharField(
        source="variant.display_order", default=""
    )
    quantity = serializers.IntegerField()
    size_group = serializers.CharField()
    item_type = serializers.CharField()
    variant_image = serializers.SerializerMethodField()
    piece_count = serializers.SerializerMethodField()

    def get_variant_image(self, obj):
        request = self.context.get("request")
        image = obj.variant_image
        if not image and obj.variant and obj.variant.image:
            image = obj.variant.image.url
        if image and request and not image.startswith("http"):
            image = request.build_absolute_uri(image)
        return image

    def get_piece_count(self, obj):
        return line_piece_count(obj)


class InvoiceSerializer(serializers.ModelSerializer):
    customer = SimpleCustomerSerializer()
    agent = SimpleAgentSerializer()
    items = OrderItemSerializer(many=True)
    brand = serializers.SerializerMethodField()
    total_price = serializers.SerializerMethodField()
    gst_rate = serializers.SerializerMethodField()
    invoice_id = serializers.SerializerMethodField()
    invoice_number = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            "id",
            "customer",
            "agent",
            "brand",
            "created_at",
            "status",
            "items",
            "total_price",
            "gst_rate",
            "invoice_id",
            "invoice_number",
        ]

    def get_invoice_id(self, obj):
        invoice = getattr(obj, "dispatch_invoice", None)
        return invoice.id if invoice else None

    def get_invoice_number(self, obj):
        invoice = getattr(obj, "dispatch_invoice", None)
        return invoice.invoice_number if invoice else None

    def get_gst_rate(self, obj):
        return settings.GST_RATE

    def get_brand(self, obj):
        first_item = obj.items.first()
        if first_item and first_item.item and first_item.item.brand:
            serializer = SimpleBrandSerializer(
                first_item.item.brand, context=self.context
            )
            return serializer.data
        return None

    def get_total_price(self, obj):

        total = 0

        for item in obj.items.all():
            if item.item is None:
                continue
            piece_count = line_piece_count(item)
            total += float(item.item_price) * item.quantity * piece_count

        return total


class DispatchInvoiceSerializer(serializers.ModelSerializer):
    grouped_lines = serializers.SerializerMethodField()
    grouped_subtotal = serializers.SerializerMethodField()
    grouped_totals_reconcile = serializers.SerializerMethodField()
    tally_mapping = serializers.SerializerMethodField()
    operating_mode = serializers.SerializerMethodField()
    audit_events = serializers.SerializerMethodField()
    test_import = serializers.SerializerMethodField()
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    class Meta:
        model = DispatchInvoice
        fields = [
            "id",
            "invoice_number",
            "original_order",
            "dispatch_order",
            "customer",
            "customer_name",
            "item_snapshot",
            "subtotal",
            "discount",
            "tax",
            "total",
            "dispatched_at",
            "created_at",
            "review_status",
            "approved_by",
            "approved_at",
            "place_of_supply",
            "place_of_supply_code",
            "supply_classification",
            "gst_treatment",
            "gst_registration_type",
            "intra_state",
            "grouped_lines",
            "grouped_subtotal",
            "grouped_totals_reconcile",
            "tally_mapping",
            "operating_mode",
            "audit_events",
            "test_import",
        ]

    def _workspace(self, obj):
        company_id = obj.customer.company_id or (obj.customer.agent.user.brand_id if obj.customer.agent_id else None)
        cache = getattr(self, "_invoice_workspaces", {})
        if company_id not in cache:
            cache[company_id] = operating_context(company_id)
            self._invoice_workspaces = cache
        return cache[company_id]

    def get_operating_mode(self, obj):
        return self._workspace(obj).mode

    def _connections(self, obj):
        from apps.tally.operating_scope import operational_connections
        context = self._workspace(obj)
        return operational_connections(context.brand_id, context=context).filter(dataset_id=obj.dataset_id, is_enabled=True)

    def _ledger(self, obj):
        cache = getattr(self, "_tally_invoice_ledgers", {})
        if obj.pk not in cache:
            from apps.tally.models import TallyLedger
            cache[obj.pk] = TallyLedger.objects.filter(
                connection__in=self._connections(obj), company_id=F("connection__company_id"),
            ).filter(
                Q(pk=obj.customer.tally_ledger_id) | Q(customer=obj.customer)
            ).select_related("connection").first()
            self._tally_invoice_ledgers = cache
        return cache[obj.pk]

    def _preview(self, obj):
        cache = getattr(self, "_tally_previews", {})
        if obj.pk not in cache:
            from apps.tally.services import _dispatch_mapped_items, _outbound_invoice_snapshot
            from apps.tally.invoice_setup_verification import stored_shipment_preparation

            preview = obj.approved_tally_snapshot or {}
            if not preview and obj.review_status == "AWAITING_REVIEW":
                preview = stored_shipment_preparation(obj)
            ledger = self._ledger(obj)
            if not preview and ledger:
                mapped_items = None
                if obj.review_status == "AWAITING_REVIEW":
                    try:
                        mapped_items = _dispatch_mapped_items(obj, ledger.connection)
                    except ValidationError as error:
                        if error.detail.get("invoice") == ["dispatch_evidence_config_changed"]:
                            evidence = obj.item_snapshot[0]["dispatch_evidence"]
                            config = dict(evidence["accounting_config"])
                            for field in ("sales_ledger", "voucher_type"):
                                if selection := evidence.get(f"selected_{field}"):
                                    config[field] = selection["name"]
                            config["voucher_class"] = evidence.get("selected_voucher_class")
                            preview = {
                                "dispatch_setup_changed": True, "grouped_lines": evidence["grouped_lines"],
                                "accounting_config": config, "invoice_representation": config.get("invoice_representation"),
                            }
                if not preview:
                    preview = _outbound_invoice_snapshot(obj, ledger.connection, ledger, mapped_items=mapped_items)
            cache[obj.pk] = preview
            self._tally_previews = cache
        return cache[obj.pk]

    def to_representation(self, instance):
        from apps.tally.invoicing import invoice_amount_in_words

        result = super().to_representation(instance)
        preview = self._preview(instance)
        if review := self._business_review(instance):
            result.update(review_status="APPROVED", approved_by=review.actor_id,
                          approved_at=serializers.DateTimeField().to_representation(review.created_at))
        for key in ("tax", "total"):
            if key in preview:
                result[key] = preview[key]
        result["amount_in_words"] = invoice_amount_in_words(result["total"])
        if preview.get("gst_treatment") == "TAXABLE" and "subtotal" in preview and "discount" in preview:
            result["taxable_amount"] = str(Decimal(preview["subtotal"]) - Decimal(preview["discount"]))
        config = preview.get("accounting_config") or {}
        kinds = {row.get("ledger"): row.get("kind") for row in (config.get("tax_ledgers") or [])}
        result["tax_allocations"] = [{**{key: row.get(key) for key in ("ledger", "rate", "amount")},
                                      "kind": kinds.get(row.get("ledger"))}
                                     for row in (preview.get("tax_allocations") or [])]
        for key in ("tally_company_name", "supplier_gstin", "customer_gstin"):
            if preview.get(key):
                result[key] = preview[key]
        if (preview.get("operation") == "OPTIONAL_SALES" or preview.get("installed_no_gst_accounting_evidence")
                or preview.get("installed_gst_item_invoice") or preview.get("preparation_only")):
            result["tally_invoice_date"] = preview["invoice_date"]
        return result

    def _business_review(self, invoice):
        from apps.tally.optional_execution_authority import business_approval

        if not hasattr(self, "_prepared_business_review"):
            self._prepared_business_review = {}
        if invoice.pk not in self._prepared_business_review:
            self._prepared_business_review[invoice.pk] = (
                business_approval(invoice) if invoice.review_status == "AWAITING_REVIEW"
                and self._preview(invoice).get("preparation_only") else None
            )
        return self._prepared_business_review[invoice.pk]

    def get_grouped_lines(self, obj):
        from apps.tally.invoicing import group_invoice_items
        return self._preview(obj).get("grouped_lines", group_invoice_items(obj.item_snapshot))

    def get_grouped_subtotal(self, obj):
        return str(
            sum(
                Decimal(str(item.get("item_price") or "0"))
                * int(item.get("quantity") or 0)
                * int(item.get("piece_count") or 1)
                for item in (obj.item_snapshot or [])
            )
        )

    def get_grouped_totals_reconcile(self, obj):
        return Decimal(self.get_grouped_subtotal(obj)) == Decimal(obj.subtotal)

    def get_tally_mapping(self, obj):
        if self.get_operating_mode(obj) == "STANDALONE":
            return None
        from apps.tally.services import (
            _optional_invoice_policy, canonical_hash, installed_optional_job, installed_optional_runtime, invoice_validation_errors,
            can_retry_unsent_live_invoice, can_review_unsent_optional_bill_wise, SUPERSEDED_BEFORE_SEND,
        )
        from apps.tally.invoice_reconciliation import managed_invoice_intent
        from apps.tally.actual_financial import current_invoice_voucher
        from apps.tally.invoice_setup_verification import EXECUTION_REQUIRED, checking_queued_invoice, shipment_execution_message
        from apps.tally.optional_execution_authority import SEND_ATTENTION, latest_send_request, ready as execution_ready, runtime
        from apps.tally.fleet import invoice_connection_hold
        from apps.business.datasets import operating_context
        job = obj.tally_sync_jobs.filter(
            connection__in=self._connections(obj), company_id=F("connection__company_id"),
        ).exclude(SUPERSEDED_BEFORE_SEND).select_related("connection", "ledger").order_by("-created_at").first()
        ledger = self._ledger(obj)
        connection_hold, connection_message = invoice_connection_hold(ledger.connection) if ledger else (None, None)
        preview = self._preview(obj)
        controlled = (preview.get("preparation_only") and ledger and execution_ready(
            obj, ledger.connection, operating_context(ledger.company_id), for_display=not job,
        ))
        errors = ([EXECUTION_REQUIRED] if preview.get("preparation_only") and not controlled else
                  ["dispatch_evidence_config_changed"] if preview.get("dispatch_setup_changed") else
                  invoice_validation_errors(preview) if ledger else ["customer_ledger_mapping"])

        if job and job.status in {"CLAIMED", "PROCESSING"} and job.claim_expires_at:
            from django.utils import timezone
            if job.claim_expires_at <= timezone.now():
                job.status = "NEEDS_REVIEW"
                job.error_message = "Connector response timed out. Check Tally for this invoice before retrying."
        verified = bool(job and job.status == "SYNCED" and job.reconciliation_status == "VERIFIED")
        optional_verified = bool(job and job.status == "OPTIONAL_PENDING" and job.verified_at
                                 and job.reconciliation_details.get("verified"))
        observation = None
        current_voucher = None
        if job:
            observation = job.reconciliation_details.get("review_observation") or job.reconciliation_details.get("last_observation")
            current_voucher = current_invoice_voucher(job)
        approval = obj.approved_tally_snapshot or {}
        can_release_review = bool(controlled and obj.review_status == "AWAITING_REVIEW")
        draft_digest = canonical_hash(preview) if preview.get("preparation_only") and ledger else None
        waiting = latest_send_request(obj, draft_digest) if draft_digest and not job else None
        if waiting and waiting.action == SEND_ATTENTION and can_release_review:
            waiting = None
        attention = bool(waiting and waiting.action == SEND_ATTENTION)
        checking = bool(waiting and not attention and waiting.details.get("setup_check"))
        standard_sync = bool(draft_digest and preview.get("sales_rule") and runtime(ledger.connection))
        stopped_before_send = bool(job and can_review_unsent_optional_bill_wise(job))
        can_retry_unsent = bool(job and can_retry_unsent_live_invoice(job))
        can_prepare = bool(not errors and ledger and approval.get("approval_sha256")
                           and approval.get("operation") == "OPTIONAL_SALES"
                           and _optional_invoice_policy(ledger.connection, invoice=obj))
        return {
            "connection_id": job.connection_id if job else (ledger.connection_id if ledger else None),
            "ledger_id": ledger.pk if ledger else None,
            "ledger_name": self._preview(obj).get("ledger_name", ledger.name if ledger else None),
            "sales_ledger_name": self._preview(obj).get("accounting_config", {}).get("sales_ledger"),
            "voucher_type_name": self._preview(obj).get("accounting_config", {}).get("voucher_type"),
            "voucher_class": self._preview(obj).get("accounting_config", {}).get("voucher_class"),
            "invoice_representation": self._preview(obj).get("invoice_representation"),
            "job_id": job.pk if job else None,
            "tally_voucher_number": job.tally_voucher_number if verified or optional_verified else "",
            "current_tally_voucher": current_voucher,
            "tally_voucher_date": str(job.tally_voucher_date) if (verified or optional_verified) and job.tally_voucher_date else "",
            "retry_safe": bool(job and job.status == "FAILED" and job.error_code == "VALIDATION_FAILED"),
            "status": "READY" if can_retry_unsent else
                       ("CHECKING_INVOICE" if checking_queued_invoice(job) else job.status) if job else
                       "NEEDS_ATTENTION" if attention else
                       "CHECKING_INVOICE" if checking else
                       "READY" if not connection_hold and (standard_sync or can_release_review) else
                       "WAITING_COMPANY_SETUP" if waiting else "NOT_QUEUED",
            "reconciliation_status": job.reconciliation_status if job else "",
            "error_message": waiting.details["message"] if attention else
            "" if not job and standard_sync else
            shipment_execution_message(preview) if waiting and preview.get("bill_wise") is True else
            "Your invoice is saved. Sync will continue when this Tally setup is enabled." if waiting else
            "Tally received no invoice. Tap Sync to Tally to retry this invoice." if can_retry_unsent else
            "The connector stopped before sending. Confirm the bill reference required by this customer ledger."
            if stopped_before_send else job.error_message if job else
            shipment_execution_message(preview) if preview.get("preparation_only") and not controlled else (
                "" if preview.get("dispatch_setup_changed") else ", ".join(errors)
            ),
            "validation_errors": errors,
            "connection_hold": connection_hold,
            "connection_message": connection_message,
            "eligible": not errors and obj.review_status == "APPROVED",
            "can_prepare": not connection_hold and not job and can_prepare,
            "can_send_optional": not connection_hold and (can_retry_unsent or bool((can_prepare or can_release_review) and installed_optional_runtime(ledger.connection)
                                      and (not job or job.status == "VALIDATION_ONLY" and not job.attempt_count))),
            "reviewed_draft": draft_digest,
            "can_request_optional": bool(not connection_hold and draft_digest and not job and not checking and
                                         (not waiting or attention or standard_sync)),
            "prepared": bool(preview.get("preparation_only") and not controlled or
                             (job and job.status == "VALIDATION_ONLY" and job.invoice_snapshot.get("approval_sha256"))),
            "optional_execution_approved": bool(job and job.status == "VALIDATION_ONLY" and not job.attempt_count
                and installed_optional_job(job, job.connection)),
            "optional_verified": optional_verified,
            "observation": observation,
            "error_code": job.error_code if job else "",
            "can_review_unsent": stopped_before_send,
            "readback_available": bool(job and not managed_invoice_intent(job)),
            "sync_intent": approval.get("sync_intent", preview.get("sync_intent", "") if preview.get("preparation_only") else ""),
            "approval_policy": approval.get("approval_policy", ""),
            "import_policy": approval.get("import_policy", ""),
            "outbound_writes_enabled": False,
        }

    def get_test_import(self, obj):
        from django.conf import settings
        connections = self._connections(obj).filter(is_test_company=True)
        eligible = [
            connection for connection in connections
            if connection.verified_company_identifier
            and connection.verified_company_identifier in {
                connection.external_id,
                connection.name,
            }
            and connection.test_connector_identifier
            and (connection.accounting_config or {}).get("voucher_mode") == "INVENTORY"
            and (connection.accounting_config or {}).get("unit")
            and (connection.accounting_config or {}).get("voucher_type")
            and (connection.accounting_config or {}).get("sales_ledger")
        ]
        return {
            "enabled": bool(settings.TALLY_TEST_IMPORT_ENABLED),
            "eligible": bool(
                settings.TALLY_TEST_IMPORT_ENABLED
                and obj.review_status == "APPROVED"
                and all(
                    item.get("stock_mapping_status") == "VERIFIED"
                    and item.get("verified_tally_stock_identity")
                    for item in (obj.item_snapshot or [])
                )
                and eligible
            ),
            "connections": [
                {
                    "id": connection.id,
                    "name": connection.name or connection.external_id,
                    "verified_identifier": connection.verified_company_identifier,
                }
                for connection in eligible
            ],
        }

    def get_audit_events(self, obj):
        return [
            {
                "action": event.action,
                "actor_id": event.actor_id,
                "old_status": event.old_status,
                "new_status": event.new_status,
                "details": {key: value for key, value in event.details.items() if key != "previous_dispatch_items"},
                "created_at": event.created_at,
            }
            for event in obj.audit_events.all()
        ]
