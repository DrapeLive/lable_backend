import re
from decimal import Decimal, InvalidOperation

from django.db.models import Sum
from django.utils import timezone
from rest_framework import serializers

from apps.agents.models import Agent
from apps.customers.models import Customer
from apps.orders.models import DispatchInvoice

from .models import (
    TallyAgent,
    TallyAgentGroupAssignment,
    TallyCompanyConnection,
    TallyConnectorApiKey,
    TallyCustomerOutstanding,
    TallyLedger,
    TallyLedgerGroup,
    TallyLedgerSyncJob,
    TallyLedgerSyncAction,
    TallyManagementAudit,
    TallySyncRequest,
    TallyInvoiceSyncJob,
    TallyInvoiceSyncAction,
    TallyOutstandingSnapshot,
    TallyRegistrationKey,
    TallySyncBatch,
    TallySyncRun,
    TallyVoucher,
    TallyVoucherBatch,
    TallyVoucherBillAllocation,
    TallyVoucherEntry,
    TallyStockMaster,
    TallyStockMasterConfiguration,
    TallyStockGroup,
    TallyUnitOfMeasure,
    TallyVoucherType,
    TallyGstRegistration,
    TallyMappingRule,
    TallyTaxLedgerRule,
    TallyGstRate,
    TallyStockDeductionAuthorization,
)


class AgentRegistrationSerializer(serializers.Serializer):
    agent_identifier = serializers.UUIDField()
    registration_key = serializers.CharField(trim_whitespace=True)
    tally_company_identifier = serializers.CharField(max_length=200, trim_whitespace=True)
    tally_company_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    name = serializers.CharField(
        max_length=200, required=False, allow_blank=True, default=""
    )
    machine_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    app_version = serializers.CharField(
        max_length=50, required=False, allow_blank=True, default=""
    )


class MovementLedgerMonthSerializer(serializers.Serializer):
    # Strings preserve exact decimal evidence across the reviewer and connector.
    debit = serializers.RegexField(r"\A-?[0-9]{1,16}\.[0-9]{2}\Z")
    credit = serializers.RegexField(r"\A-?[0-9]{1,16}\.[0-9]{2}\Z")
    closing = serializers.RegexField(r"\A-?[0-9]{1,16}\.[0-9]{2}\Z")


class MovementLedgerSerializer(serializers.Serializer):
    ledger_guid = serializers.CharField(min_length=45, max_length=45)
    opening = serializers.RegexField(r"\A-?[0-9]{1,16}\.[0-9]{2}\Z")
    months = MovementLedgerMonthSerializer(many=True, min_length=1, max_length=12)
    report_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z")


class FinancialCaptureSerializer(serializers.Serializer):
    protocol = serializers.ChoiceField(choices=("SYNTHETIC_FINANCE_V1", "TALLY_XML_FINANCE_V1"))
    company_guid = serializers.UUIDField()
    capture_type = serializers.ChoiceField(choices=("LEDGER_BALANCE", "OUTSTANDING", "VOUCHER_HISTORY", "SUPPLIER_PAYABLES"))
    transport = serializers.ChoiceField(choices=("XML", "ODBC"))
    completeness = serializers.ChoiceField(choices=("COMPLETE", "INCOMPLETE", "FAILED", "AMBIGUOUS", "UNSUPPORTED"))
    envelope_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z")
    incremental = serializers.DictField(required=False)
    movement_base = serializers.UUIDField(required=False)
    movement_balances = MovementLedgerSerializer(many=True, max_length=100, required=False)
    period_start = serializers.DateField(required=False)
    period_end = serializers.DateField(required=False)
    accounting_date = serializers.DateField(required=False)
    voucher_scope = serializers.ChoiceField(choices=("POSTED_MOVEMENTS",), required=False)
    base_currency = serializers.RegexField(r"\A[A-Z]{3}\Z", required=False)
    bill_count = serializers.IntegerField(min_value=0, max_value=100000, required=False)
    voucher_categories = serializers.ListField(child=serializers.ChoiceField(choices=(
        "SALES", "PURCHASE", "RECEIPT", "PAYMENT", "CREDIT_NOTE", "DEBIT_NOTE",
    )), min_length=1, max_length=5, required=False)


class SyncStartSerializer(serializers.Serializer):
    sync_request_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    sync_id = serializers.UUIDField(required=False)
    source_snapshot_at = serializers.DateTimeField()
    tally_company_identifier = serializers.CharField(max_length=200, trim_whitespace=True)
    agent_identifier = serializers.UUIDField(required=False, allow_null=True)
    expected_batches = serializers.IntegerField(min_value=0, max_value=100000)
    total_ledger_count = serializers.IntegerField(min_value=0)
    expected_voucher_batches = serializers.IntegerField(
        min_value=0, max_value=100000, required=False, default=0
    )
    total_voucher_count = serializers.IntegerField(min_value=0, required=False, default=0)
    currency = serializers.CharField(max_length=8, required=False, allow_blank=True)
    financial_capture = FinancialCaptureSerializer(required=False)
    master_capture = serializers.DictField(required=False)
    routine_finance = serializers.BooleanField(required=False)

    def validate(self, data):
        capture = data.get("financial_capture", {})
        history = capture.get("capture_type") == "VOUCHER_HISTORY"
        if ((data["expected_batches"] > 1000 or data["expected_voucher_batches"] > 1000)
                and not (data.get("routine_finance") and history and capture.get("protocol") == "TALLY_XML_FINANCE_V1")):
            raise serializers.ValidationError("Larger manifests require an admitted first financial import.")
        if not history and "master_capture" not in data and not data["expected_batches"]:
            raise serializers.ValidationError({"expected_batches": "Declare at least one ledger batch."})
        return data


class TallyGroupInputSerializer(serializers.Serializer):
    external_id = serializers.CharField(max_length=255, trim_whitespace=True)
    name = serializers.CharField(max_length=255, trim_whitespace=True)
    parent_external_id = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    path = serializers.CharField(max_length=1000, required=False, allow_blank=True)
    depth = serializers.IntegerField(min_value=0, required=False, default=0)


class TallyGroupsPayloadSerializer(serializers.Serializer):
    groups = TallyGroupInputSerializer(many=True)


class TallyBillInputSerializer(serializers.Serializer):
    source_identity = serializers.CharField(max_length=255, trim_whitespace=True)
    bill_reference = serializers.CharField(max_length=255, trim_whitespace=True)
    pending_amount = serializers.DecimalField(max_digits=18, decimal_places=2)
    bill_date = serializers.DateField(required=False, allow_null=True)
    due_date = serializers.DateField(required=False, allow_null=True)
    balance_type = serializers.ChoiceField(choices=("DEBIT", "CREDIT"))


class TallyLedgerInputSerializer(serializers.Serializer):
    external_id = serializers.CharField(max_length=255, trim_whitespace=True)
    name = serializers.CharField(max_length=255, trim_whitespace=True)
    group_external_id = serializers.CharField(max_length=255, trim_whitespace=True)
    is_customer = serializers.BooleanField(default=False)
    signed_closing_balance = serializers.DecimalField(max_digits=18, decimal_places=2, required=False, allow_null=True)
    opening_balance = serializers.DecimalField(
        max_digits=18, decimal_places=2, required=False, allow_null=True
    )
    closing_balance = serializers.DecimalField(
        max_digits=18, decimal_places=2, required=False, allow_null=True
    )
    currency = serializers.CharField(max_length=8, required=False, allow_blank=True)
    opening_balance_status = serializers.ChoiceField(
        choices=("VALID", "MISSING", "EMPTY", "UNSUPPORTED", "MALFORMED", "OUT_OF_RANGE"), required=False)
    closing_balance_status = serializers.ChoiceField(
        choices=("VALID", "MISSING", "EMPTY", "UNSUPPORTED", "MALFORMED", "OUT_OF_RANGE"), required=False)
    alias = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    mailing_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    address = serializers.CharField(required=False, allow_blank=True, default="")
    state = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    country = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    pincode = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    phone = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    mobile = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    email = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    pan = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    gstin = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    gst_registration_type = serializers.CharField(
        max_length=50, required=False, allow_blank=True, default=""
    )
    bill_credit_period = serializers.CharField(
        max_length=50, required=False, allow_blank=True, default=""
    )
    bill_wise = serializers.BooleanField(required=False)
    bank_name = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    bank_branch = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    bank_account_number = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default=""
    )
    ifsc_code = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    swift_code = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    bank_account_holder = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    source_transport = serializers.CharField(
        max_length=10, required=False, allow_blank=True, default=""
    )
    raw_xml = serializers.CharField(required=False, allow_blank=True, default="")
    raw_json = serializers.JSONField(required=False, allow_null=True)
    bills = TallyBillInputSerializer(many=True, required=False, default=list)


