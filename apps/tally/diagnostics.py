"""Stable diagnostic contract for Tally importer and invoice readiness.

The admin UI is not part of this phase; these codes are the contract a future
admin diagnostics screen should render. ``invoice_blocking`` is independent of
``severity``: the readiness gate uses it directly.
"""

DIAGNOSTIC_CODES = frozenset({
    "stock_export_failed",
    "stock_item_hsn_missing",
    "voucher_inventory_capability_unverified",
    "voucher_numbering_unverified",
    "voucher_numbering_invalid",
    "connector_run_unattributed",
    "invoice_stock_master_missing",
    "invoice_stock_master_incomplete",
    "sales_ledger_classification_invalid",
    "tax_ledgers_missing",
    "stock_mapping_incomplete",
    "stock_masters_not_imported",
    "stock_mapping_coverage",
    "stock_item_unit_missing",
    "stock_balance_unknown",
    "mapping_rule_no_match",
    "mapping_rule_ambiguous",
    "mapping_rule_incomplete",
    "mapping_rule_prohibited",
    "tax_ledger_rule_no_match",
    "tax_ledger_rule_ambiguous",
    "tax_ledger_rule_incomplete",
    "tax_ledger_ownership_mismatch",
    "optional_voucher_policy_violation",
    "optional_capability_unverified",
    "optional_readback_unverified",
    "optional_finalization_unverified",
    "invoice_mode_mismatch",
    "invoice_representation_missing",
    "invoice_representation_unverified",
    "stock_neutral_invoice_unverified",
    "gst_rate_missing",
    "cess_rate_missing",
    "gst_rate_invalid",
    "supplier_gstin_missing",
    "supplier_gstin_ambiguous",
    "rule_engine_disabled",
    "voucher_type_not_found",
    "voucher_type_not_inventory",
})


def diagnostic(
    code,
    message,
    severity="error",
    action="Review accounting configuration.",
    invoice_blocking=None,
):
    if invoice_blocking is None:
        invoice_blocking = severity == "error"
    return {
        "code": code,
        "message": message,
        "severity": severity,
        "action": action,
        "invoice_blocking": invoice_blocking,
    }
