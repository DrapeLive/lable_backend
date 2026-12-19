from rest_framework import serializers
from .models import Customer
from apps.orders.models import Order
from apps.accounts.permissions import admin_business

class CustomerSerializer(serializers.ModelSerializer):
    tally_group = serializers.SerializerMethodField()
    outstanding = serializers.SerializerMethodField()
    total_orders = serializers.SerializerMethodField()
    agent_name = serializers.SerializerMethodField()
    has_business_orders = serializers.SerializerMethodField()
    state_code = serializers.CharField(max_length=8, allow_blank=True, required=False)
    state = serializers.CharField(max_length=100, allow_blank=True, required=False)
    country = serializers.CharField(max_length=8, allow_blank=True, required=False)
    pincode = serializers.CharField(max_length=20, allow_blank=True, required=False)
    pan = serializers.CharField(max_length=20, allow_blank=True, required=False)
    gst_registration_type = serializers.CharField(max_length=32, allow_blank=True, required=False)
    place_of_supply = serializers.CharField(max_length=100, allow_blank=True, required=False)
    place_of_supply_code = serializers.CharField(max_length=8, allow_blank=True, required=False)
    supply_classification = serializers.CharField(max_length=24, allow_blank=True, required=False)
    gst_treatment = serializers.CharField(max_length=24, allow_blank=True, required=False)
    place_of_supply_warning = serializers.SerializerMethodField()
    ledger_sync_eligible = serializers.SerializerMethodField()
    ledger_accounting_conflicts = serializers.SerializerMethodField()
    ledger_status_label = serializers.SerializerMethodField()

    class Meta:
        model = Customer
        exclude = ('dataset',)
        read_only_fields = ('company', 'source', 'is_active', 'deactivated_at', 'deleted_reason',
            'tally_ledger', 'tally_ancestry', 'tally_synced_at', 'import_status')

    def get_place_of_supply_warning(self, obj):
        from apps.tally.gst import validate_customer_gst
        _, _, _, _, errors = validate_customer_gst(obj)
        return errors

    def get_tally_group(self, obj):
        if not self._has_owned_ledger(obj):
            return None
        return {"id": obj.tally_ancestry[0] if obj.tally_ancestry else None,
                "path": obj.tally_ledger.group_path, "connection": obj.tally_ledger.connection_id}

    def get_outstanding(self, obj):
        if not self._has_owned_ledger(obj):
            return None
        if hasattr(obj.tally_ledger, "snapshot_outstanding"):
            line = next(iter(obj.tally_ledger.snapshot_outstanding), None)
        else:
            from apps.tally.services import current_snapshots
            company = obj.company or obj.agent.user.brand
            line = obj.tally_ledger.outstanding_lines.filter(
                company=company, snapshot__in=current_snapshots(company),
                snapshot__connection_id=obj.tally_ledger.connection_id,
            ).order_by("-snapshot__snapshot_at", "-pk").first()
        return {"receivable": str(line.receivable_amount), "credit": str(line.credit_amount)} if line else None

    def get_fields(self):
        fields = super().get_fields()
        company_id = self.context.get("customer_company_id")
        request = self.context.get("request")
        user = getattr(request, "user", None)
        agent_field = fields["agent"]
        permitted = agent_field.queryset.none()
        if company_id is not None:
            permitted = agent_field.queryset.filter(
                user__brand_id=company_id, is_active=True, user__is_active=True,
            )
            if user.role == "AGENT":
                permitted = permitted.filter(user=user)
                # Agents create customers for themselves and cannot reassign customers.
                if self.instance is not None:
                    permitted = permitted.none()
        agent_field.queryset = permitted
        return fields

    def _has_owned_ledger(self, obj):
        company_id = obj.company_id or (obj.agent.user.brand_id if obj.agent_id else None)
        owned = (
            company_id is not None and obj.tally_ledger_id is not None
            and obj.tally_ledger.company_id == company_id
            and obj.tally_ledger.connection.company_id == company_id
            and obj.tally_ledger.connection.dataset_id == obj.dataset_id
        )
        if not owned:
            return False
        from apps.tally.operating_scope import operational_connections
        cached = self.context.setdefault("_operational_connection_ids", {})
        if company_id not in cached:
            cached[company_id] = set(operational_connections(company_id).values_list("pk", flat=True))
        return obj.tally_ledger.connection_id in cached[company_id]

    def get_agent_name(self, obj):
        return obj.agent.user.username if obj.agent_id else None

    def get_total_orders(self, obj):
        if hasattr(obj, "snapshot_order_count"):
            return obj.snapshot_order_count
        return Order.objects.filter(customer=obj, dataset_id=obj.dataset_id).exclude(status="DRAFT").count()

    def get_has_business_orders(self, obj):
        if hasattr(obj, "snapshot_has_business_orders"):
            return obj.snapshot_has_business_orders
        request = self.context.get('request')
        biz = admin_business(getattr(request, 'user', None))
        if not biz:
            return None
        return obj.order_set.filter(dataset_id=obj.dataset_id, items__item_type=biz).exists()

    def get_ledger_sync_eligible(self, obj):
        from apps.tally.customer_workflow import has_verified_ledger_association
        from apps.tally.gst import validate_customer_gst
        return bool(
            self._has_owned_ledger(obj) and has_verified_ledger_association(obj, obj.tally_ledger)
            and not validate_customer_gst(obj)[4] and not self.get_ledger_accounting_conflicts(obj)
        )

    def get_ledger_accounting_conflicts(self, obj):
        from apps.tally.customer_workflow import ledger_accounting_conflicts
        return ledger_accounting_conflicts(obj, obj.tally_ledger) if self._has_owned_ledger(obj) else []

    def get_ledger_status_label(self, obj):
        if not self.context.get("include_ledger_status"):
            return None
        from apps.business.datasets import operating_context
        from apps.tally.operating_scope import operational_connections
        from apps.tally.services import UNRESOLVED_LEDGER_ATTEMPT

        workspace = operating_context(self.context["customer_company_id"])
        if workspace.mode == "STANDALONE":
            return "Standalone customer"
        if obj.source == "TALLY" and obj.import_status == "REVIEW":
            return "Tally customer ownership requires review"
        if obj.tally_ledger_id:
            return "Tally ledger verified" if self.get_ledger_sync_eligible(obj) else "Tally ledger requires review"
        jobs = obj.tally_ledger_jobs.filter(company_id=workspace.brand_id, operation="CREATE")
        if jobs.filter(UNRESOLVED_LEDGER_ATTEMPT).exclude(status__in=["CLAIMED", "PROCESSING"]).exists():
            return "Ledger outcome requires review"
        connections = operational_connections(workspace.brand_id, context=workspace)
        state = jobs.filter(workspace_revision=workspace.provenance, connection__in=connections).order_by(
            "-created_at", "-pk",
        ).values_list("status", flat=True).first()
        if state is None and not connections.exists():
            return "Tally connection unavailable"
        return {"VALIDATION_REQUIRED": "Ledger setup or validation required",
                "AWAITING_APPROVAL": "Ledger awaiting approval", "QUEUED": "Ledger queued for connector",
                "CLAIMED": "Ledger processing", "PROCESSING": "Ledger processing",
                "VALIDATION_ONLY": "Ledger validated. Outbound writes held."}.get(state, "Ledger creation pending")

    def _validate_whatsapp_consent(self, attrs):
        import re

        attrs = super().validate(attrs)
        old_contact = getattr(self.instance, "contact", "")
        contact = attrs.get("contact", old_contact)
        if contact != old_contact and "whatsapp_opt_in" not in attrs:
            attrs["whatsapp_opt_in"] = False
        if attrs.get("whatsapp_opt_in") and not re.fullmatch(r"\+[1-9]\d{7,14}", contact):
            raise serializers.ValidationError({
                "contact": "WhatsApp consent requires a phone number with its international country code.",
            })
        return attrs

    def validate(self, attrs):
        attrs = self._validate_whatsapp_consent(attrs)
        request = self.context.get("request")
        if self.instance is not None and getattr(getattr(request, "user", None), "role", None) == "AGENT" and "agent" in attrs:
            raise serializers.ValidationError({"agent": "Only admins can reassign customers."})
        from apps.tally.gst import (
            GST_REGISTRATION_TALLY_MAP,
            normalize_gst_registration_type,
            validate_state_and_gstin,
        )
        state = attrs.get("state", self.instance.state if self.instance else "")
        state_code = attrs.get("state_code", self.instance.state_code if self.instance else "")
        gstin = attrs.get("gst", self.instance.gst if self.instance else "")
        _, errors = validate_state_and_gstin(state, state_code, gstin)
        if errors:
            raise serializers.ValidationError(errors)
        # GSTIN is never required: unregistered/consumer customers may lack it.
        reg_type = attrs.get("gst_registration_type", self.instance.gst_registration_type if self.instance else "")
        if reg_type and normalize_gst_registration_type(reg_type) not in GST_REGISTRATION_TALLY_MAP:
            raise serializers.ValidationError({"gst_registration_type": "Unsupported registration type."})
        return attrs