class TallyLedgerBatchSerializer(serializers.Serializer):
    batch_index = serializers.IntegerField(min_value=0)
    ledgers = TallyLedgerInputSerializer(many=True)


class ExactFinancialAmount(serializers.DecimalField):
    def to_internal_value(self, data):
        if not isinstance(data, str) or not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", data):
            self.fail("invalid")
        return super().to_internal_value(data)


class FinancialRowSerializer(serializers.Serializer):
    ledger_guid = serializers.UUIDField()
    amount = ExactFinancialAmount(max_digits=18, decimal_places=2)
    balance_type = serializers.ChoiceField(choices=("DEBIT", "CREDIT", "ZERO"))
    currency = serializers.ChoiceField(choices=("INR", "USD"))
    opening_balance = ExactFinancialAmount(max_digits=18, decimal_places=2, required=False)
    base_amount = ExactFinancialAmount(max_digits=18, decimal_places=2, required=False)
    base_currency = serializers.ChoiceField(choices=("INR", "USD"), required=False)

    def validate(self, data):
        if ("base_amount" in data) != ("base_currency" in data):
            raise serializers.ValidationError({"base_currency": "A base amount and its reported currency are both required."})
        return data


class FinancialBatchSerializer(serializers.Serializer):
    batch_index = serializers.IntegerField(min_value=0)
    company_guid = serializers.UUIDField()
    envelope_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z")
    rows = FinancialRowSerializer(many=True)


class SupplierBalanceSerializer(FinancialRowSerializer):
    opening_balance = ExactFinancialAmount(max_digits=18, decimal_places=2)
    gross_payable = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal("0"))
    gross_debit = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal("0"))
    on_account_payable = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal("0"))
    on_account_debit = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal("0"))


class SupplierBalanceBatchSerializer(FinancialBatchSerializer):
    rows = SupplierBalanceSerializer(many=True, max_length=1000)


class TallyVoucherAllocationInputSerializer(serializers.Serializer):
    bill_name = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    bill_type = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, required=False, allow_null=True)


class TallyVoucherEntryInputSerializer(serializers.Serializer):
    ledger_name = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, required=False, allow_null=True)
    is_deemed_positive = serializers.BooleanField(default=False)
    bill_name = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    bill_credit_period = serializers.CharField(
        max_length=50, required=False, allow_blank=True, default=""
    )
    due_date = serializers.DateField(required=False, allow_null=True)
    bill_allocations = TallyVoucherAllocationInputSerializer(
        many=True, required=False, default=list
    )


class TallyVoucherInputSerializer(serializers.Serializer):
    external_id = serializers.CharField(max_length=255, trim_whitespace=True)
    alter_id = serializers.IntegerField(min_value=0, required=False, default=0)
    voucher_number = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default=""
    )
    voucher_date = serializers.DateField(required=False, allow_null=True)
    voucher_type = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default=""
    )
    narration = serializers.CharField(required=False, allow_blank=True, default="")
    party_ledger_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    reference_number = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    is_cancelled = serializers.BooleanField(default=False)
    is_optional = serializers.BooleanField(required=False, allow_null=True, default=None)
    source_transport = serializers.CharField(
        max_length=10, required=False, allow_blank=True, default=""
    )
    raw_xml = serializers.CharField(required=False, allow_blank=True, default="")
    entries = TallyVoucherEntryInputSerializer(many=True, required=False, default=list)


class TallyVoucherBatchSerializer(serializers.Serializer):
    batch_index = serializers.IntegerField(min_value=0)
    vouchers = TallyVoucherInputSerializer(many=True)


class VoucherAllocationEvidenceSerializer(serializers.Serializer):
    source_id = serializers.UUIDField()
    classification = serializers.ChoiceField(choices=(
        "NEW_BILL", "AGAINST_BILL", "ADVANCE", "ON_ACCOUNT", "REVERSAL", "UNSUPPORTED",
    ))
    amount = ExactFinancialAmount(max_digits=18, decimal_places=2)
    bill_guid = serializers.UUIDField(required=False)
    reverses_voucher_guid = serializers.UUIDField(required=False)
    reverses_allocation_guid = serializers.UUIDField(required=False)


class VoucherPostingEvidenceSerializer(FinancialRowSerializer):
    posting_guid = serializers.UUIDField()
    opening_balance = None
    allocation_coverage = serializers.ChoiceField(choices=("COMPLETE", "NOT_APPLICABLE", "UNSUPPORTED"))
    allocations = VoucherAllocationEvidenceSerializer(many=True, max_length=500)


class FinancialVoucherEvidenceSerializer(serializers.Serializer):
    voucher_guid = serializers.UUIDField()
    company_guid = serializers.UUIDField()
    master_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    alter_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    category = serializers.ChoiceField(choices=("SALES", "PURCHASE", "RECEIPT", "PAYMENT", "CREDIT_NOTE", "DEBIT_NOTE"))
    voucher_type = serializers.CharField(max_length=100)
    voucher_date = serializers.DateField()
    voucher_number = serializers.CharField(max_length=100, allow_blank=True)
    reference_number = serializers.CharField(max_length=255, allow_blank=True)
    party_ledger_guid = serializers.UUIDField()
    currency = serializers.ChoiceField(choices=("INR", "USD"))
    amount = ExactFinancialAmount(max_digits=18, decimal_places=2)
    state = serializers.ChoiceField(choices=("REGULAR", "OPTIONAL", "CANCELLED", "DELETED"))
    postings = VoucherPostingEvidenceSerializer(many=True, min_length=1, max_length=500)
    voucher_type_guid = serializers.UUIDField(required=False)
    change_marker = serializers.IntegerField(min_value=0, max_value=2**53-1, required=False)


class BillEvidenceSerializer(FinancialRowSerializer):
    opening_balance = None
    company_guid = serializers.UUIDField()
    bill_guid = serializers.UUIDField()
    bill_reference = serializers.CharField(max_length=255, allow_blank=True)
    bill_date = serializers.DateField(allow_null=True)
    due_date = serializers.DateField(allow_null=True)
    due_date_status = serializers.ChoiceField(choices=("VERIFIED", "MISSING", "UNSUPPORTED"))
    credit_period = serializers.CharField(max_length=50, required=False, allow_blank=True)

    def validate(self, data):
        data = super().validate(data)
        if (data["due_date"] is not None) != (data["due_date_status"] == "VERIFIED"):
            raise serializers.ValidationError("A verified due date must be supplied by the source.")
        return data


class FinancialVoucherBatchSerializer(serializers.Serializer):
    batch_index = serializers.IntegerField(min_value=0)
    company_guid = serializers.UUIDField()
    envelope_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z")
    vouchers = FinancialVoucherEvidenceSerializer(many=True, max_length=500)
    bills = BillEvidenceSerializer(many=True, max_length=1000)
    window = serializers.UUIDField(required=False)
    lower = serializers.IntegerField(min_value=0, max_value=2**53-1, required=False)
    upper = serializers.IntegerField(min_value=0, max_value=2**53-1, required=False)
    terminal = serializers.BooleanField(required=False)


class ActualFinanceInput(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict) and (unknown := data.keys() - self.fields.keys()):
            raise serializers.ValidationError({key: "Unexpected provider evidence field." for key in sorted(unknown)})
        return super().to_internal_value(data)


class ActualAllocationInput(ActualFinanceInput):
    bill_id = serializers.CharField(max_length=100, allow_blank=True)
    bill_reference = serializers.CharField(max_length=255, allow_blank=True, trim_whitespace=False)
    bill_type = serializers.CharField(max_length=50)
    bill_date = serializers.DateField(allow_null=True)
    due_date = serializers.DateField(required=False)
    amount = ExactFinancialAmount(max_digits=18, decimal_places=2)
    currency = serializers.RegexField(r"\A[A-Z]{3}\Z", allow_null=True)


class ActualPostingInput(ActualFinanceInput):
    ledger_guid = serializers.CharField(max_length=45)
    amount = ExactFinancialAmount(max_digits=18, decimal_places=2)
    is_deemed_positive = serializers.BooleanField(allow_null=True)
    currency = serializers.RegexField(r"\A[A-Z]{3}\Z", allow_null=True)
    allocations = ActualAllocationInput(many=True, max_length=500)


class VoucherItemInput(ActualFinanceInput):
    tally_stock_item_name = serializers.CharField(max_length=255, allow_blank=True, trim_whitespace=False)
    billed_quantity = serializers.CharField(max_length=120, allow_blank=True, trim_whitespace=False)
    actual_quantity = serializers.CharField(max_length=120, allow_blank=True, trim_whitespace=False)
    source_rate = serializers.CharField(max_length=120, allow_blank=True, trim_whitespace=False)
    source_amount = serializers.CharField(max_length=120, allow_blank=True, trim_whitespace=False)
    discount = serializers.CharField(max_length=120, allow_blank=True, trim_whitespace=False)
    hsn = serializers.CharField(max_length=120, allow_blank=True, trim_whitespace=False)
    direction = serializers.ChoiceField(choices=("IN", "OUT"), allow_blank=True)


class VoucherInvoiceLedgerInput(ActualFinanceInput):
    ledger = serializers.CharField(max_length=255)
    amount = serializers.CharField(max_length=120, allow_blank=True)
    tax_rate = serializers.CharField(max_length=120, allow_blank=True)
    is_party = serializers.BooleanField()
    represented_by_items = serializers.BooleanField(required=False)


class VoucherInvoiceInput(ActualFinanceInput):
    source_observed = serializers.BooleanField(required=False)
    item_lines = VoucherItemInput(many=True, max_length=500)
    ledger_lines = VoucherInvoiceLedgerInput(many=True, max_length=500)
    entry_mode = serializers.CharField(max_length=120, allow_blank=True)
    voucher_class = serializers.CharField(max_length=120, allow_blank=True)
    narration = serializers.CharField(max_length=16000, allow_blank=True, trim_whitespace=False)
    party_name = serializers.CharField(max_length=255, allow_blank=True)
    party_address = serializers.CharField(max_length=4000, allow_blank=True, trim_whitespace=False)
    party_gstin = serializers.CharField(max_length=64, allow_blank=True)


class ActualVoucherInput(ActualFinanceInput):
    voucher_guid = serializers.CharField(max_length=45)
    master_id = serializers.IntegerField(min_value=1, max_value=2**63-1)
    alter_id = serializers.IntegerField(min_value=1, max_value=2**63-1)
    voucher_date = serializers.DateField()
    voucher_type = serializers.CharField(max_length=100, trim_whitespace=False)
    voucher_number = serializers.CharField(max_length=100, allow_blank=True, trim_whitespace=False)
    reference_number = serializers.CharField(max_length=255, allow_blank=True, trim_whitespace=False)
    party_ledger_guid = serializers.CharField(max_length=45, allow_null=True)
    state = serializers.ChoiceField(choices=("REGULAR", "OPTIONAL", "CANCELLED"))
    accounting_effect = serializers.ChoiceField(choices=("POSTED", "NON_ACCOUNTING", "UNKNOWN"))
    postings = ActualPostingInput(many=True, max_length=500)
    invoice = VoucherInvoiceInput(required=False)
    allocation_details_observed = serializers.BooleanField(required=False)


class ActualVoucherBatchInput(ActualFinanceInput):
    batch_index = serializers.IntegerField(min_value=0)
    company_guid = serializers.UUIDField()
    envelope_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z")
    vouchers = ActualVoucherInput(many=True, min_length=1, max_length=500)


class OfficialBillInput(ActualFinanceInput):
    bill_reference = serializers.CharField(max_length=255, allow_blank=True, trim_whitespace=False)
    bill_date = serializers.DateField(allow_null=True)
    due_date = serializers.DateField(allow_null=True)
    side = serializers.ChoiceField(choices=("RECEIVABLE", "CREDIT"))
    amount = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal(0))
    original_amount = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal(0), required=False)
    is_advance = serializers.BooleanField(required=False)
    native_bill_id = serializers.RegexField(r"\A[1-9][0-9]{0,18}\Z", required=False)


class OfficialOutstandingInput(ActualFinanceInput):
    ledger_guid = serializers.CharField(max_length=45)
    currency = serializers.RegexField(r"\A[A-Z]{3}\Z")
    receivable = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal(0))
    credit = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal(0))
    on_account_receivable = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal(0))
    on_account_credit = ExactFinancialAmount(max_digits=18, decimal_places=2, min_value=Decimal(0))
    bills = OfficialBillInput(many=True, max_length=1000)
    report_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z", required=False)
    report_scope = serializers.ChoiceField(choices=("NAMED_BILLS_ONLY",), required=False)


class OfficialOutstandingBatchInput(ActualFinanceInput):
    batch_index = serializers.IntegerField(min_value=0)
    company_guid = serializers.UUIDField()
    envelope_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z")
    rows = OfficialOutstandingInput(many=True, min_length=1, max_length=500)


class ActualLedgerBalanceInput(ActualFinanceInput):
    ledger_guid = serializers.CharField(max_length=45)
    amount = ExactFinancialAmount(max_digits=18, decimal_places=2)
    opening_balance = ExactFinancialAmount(max_digits=18, decimal_places=2, required=False)
    closing_basis = serializers.ChoiceField(choices=("REPORTED", "RECONCILED_ZERO"))


class ActualLedgerBalanceBatchInput(OfficialOutstandingBatchInput):
    rows = ActualLedgerBalanceInput(many=True, min_length=1, max_length=500)


class InitialMovementBalanceBatchInput(OfficialOutstandingBatchInput):
    rows = MovementLedgerSerializer(many=True, min_length=1, max_length=100)


class SyncFailSerializer(serializers.Serializer):
    errors = serializers.JSONField(required=False, default=list)


class TallyGroupSerializer(serializers.ModelSerializer):
    ledger_count = serializers.SerializerMethodField()
    customer_count = serializers.SerializerMethodField()
    assignment_count = serializers.SerializerMethodField()
    assigned_agents = serializers.SerializerMethodField()
    connection_name = serializers.CharField(source="connection.name", read_only=True)

    class Meta:
        model = TallyLedgerGroup
        fields = (
            "id",
            "external_id",
            "name",
            "parent_external_id",
            "path",
            "depth",
            "last_seen_at",
            "ledger_count",
            "customer_count",
            "assignment_count",
            "assigned_agents",
            "connection_name",
        )

    def get_ledger_count(self, obj):
        return obj.ledgers.filter(company_id=obj.company_id, connection_id=obj.connection_id).count()

    def get_customer_count(self, obj):
        return obj.ledgers.filter(
            company_id=obj.company_id, connection_id=obj.connection_id, is_customer=True,
        ).count()

    def get_assignment_count(self, obj):
        return len(self._assignments(obj))

    def get_assigned_agents(self, obj):
        return TallyGroupAssignmentSerializer(
            self._assignments(obj), many=True
        ).data

    def _assignments(self, obj):
        cache = getattr(self, "_group_assignments", {})
        if obj.pk not in cache:
            cache[obj.pk] = list(obj.agent_assignments.filter(
                company_id=obj.company_id, agent__user__brand_id=obj.company_id,
            ).select_related("agent__user", "group"))
            self._group_assignments = cache
        return cache[obj.pk]


class TallyLedgerSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="customer.name", read_only=True, default=None)
    connection_name = serializers.CharField(source="connection.name", read_only=True, default=None)
    parent_group_name = serializers.CharField(source="parent_group.name", read_only=True, default=None)
    mapping_status = serializers.SerializerMethodField()
    opening_balance = serializers.SerializerMethodField()
    closing_balance = serializers.SerializerMethodField()
    signed_closing_balance = serializers.SerializerMethodField()

    class Meta:
        model = TallyLedger
        fields = (
            "id",
            "external_id",
            "name",
            "group_path",
            "is_customer",
            "party_type",
            "customer",
            "customer_name",
            "alias",
            "mailing_name",
            "address",
            "state",
            "country",
            "pincode",
            "phone",
            "mobile",
            "email",
            "pan",
            "gstin",
            "gst_registration_type",
            "opening_balance",
            "closing_balance",
            "signed_closing_balance",
            "bill_credit_period",
            "bank_name",
            "bank_branch",
            "bank_account_number",
            "ifsc_code",
            "swift_code",
            "bank_account_holder",
            "source_transport",
            "last_seen_at",
            "connection_name",
            "parent_group_name",
            "mapping_status",
            "mapping_method",
            "matched_gstin",
        )

    def get_mapping_status(self, obj):
        return "linked" if obj.customer_id else "unlinked"

    def get_opening_balance(self, obj):
        row = self.context.get("opening_balance")
        return row.source_evidence.get("opening_balance") if row else None

    def get_signed_closing_balance(self, obj):
        row = self.context.get("ledger_balance")
        return str(row.signed_balance) if row else None

    get_closing_balance = get_signed_closing_balance


class TallyCustomerMappingSerializer(serializers.ModelSerializer):
    assigned_agent = serializers.CharField(source="agent.user.display_name", read_only=True, default=None)
    mapping_status = serializers.SerializerMethodField()

    class Meta:
        model = Customer
        fields = ("id", "name", "contact", "gst", "assigned_agent", "mapping_status")

    def get_mapping_status(self, obj):
        return "linked" if obj.tally_ledgers.exists() else "unlinked"


class TallyManagementAuditSerializer(serializers.ModelSerializer):
    actor_name = serializers.CharField(source="actor.username", read_only=True, default=None)

    class Meta:
        model = TallyManagementAudit
        fields = (
            "id", "action", "actor_name", "ledger", "group", "old_customer",
            "new_customer", "agent", "details", "created_at",
        )


def _ledger_progress(run):
    from .master_sync import MASTER, PARTIAL_ACTUAL

    snapshot = getattr(run, "snapshot", None)
    contract = snapshot.reconciliation.get(MASTER, {}) if snapshot else {}
    if contract.get("source", {}).get("version") not in PARTIAL_ACTUAL:
        return run.received_ledger_count, run.total_ledger_count
    total = contract["components"]["ledgers"]["records"]
    received = total if run.status == "COMPLETED" else run.batches.filter(
        master_page__component="ledgers",
    ).aggregate(count=Sum("record_count", default=0))["count"]
    return received, total


class TallySyncRequestSerializer(serializers.ModelSerializer):
    connector_online = serializers.SerializerMethodField()
    verification_pending = serializers.SerializerMethodField()
    last_successful_sync_at = serializers.SerializerMethodField()
    connector_last_seen_at = serializers.DateTimeField(source="connection.connector_last_seen_at", read_only=True)
    progress = serializers.SerializerMethodField()

    def get_last_successful_sync_at(self, obj):
        cache = self.context.setdefault("master_sync_completion_times", {})
        scope = (obj.company_id, obj.connection_id, obj.workspace_revision)
        if scope not in cache:
            cache[scope] = TallySyncRequest.objects.filter(
                company_id=obj.company_id, connection_id=obj.connection_id,
                workspace_revision=obj.workspace_revision, status="COMPLETED",
                sync_run__company_id=obj.company_id, sync_run__connection_id=obj.connection_id,
                sync_run__workspace_revision=obj.workspace_revision, sync_run__status="COMPLETED",
                sync_run__completed_at__isnull=False,
            ).order_by("-sync_run__completed_at").values_list("sync_run__completed_at", flat=True).first()
        completed = cache[scope] or obj.connection.last_successful_sync_at
        return serializers.DateTimeField().to_representation(completed) if completed else None

    def get_verification_pending(self, obj):
        return obj.status == "FAILED" and obj.scheduling.get("failure") == "verification_pending"

    def get_connector_online(self, obj):
        from django.utils import timezone
        from datetime import timedelta
        return bool(obj.connection.connector_last_seen_at and obj.connection.connector_last_seen_at >= timezone.now() - timedelta(seconds=90))
    def get_progress(self, obj):
        if not obj.sync_run_id:
            return None
        received, total = _ledger_progress(obj.sync_run)
        snapshot = getattr(obj.sync_run, "snapshot", None)
        counts = snapshot.reconciliation.get("master_change_counts", {}) if snapshot else {}
        return {"received_ledgers": received, "total_ledgers": total, "status": obj.sync_run.status, **counts}
    connection_name = serializers.CharField(source="connection.name", read_only=True)

    class Meta:
        model = TallySyncRequest
        fields = (
            "id", "connection", "connection_name", "status", "requested_at",
            "claimed_at", "completed_at", "error_message", "sync_run",
            "connector_online", "last_successful_sync_at", "connector_last_seen_at", "progress", "verification_pending",
        )


class TallyInvoiceSyncActionSerializer(serializers.ModelSerializer):
    actor_name = serializers.CharField(source="actor.username", read_only=True, default=None)
    details = serializers.SerializerMethodField()

    def get_details(self, obj):
        from .invoice_reconciliation import OBSERVATION_ACTIONS
        from .invoice_rehearsal import RECOVERY_WINDOW

        if obj.action in OBSERVATION_ACTIONS:
            return {key: obj.details[key] for key in ("observation_id", "report_sha256", "result") if key in obj.details}
        if obj.action == RECOVERY_WINDOW:
            return {"operation_id": obj.details.get("operation_id")}
        return obj.details

    class Meta:
        model = TallyInvoiceSyncAction
        fields = ("id", "action", "previous_status", "new_status", "actor_name", "details", "created_at")


def _owned_job_actions(job, serializer):
    actions = [action for action in job.actions.all()
               if action.company_id == job.company_id and action.connection_id == job.connection_id]
    return serializer(actions, many=True).data


class PendingTallyInvoiceSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    order = serializers.IntegerField(source="dispatch_order_id", read_only=True)
    review_status = serializers.SerializerMethodField()

    def get_review_status(self, obj):
        from .optional_execution_authority import business_approval

        return "APPROVED" if obj.review_status == "AWAITING_REVIEW" and business_approval(obj) else obj.review_status

    class Meta:
        model = DispatchInvoice
        fields = ("id", "invoice_number", "customer_name", "order", "dispatched_at", "total", "review_status")


class TallyInvoiceSyncJobSerializer(serializers.ModelSerializer):
    connection_name = serializers.CharField(source="connection.name", read_only=True)
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    ledger_name = serializers.CharField(source="ledger.name", read_only=True, default=None)
    actions = serializers.SerializerMethodField()
    reconciliation_details = serializers.SerializerMethodField()

    def get_reconciliation_details(self, obj):
        from .invoice_reconciliation import managed_invoice_intent

        if managed_invoice_intent(obj):
            details = obj.reconciliation_details
            summary = {"managed_observation": True, **{key: details[key]
                       for key in ("verified", "last_observation", "review_observation", "review_decision_id")
                       if key in details}}
            if details.get("verified") is True and (details.get("creation_readback") or {}).get("optional") is True:
                summary["is_optional"] = True
            return summary
        return obj.reconciliation_details

    def get_actions(self, obj):
        return _owned_job_actions(obj, TallyInvoiceSyncActionSerializer)
    outbound_writes_enabled = serializers.SerializerMethodField()
    accounting_configured = serializers.SerializerMethodField()
    configuration_present = serializers.SerializerMethodField()
    accounting_config_valid = serializers.SerializerMethodField()
    invoice_ready = serializers.SerializerMethodField()
    test_import_enabled = serializers.SerializerMethodField()
    test_company = serializers.SerializerMethodField()
    optional_voucher_enabled = serializers.SerializerMethodField()

    class Meta:
        model = TallyInvoiceSyncJob
        fields = (
            "id", "order", "customer", "customer_name", "ledger", "ledger_name",
            "invoice",
            "connection", "connection_name", "invoice_number", "invoice_snapshot", "reconciliation_only",
            "status", "request_source", "requested_by", "attempt_count",
            "job_type", "test_import_confirmed_at", "reconciliation_status",
            "rule_snapshot", "invoice_representation", "sync_intent", "voucher_state",
            "last_attempt_at", "next_retry_at", "tally_voucher_identifier",
            "tally_voucher_number", "tally_voucher_date", "reconciliation_details",
            "verified_at",
            "tally_response_status", "error_code", "error_message", "created_at",
            "updated_at", "actions",
            "outbound_writes_enabled",
            "accounting_configured",
            "configuration_present", "accounting_config_valid", "invoice_ready",
            "test_import_enabled", "test_company", "optional_voucher_enabled",
        )

    def get_outbound_writes_enabled(self, obj):
        return False

    def get_accounting_configured(self, obj):
        from .services import accounting_config_readiness
        config = obj.connection.accounting_config or {}
        return bool(config.get("voucher_type") and config.get("sales_ledger") and accounting_config_readiness(obj.connection, config)["ready"])

    def get_configuration_present(self, obj):
        config = obj.connection.accounting_config or {}
        return bool(config.get("voucher_type") and config.get("sales_ledger"))

    def get_accounting_config_valid(self, obj):
        return self.get_accounting_configured(obj)

    def get_invoice_ready(self, obj):
        invoice = getattr(obj, "invoice", None)
        if invoice is None or obj.reconciliation_only:
            return None
        if invoice.approved_tally_snapshot and not {
            "accounting_config", "grouped_lines", "ledger_name", "total", "tax_allocations",
        }.issubset(invoice.approved_tally_snapshot):
            return False
        from .services import invoice_readiness
        ledger = obj.ledger or TallyLedger.objects.filter(
            connection=obj.connection,
            pk=invoice.customer.tally_ledger_id,
        ).first()
        return invoice_readiness(invoice, obj.connection, ledger)["ready"]

    def get_test_import_enabled(self, obj):
        from .services import test_connection_authorized
        return test_connection_authorized(obj.connection)

    def get_optional_voucher_enabled(self, obj):
        from django.conf import settings
        from .services import test_connection_authorized
        return bool(settings.TALLY_OPTIONAL_VOUCHER_ENABLED and test_connection_authorized(obj.connection))

    def get_test_company(self, obj):
        return {
            "is_test_company": obj.connection.is_test_company,
            "verified_identifier": obj.connection.verified_company_identifier,
            "connector_allowlisted": bool(obj.connection.test_connector_identifier),
            "authorized": self.get_test_import_enabled(obj),
        }


class TallyLedgerSyncActionSerializer(serializers.ModelSerializer):
    actor_name = serializers.CharField(source="actor.username", read_only=True, default=None)

    class Meta:
        model = TallyLedgerSyncAction
        fields = ("id", "action", "previous_status", "new_status", "actor_name", "details", "created_at")


class TallyLedgerSyncJobSerializer(serializers.ModelSerializer):
    connection_name = serializers.CharField(source="connection.name", read_only=True)
    ledger_name = serializers.CharField(source="ledger.name", read_only=True, default=None)
    actions = serializers.SerializerMethodField()

    def get_actions(self, obj):
        return _owned_job_actions(obj, TallyLedgerSyncActionSerializer)
    outbound_writes_enabled = serializers.SerializerMethodField()
    test_import_enabled = serializers.SerializerMethodField()
    test_company = serializers.SerializerMethodField()
    snapshot_sha256 = serializers.SerializerMethodField()

    def get_snapshot_sha256(self, obj):
        from .services import ledger_snapshot_digest
        return ledger_snapshot_digest(obj.ledger_snapshot)

    class Meta:
        model = TallyLedgerSyncJob
        fields = (
            "id", "customer", "ledger", "ledger_name", "connection", "connection_name",
            "company_id", "workspace_revision", "snapshot_sha256",
            "operation", "customer_name", "gstin", "ledger_snapshot", "status",
            "job_type", "test_import_confirmed_at", "requested_by", "approved_by",
            "approved_at", "attempt_count", "last_attempt_at", "next_retry_at",
            "tally_ledger_identifier", "tally_response_status", "reconciliation_details",
            "verified_at", "error_code", "error_message", "created_at", "updated_at",
            "actions", "outbound_writes_enabled", "test_import_enabled", "test_company",
        )

    def get_outbound_writes_enabled(self, obj):
        return False

    def get_test_import_enabled(self, obj):
        from .services import test_connection_authorized
        return test_connection_authorized(obj.connection)

    def get_test_company(self, obj):
        return {
            "is_test_company": obj.connection.is_test_company,
            "verified_identifier": obj.connection.verified_company_identifier,
            "connector_allowlisted": bool(obj.connection.test_connector_identifier),
            "authorized": self.get_test_import_enabled(obj),
        }


class TallyLedgerDetailSerializer(TallyLedgerSerializer):
    class Meta(TallyLedgerSerializer.Meta):
        fields = TallyLedgerSerializer.Meta.fields + ("raw_xml", "raw_json")


class TallyStockMasterSerializer(serializers.ModelSerializer):
    connection_name = serializers.CharField(source="connection.name", read_only=True)

    class Meta:
        model = TallyStockMaster
        fields = (
            "id", "connection", "connection_name", "external_id", "name", "hsn",
            "hsn_source", "unit", "gst_classification", "parent_group", "guid", "alter_id",
            "opening_balance", "opening_unit", "closing_balance", "closing_unit",
            "verified_at", "last_seen_at", "is_stale",
        )


def validate_stock_chart_key(key, company_id, field):
    from apps.items.models import ItemType

    prefix = "size-chart:"
    if (not isinstance(key, str) or not key.startswith(prefix) or not key[len(prefix):].isascii()
            or not key[len(prefix):].isdigit() or len(key[len(prefix):]) > 18
            or not ItemType.objects.filter(pk=int(key[len(prefix):]), brand_id=company_id, is_active=True).exists()):
        raise serializers.ValidationError({field: "Select an active size chart from this company."})


class TallyStockMasterConfigurationSerializer(serializers.ModelSerializer):
    connection_name = serializers.CharField(source="connection.name", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True, default=None)
    verified_stock_master_name = serializers.CharField(
        source="verified_stock_master.name", read_only=True, default=None
    )

    class Meta:
        model = TallyStockMasterConfiguration
        fields = (
            "id", "company", "connection", "connection_name", "description", "hsn",
            "unit", "gst_rate", "cess_rate", "category", "item", "item_name", "verified_stock_master",
            "verified_stock_master_name", "verified_tally_identity",
            "mapping_status", "is_active", "created_at", "updated_at",
        )
        read_only_fields = (
            "company", "mapping_status", "verified_stock_master",
            "verified_tally_identity",
        )

    def validate(self, attrs):
        request = self.context.get("request")
        from .operating_scope import operational_connections
        from .permissions import admin_company
        from .stock_mapping import valid_hsn
        company = admin_company(request) if request else None
        connection = attrs.get("connection", getattr(self.instance, "connection", None))
        item = attrs.get("item", getattr(self.instance, "item", None))
        category = attrs.get("category", getattr(self.instance, "category", ""))
        active = attrs.get("is_active", getattr(self.instance, "is_active", True))
        if category and active and company:
            validate_stock_chart_key(category, company.pk, "category")
        if company and connection and not operational_connections(company.pk).filter(pk=connection.pk).exists():
            raise serializers.ValidationError({"connection": "Connection is outside the operational accounting workspace."})
        if company and item and item.brand_id != company.id:
            raise serializers.ValidationError({"item": "Item belongs to another company."})
        if active and connection:
            duplicates = TallyStockMasterConfiguration.objects.filter(connection=connection, is_active=True, item=item)
            if item is None:
                duplicates = duplicates.filter(category=category)
            if self.instance is not None:
                duplicates = duplicates.exclude(pk=self.instance.pk)
            if duplicates.exists():
                field = "item" if item is not None else "category"
                raise serializers.ValidationError({field: "An active configuration already exists for this mapping."})
        if not attrs.get("unit", getattr(self.instance, "unit", "")):
            raise serializers.ValidationError({"unit": "Unit is required."})
        hsn = attrs.get("hsn", getattr(self.instance, "hsn", ""))
        if not valid_hsn(hsn):
            raise serializers.ValidationError({"hsn": "HSN/SAC must contain 4, 6, or 8 digits."})
        gst_rate = attrs.get("gst_rate", getattr(self.instance, "gst_rate", None))
        if gst_rate is not None and (not gst_rate.is_finite() or gst_rate < 0 or gst_rate > 100):
            raise serializers.ValidationError({"gst_rate": "GST rate must be between 0 and 100."})
        cess_rate = attrs.get("cess_rate", getattr(self.instance, "cess_rate", None))
        if cess_rate is not None and (not cess_rate.is_finite() or cess_rate < 0 or cess_rate > 100):
            raise serializers.ValidationError({"cess_rate": "Cess rate must be between 0 and 100."})
        return attrs


class TallyGstRateInputSerializer(serializers.Serializer):
    component = serializers.ChoiceField(choices=TallyGstRate.COMPONENT_CHOICES)
    rate = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=0, max_value=100)
    effective_from = serializers.DateField(input_formats=["%Y%m%d", "%Y-%m-%d"])
    effective_to = serializers.DateField(input_formats=["%Y%m%d", "%Y-%m-%d"], required=False, allow_null=True)
    source = serializers.ChoiceField(choices=TallyGstRate.SOURCE_CHOICES)
    source_priority = serializers.IntegerField(min_value=0)
    supply_classification = serializers.CharField(required=False, allow_blank=True, default="")
    place_of_supply_code = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        if attrs.get("effective_to") and attrs["effective_to"] < attrs["effective_from"]:
            raise serializers.ValidationError("GST effective-to precedes effective-from.")
        return attrs


class TallyStockMasterInputSerializer(serializers.Serializer):
    gst_rates = TallyGstRateInputSerializer(many=True, required=False)
    external_id = serializers.CharField(max_length=255, trim_whitespace=True)
    name = serializers.CharField(max_length=255, trim_whitespace=True)
    hsn = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")
    hsn_source = serializers.ChoiceField(
        choices=TallyStockMaster.HSN_SOURCE_CHOICES,
        required=False,
        default="UNKNOWN",
    )
    unit = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    gst_classification = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default=""
    )
    parent_group = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    guid = serializers.CharField(max_length=255, required=False, allow_blank=True)
    alter_id = serializers.CharField(max_length=64, required=False, allow_blank=True)
    opening_balance = serializers.DecimalField(
        max_digits=18, decimal_places=6, required=False, allow_null=True
    )
    opening_unit = serializers.CharField(max_length=50, required=False, allow_blank=True)
    closing_balance = serializers.DecimalField(
        max_digits=18, decimal_places=6, required=False, allow_null=True
    )
    closing_unit = serializers.CharField(max_length=50, required=False, allow_blank=True)
    raw_xml = serializers.CharField(required=False, allow_blank=True, default="")


class TallyStockMasterBatchSerializer(serializers.Serializer):
    stock_masters = TallyStockMasterInputSerializer(many=True)


class TallyStockGroupInputSerializer(serializers.Serializer):
    external_id = serializers.CharField(max_length=255, trim_whitespace=True)
    name = serializers.CharField(max_length=255, trim_whitespace=True)
    parent_external_id = serializers.CharField(
        max_length=255, required=False, allow_blank=True
    )
    path = serializers.CharField(max_length=1000, required=False, allow_blank=True)
    depth = serializers.IntegerField(min_value=0, required=False)
    guid = serializers.CharField(max_length=255, required=False, allow_blank=True)
    hsn = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")


class TallyUnitInputSerializer(serializers.Serializer):
    external_id = serializers.CharField(max_length=255, trim_whitespace=True)
    name = serializers.CharField(max_length=255, trim_whitespace=True)
    formal_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True
    )
    decimal_places = serializers.IntegerField(min_value=0, required=False)
    guid = serializers.CharField(max_length=255, required=False, allow_blank=True)


class TallyVoucherTypeInputSerializer(serializers.Serializer):
    external_id = serializers.CharField(max_length=255, trim_whitespace=True)
    name = serializers.CharField(max_length=255, trim_whitespace=True)
    numbering_method = serializers.CharField(
        max_length=100, required=False, allow_blank=True
    )
    prefix = serializers.CharField(max_length=100, required=False, allow_blank=True)
    suffix = serializers.CharField(max_length=100, required=False, allow_blank=True)
    starting_number = serializers.IntegerField(required=False)
    width_of_number = serializers.IntegerField(required=False)
    prevent_duplicates = serializers.BooleanField(required=False)
    is_inventory_voucher = serializers.BooleanField(required=False, allow_null=True)
    guid = serializers.CharField(max_length=255, required=False, allow_blank=True)


class TallyGstRegistrationSerializer(serializers.ModelSerializer):
    class Meta:
        model = TallyGstRegistration
        fields = (
            "id",
            "external_id",
            "name",
            "gstin",
            "state",
            "registration_type",
            "effective_from",
            "is_active",
            "gstr1_periodicity",
            "last_seen_at",
            "verified_at",
        )
        read_only_fields = ("id", "last_seen_at", "verified_at")


class TallyGstRegistrationInputSerializer(serializers.Serializer):
    external_id = serializers.CharField(max_length=255, trim_whitespace=True)
    name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    gstin = serializers.CharField(max_length=15, required=False, allow_blank=True)
    state = serializers.CharField(max_length=100, required=False, allow_blank=True)
    registration_type = serializers.CharField(max_length=50, required=False, allow_blank=True)
    effective_from = serializers.DateField(required=False, allow_null=True)
    is_active = serializers.BooleanField(required=False, default=True)
    gstr1_periodicity = serializers.CharField(max_length=50, required=False, allow_blank=True)


class TallyMasterExtractionBatchSerializer(serializers.Serializer):
    stock_groups = TallyStockGroupInputSerializer(many=True, required=False, default=list)
    units = TallyUnitInputSerializer(many=True, required=False, default=list)
    voucher_types = TallyVoucherTypeInputSerializer(many=True, required=False, default=list)
    gst_registrations = TallyGstRegistrationInputSerializer(many=True, required=False, default=list)

    def validate_gst_registrations(self, value):
        # A row without a GSTIN is not a registration; drop it instead of
        # persisting an empty placeholder.
        return [row for row in value if str(row.get("gstin") or "").strip()]


class TallyStockGroupSerializer(serializers.ModelSerializer):
    connection_name = serializers.CharField(source="connection.name", read_only=True)

    class Meta:
        model = TallyStockGroup
        fields = (
            "id", "connection", "connection_name", "external_id", "name",
            "parent_external_id", "path", "depth", "guid", "hsn", "last_seen_at",
        )


class TallyUnitOfMeasureSerializer(serializers.ModelSerializer):
    connection_name = serializers.CharField(source="connection.name", read_only=True)

    class Meta:
        model = TallyUnitOfMeasure
        fields = (
            "id", "connection", "connection_name", "external_id", "name",
            "formal_name", "decimal_places", "guid", "last_seen_at",
        )


class TallyVoucherTypeSerializer(serializers.ModelSerializer):
    connection_name = serializers.CharField(source="connection.name", read_only=True)

    class Meta:
        model = TallyVoucherType
        fields = (
            "id", "connection", "connection_name", "external_id", "name",
            "numbering_method", "prefix", "suffix", "starting_number",
            "width_of_number", "prevent_duplicates", "is_inventory_voucher",
            "guid", "last_seen_at",
        )


class TallyVoucherAllocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = TallyVoucherBillAllocation
        fields = ("line_index", "bill_name", "bill_type", "amount")


class TallyVoucherEntrySerializer(serializers.ModelSerializer):
    bill_allocations = TallyVoucherAllocationSerializer(many=True, read_only=True)

    class Meta:
        model = TallyVoucherEntry
        fields = (
            "line_index",
            "ledger",
            "ledger_name",
            "amount",
            "is_deemed_positive",
            "bill_name",
            "bill_credit_period",
            "due_date",
            "bill_allocations",
        )


class TallyVoucherSerializer(serializers.ModelSerializer):
    financial_verification = serializers.SerializerMethodField()
    financial_as_of = serializers.DateTimeField(read_only=True, default=None)

    def get_financial_verification(self, obj):
        if obj.source_transport == "FINANCE":
            return "VERIFIED_FINANCIAL"
        return "INVOICE_ASSOCIATION_ONLY" if obj.source_transport == "SYNTHETIC" else "UNVERIFIED_GENERIC"
    connection_name = serializers.CharField(source="connection.name", read_only=True, default=None)

    class Meta:
        model = TallyVoucher
        fields = (
            "id",
            "external_id",
            "alter_id",
            "voucher_number",
            "voucher_date",
            "voucher_type",
            "narration",
            "party_ledger_name",
            "reference_number",
            "is_cancelled",
            "is_optional",
            "source_transport",
            "financial_verification",
            "financial_as_of",
            "connection_name",
            "last_seen_at",
        )


class TallyVoucherDetailSerializer(TallyVoucherSerializer):
    entries = TallyVoucherEntrySerializer(many=True, read_only=True)

    class Meta(TallyVoucherSerializer.Meta):
        fields = TallyVoucherSerializer.Meta.fields + ("entries", "raw_xml")


class TallyAgentSummarySerializer(serializers.ModelSerializer):
    display_name = serializers.SerializerMethodField()

    class Meta:
        model = TallyAgent
        fields = (
            "id",
            "identifier",
            "name",
            "display_name",
            "machine_name",
            "app_version",
            "is_active",
            "registered_at",
            "last_seen_at",
        )

    def get_display_name(self, obj):
        return obj.name or str(obj.identifier)


class TallyConnectionSerializer(serializers.ModelSerializer):
    agent = TallyAgentSummarySerializer(read_only=True)

    class Meta:
        model = TallyCompanyConnection
        fields = (
            "id",
            "external_id",
            "name",
            "status",
            "is_enabled",
            "last_sync_at",
            "last_successful_sync_at",
            "connector_last_seen_at",
            "last_error",
            "agent",
        )


class TallySyncRunSerializer(serializers.ModelSerializer):
    snapshot_status = serializers.CharField(
        source="snapshot.status", read_only=True, default=None
    )
    connection_name = serializers.CharField(source="connection.name", read_only=True, default=None)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["received_ledger_count"], data["total_ledger_count"] = _ledger_progress(instance)
        return data

    class Meta:
        model = TallySyncRun
        fields = (
            "sync_id",
            "status",
            "source_snapshot_at",
            "started_at",
            "completed_at",
            "expected_batches",
            "received_batches",
            "total_ledger_count",
            "received_ledger_count",
            "expected_voucher_batches",
            "received_voucher_batches",
            "total_voucher_count",
            "received_voucher_count",
            "errors",
            "snapshot_status",
            "connection_name",
        )


class TallySyncBatchSerializer(serializers.ModelSerializer):
    class Meta:
        model = TallySyncBatch
        fields = ("batch_index", "record_count", "payload_hash", "received_at")


class TallyVoucherBatchReadSerializer(serializers.ModelSerializer):
    class Meta:
        model = TallyVoucherBatch
        fields = ("batch_index", "record_count", "payload_hash", "received_at")


class TallySnapshotSummarySerializer(serializers.ModelSerializer):
    connection_name = serializers.CharField(source="connection.name", read_only=True)

    class Meta:
        model = TallyOutstandingSnapshot
        fields = (
            "id",
            "snapshot_at",
            "status",
            "total_receivable",
            "total_credit",
            "currency",
            "completed_at",
            "connection_name",
        )


class TallyGroupAssignmentSerializer(serializers.ModelSerializer):
    agent_name = serializers.CharField(source="agent.user.username", read_only=True)
    agent_display_name = serializers.CharField(source="agent.user.display_name", read_only=True)
    group_name = serializers.CharField(source="group.name", read_only=True)
    group_path = serializers.CharField(source="group.path", read_only=True)

    class Meta:
        model = TallyAgentGroupAssignment
        fields = (
            "id",
            "agent",
            "agent_name",
            "agent_display_name",
            "group",
            "group_name",
            "group_path",
            "include_nested",
            "created_at",
            "updated_at",
        )


class TallyAgentOptionSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source="user.username", read_only=True)
    display_name = serializers.CharField(source="user.display_name", read_only=True)
    email = serializers.CharField(source="user.email", read_only=True)

    class Meta:
        model = Agent
        fields = ("id", "username", "display_name", "email", "contact", "is_active")


class TallyOutstandingLineSerializer(serializers.ModelSerializer):
    ledger_name = serializers.CharField(source="ledger.name", read_only=True)
    ledger_external_id = serializers.CharField(source="ledger.external_id", read_only=True)
    group_path = serializers.CharField(source="ledger.group_path", read_only=True)
    customer_name = serializers.CharField(source="ledger.customer.name", read_only=True, default=None)
    customer = serializers.IntegerField(
        source="ledger.customer_id", read_only=True, allow_null=True
    )
    existing_agent = serializers.SerializerMethodField()
    snapshot_at = serializers.DateTimeField(source="snapshot.snapshot_at", read_only=True)
    connection_name = serializers.CharField(source="snapshot.connection.name", read_only=True)
    source_classification = serializers.CharField(source="source_evidence.balance_type", read_only=True)
    on_account_receivable = serializers.CharField(source="source_evidence.on_account_receivable", read_only=True)
    on_account_credit = serializers.CharField(source="source_evidence.on_account_credit", read_only=True)

    class Meta:
        model = TallyCustomerOutstanding
        fields = (
            "id",
            "ledger",
            "ledger_name",
            "ledger_external_id",
            "group_path",
            "customer",
            "customer_name",
            "existing_agent",
            "signed_balance",
            "source_classification",
            "receivable_amount",
            "credit_amount",
            "on_account_receivable",
            "on_account_credit",
            "currency",
            "snapshot_at",
            "connection_name",
            "last_synced_at",
        )

    def get_existing_agent(self, obj):
        if obj.ledger.customer_id and obj.ledger.customer.agent_id:
            return {
                "id": obj.ledger.customer.agent_id,
                "name": obj.ledger.customer.agent.user.username,
            }
        return None


class TallyAssignmentInputSerializer(serializers.Serializer):
    group = serializers.PrimaryKeyRelatedField(queryset=TallyLedgerGroup.objects.all())
    include_nested = serializers.BooleanField(required=False, default=True)


class TallyGroupAssignmentBulkSerializer(serializers.Serializer):
    agent = serializers.PrimaryKeyRelatedField(queryset=Agent.objects.all())
    assignments = TallyAssignmentInputSerializer(many=True)


class TallyRegistrationKeyCreateSerializer(serializers.Serializer):
    external_id = serializers.CharField(max_length=200, trim_whitespace=True)
    tally_company_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )
    agent_name = serializers.CharField(
        max_length=200, required=False, allow_blank=True, default=""
    )


class TallyRegistrationKeySerializer(serializers.ModelSerializer):
    key = serializers.CharField(read_only=True)

    class Meta:
        model = TallyRegistrationKey
        fields = ("id", "key_prefix", "key", "expires_at", "used_at", "revoked_at", "created_at")


class TallyMappingRuleSerializer(serializers.ModelSerializer):
    ledger_id = serializers.PrimaryKeyRelatedField(
        source="ledger", queryset=TallyLedger.objects.none(), required=False, allow_null=True
    )
    inventory_group_id = serializers.PrimaryKeyRelatedField(
        source="inventory_group", queryset=TallyStockGroup.objects.none(), required=False, allow_null=True
    )
    stock_master_id = serializers.PrimaryKeyRelatedField(
        source="stock_master", queryset=TallyStockMaster.objects.none(), required=False, allow_null=True
    )

    class Meta:
        model = TallyMappingRule
        fields = ("id", "rule_name", "description", "match_condition", "action",
                    "priority", "mode", "ledger_id", "inventory_group_id",
                    "stock_master_id", "category_filter", "is_active", "created_at", "updated_at")
        read_only_fields = ("id", "created_at", "updated_at")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        connection = self.context.get("connection")
        if connection:
            scoped = {"connection": connection, "company": connection.company}
            self.fields["ledger_id"].queryset = TallyLedger.objects.filter(**scoped)
            self.fields["inventory_group_id"].queryset = TallyStockGroup.objects.filter(**scoped)
            self.fields["stock_master_id"].queryset = TallyStockMaster.objects.filter(**scoped)

    def validate_match_condition(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Match condition must be a JSON object.")
        return value

    def validate_action(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Action must be a JSON object.")
        master_fields = {
            "verified_tally_identity", "tally_stock_item_name", "stock_master_id",
            "ledger_id", "ledger_name", "sales_ledger", "inventory_group_id",
            "inventory_group_name", "stock_mapping_status", "hsn", "unit",
            "gst_rate", "cess_rate",
        }
        if master_fields.intersection(value):
            raise serializers.ValidationError(
                "Imported master, HSN/unit and tax-rate values must use typed fields, not action JSON."
            )
        return value

    def validate(self, attrs):
        connection = self.context.get("connection")
        if connection is None:
            raise serializers.ValidationError("A scoped Tally connection is required.")
        if attrs.get("is_active", getattr(self.instance, "is_active", True)):
            chart_key = attrs.get("category_filter", getattr(self.instance, "category_filter", ""))
            if chart_key:
                validate_stock_chart_key(chart_key, connection.company_id, "category_filter")
            condition = attrs.get("match_condition", getattr(self.instance, "match_condition", {}))
            for field in ("category", "item_category"):
                if field in condition:
                    validate_stock_chart_key(condition[field], connection.company_id, "match_condition")
        for field in ("ledger", "inventory_group", "stock_master"):
            master = attrs.get(field)
            if master and (master.connection_id != connection.pk or master.company_id != connection.company_id):
                raise serializers.ValidationError({field: "Master must belong to this Tally connection."})
        return attrs


class TallyTaxLedgerRuleSerializer(serializers.ModelSerializer):
    ledger_id = serializers.PrimaryKeyRelatedField(
        source="ledger", queryset=TallyLedger.objects.none(), required=True, allow_null=False
    )
    ledger_name = serializers.CharField(source="ledger.name", read_only=True, default="")

    class Meta:
        model = TallyTaxLedgerRule
        fields = ("id", "rule_name", "description", "tax_kind", "rate_thresholds",
                    "place_of_supply_codes", "ledger_id", "ledger_name", "is_active",
                    "created_at", "updated_at")
        read_only_fields = ("id", "ledger_name", "created_at", "updated_at")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        connection = self.context.get("connection")
        if connection:
            self.fields["ledger_id"].queryset = TallyLedger.objects.filter(
                connection=connection, company=connection.company
            )

    def validate_rate_thresholds(self, value):
        if not isinstance(value, list) or not value:
            raise serializers.ValidationError("At least one explicit rate range is required.")
        for bound in value:
            if not isinstance(bound, dict) or not {"min_rate", "max_rate"} <= bound.keys():
                raise serializers.ValidationError("Each range requires min_rate and max_rate.")
            try:
                lower, upper = Decimal(str(bound["min_rate"])), Decimal(str(bound["max_rate"]))
            except (InvalidOperation, TypeError, ValueError):
                raise serializers.ValidationError("Tax rate ranges must be numeric.")
            if not lower.is_finite() or not upper.is_finite() or lower < 0 or upper > 100 or lower > upper:
                raise serializers.ValidationError("Tax rate ranges must be ordered values between 0 and 100.")
        return value

    def validate_place_of_supply_codes(self, value):
        from .gst import INDIAN_STATES
        if not isinstance(value, list):
            raise serializers.ValidationError("Place-of-supply codes must be a list.")
        codes = [str(code).strip().zfill(2) for code in value]
        if any(code not in INDIAN_STATES for code in codes):
            raise serializers.ValidationError("Each place-of-supply code must be an Indian state/UT code.")
        return list(dict.fromkeys(codes))

    def validate_tax_kind(self, value):
        return "UTGST" if value == "UGST" else value

    def validate(self, attrs):
        connection = self.context.get("connection")
        ledger = attrs.get("ledger", getattr(self.instance, "ledger", None))
        if connection is None:
            raise serializers.ValidationError("A scoped Tally connection is required.")
        if ledger and (ledger.connection_id != connection.pk or ledger.company_id != connection.company_id):
            raise serializers.ValidationError({"ledger_id": "Ledger must belong to this Tally connection."})
        return attrs


class TallyConnectorKeyCreateSerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=100, required=False, allow_blank=True, default=""
    )
    expires_in_days = serializers.IntegerField(
        min_value=1, max_value=3650, required=False, allow_null=True, default=None
    )


class TallyConnectorKeySerializer(serializers.ModelSerializer):
    status = serializers.SerializerMethodField()

    class Meta:
        model = TallyConnectorApiKey
        fields = (
            "id",
            "name",
            "key_prefix",
            "status",
            "expires_at",
            "last_used_at",
            "revoked_at",
            "created_at",
        )

    def get_status(self, obj):
        if obj.revoked_at:
            return "revoked"
        if obj.expires_at and obj.expires_at <= timezone.now():
            return "expired"
        return "active"


class TallyConnectorMapSerializer(serializers.Serializer):
    tally_company_identifier = serializers.CharField(
        max_length=200, trim_whitespace=True
    )
    tally_company_name = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default=""
    )


class TallyGstRateSerializer(serializers.ModelSerializer):
    connection_name = serializers.CharField(source="connection.name", read_only=True)
    stock_master_name = serializers.CharField(
        source="stock_master.name", read_only=True, default=None
    )

    class Meta:
        model = TallyGstRate
        fields = (
            "id", "company", "connection", "connection_name", "stock_master",
            "stock_master_name", "component", "rate", "effective_from",
            "effective_to", "source", "source_priority", "supply_classification",
            "place_of_supply_code", "is_active", "last_seen_at",
            "created_at", "updated_at",
        )
        read_only_fields = ("company", "connection", "created_at", "updated_at")

