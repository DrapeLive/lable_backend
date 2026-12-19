from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.business.models import Brand
from apps.customers.models import Customer
from apps.tally.models import TallyCompanyConnection, TallyLedger
from apps.tally import gst
from apps.tally.customer_workflow import _propagate_customer_fields_from_ledger


class Command(BaseCommand):
    help = (
        "Backfill Customer.state, state_code, gst_registration_type, country, pincode, pan "
        "from linked TallyLedger. Dry-run by default; use --apply to commit."
    )

    def add_arguments(self, parser):
        parser.add_argument("--company", type=int, required=True, help="StockFlow Brand id")
        parser.add_argument("--connection", type=int, help="TallyCompanyConnection id (optional)")
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply changes (default: dry-run only)",
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Print detailed per-record output",
        )

    def handle(self, *args, **options):
        company_id = options["company"]
        connection_id = options.get("connection")
        apply_changes = options["apply"]
        verbose = options["verbose"]

        try:
            company = Brand.objects.get(pk=company_id)
        except Brand.DoesNotExist:
            raise CommandError(f"Company {company_id} not found.")

        connections = TallyCompanyConnection.objects.filter(company=company)
        if connection_id:
            connections = connections.filter(pk=connection_id)
        connections = list(connections)

        if not connections:
            raise CommandError("No matching Tally connections found.")

        self.stdout.write(f"Processing {len(connections)} connection(s) for company {company.name}...")

        total_updated = 0
        total_conflicts = 0
        total_skipped = 0

        for connection in connections:
            self.stdout.write(f"\n=== Connection: {connection.name} ({connection.id}) ===")

            customers = Customer.objects.filter(
                company=company,
                source="TALLY",
                tally_ledger__connection=connection,
            ).select_related("tally_ledger")

            if not customers.exists():
                self.stdout.write("  No TALLY-sourced customers linked to this connection.")
                continue

            for customer in customers:
                ledger = customer.tally_ledger
                if not ledger:
                    if verbose:
                        self.stdout.write(f"  [SKIP] Customer {customer.pk} ({customer.name}): no linked ledger")
                    total_skipped += 1
                    continue

                # Track what would change
                changes = {}
                conflicts = {}

                # State / state_code
                if ledger.state and not customer.state:
                    state_name = ledger.state.strip()
                    state_code = gst.STATE_NAMES.get(state_name)
                    _, state_errors = gst.validate_state_and_gstin(state_name, state_code, customer.gst)
                    if state_code and "state_gstin_mismatch" not in state_errors:
                        changes["state"] = (customer.state, state_name)
                        changes["state_code"] = (customer.state_code, state_code)
                    elif state_code:
                        conflicts["state"] = (
                            f"Ledger state '{state_name}' (code {state_code}) conflicts with "
                            f"GSTIN state '{gst.gst_state_code(customer.gst[:2])}'"
                        )
                    else:
                        conflicts["state"] = f"Unknown state name: '{state_name}'"
                elif ledger.state and customer.state and customer.state.strip().lower() != ledger.state.strip().lower():
                    conflicts["state"] = f"Customer has '{customer.state}', ledger has '{ledger.state}'"

                # GST registration type
                if ledger.gst_registration_type and not customer.gst_registration_type:
                    normalized = gst.normalize_gst_registration_type(ledger.gst_registration_type)
                    valid_types = {"REGULAR", "COMPOSITION", "UNREGISTERED", "COMPOSITION_UNREGISTERED", "CONSUMER", "OTHER"}
                    if normalized in valid_types:
                        changes["gst_registration_type"] = (customer.gst_registration_type, normalized)
                elif ledger.gst_registration_type and customer.gst_registration_type:
                    normalized = gst.normalize_gst_registration_type(ledger.gst_registration_type)
                    if normalized != customer.gst_registration_type:
                        conflicts["gst_registration_type"] = (
                            f"Customer has '{customer.gst_registration_type}', ledger has '{normalized}'"
                        )

                # Country
                if ledger.country and not customer.country:
                    raw = ledger.country.strip()
                    if raw.upper() in ("INDIA", "BHARAT"):
                        raw = "IN"
                    changes["country"] = (customer.country, raw[:8] or "IN")
                elif ledger.country and customer.country:
                    raw = ledger.country.strip()
                    if raw.upper() in ("INDIA", "BHARAT"):
                        raw = "IN"
                    if customer.country != raw[:8]:
                        conflicts["country"] = f"Customer has '{customer.country}', ledger has '{ledger.country}'"

                # Pincode
                if ledger.pincode and not customer.pincode:
                    changes["pincode"] = (customer.pincode, ledger.pincode.strip()[:20])
                elif ledger.pincode and customer.pincode and customer.pincode != ledger.pincode.strip()[:20]:
                    conflicts["pincode"] = f"Customer has '{customer.pincode}', ledger has '{ledger.pincode}'"

                # PAN
                if ledger.pan and not customer.pan:
                    changes["pan"] = (customer.pan, ledger.pan.strip()[:20])
                elif ledger.pan and customer.pan and customer.pan != ledger.pan.strip()[:20]:
                    conflicts["pan"] = f"Customer has '{customer.pan}', ledger has '{ledger.pan}'"

                # Existing GST identity consistency (never auto-fixed, only reported)
                _, existing_errors = gst.validate_state_and_gstin(
                    customer.state, customer.state_code, customer.gst)
                if "state_gstin_mismatch" in existing_errors:
                    conflicts["gst"] = (
                        f"Customer state_code '{customer.state_code}' does not match "
                        f"GSTIN state '{gst.gst_state_code(customer.gst[:2])}'"
                    )
                elif "state_code_unknown" in existing_errors:
                    conflicts["gst"] = f"Customer state_code '{customer.state_code}' is not a known GST state"

                # Place of supply — derived only from internally consistent state info,
                # and only when the state itself has no unresolved conflict.
                pos_blocked = "state" in conflicts or "gst" in conflicts
                pos_code = gst.gst_state_code(customer.state_code)
                if not pos_blocked and pos_code in gst.INDIAN_STATES and (not customer.state or
                        gst.STATE_NAMES.get(customer.state) == pos_code):
                    if not customer.place_of_supply:
                        changes["place_of_supply"] = (customer.place_of_supply,
                                                      customer.state or gst.gst_state_name(pos_code))
                    if not customer.place_of_supply_code:
                        changes["place_of_supply_code"] = (customer.place_of_supply_code, pos_code)
                elif not pos_blocked and not customer.state_code and customer.state and \
                        gst.STATE_NAMES.get(customer.state) and not customer.place_of_supply:
                    changes["place_of_supply"] = (customer.place_of_supply, customer.state)

                if changes:
                    if verbose:
                        self.stdout.write(
                            f"  [UPDATE] Customer {customer.pk} ({customer.name}): "
                            + ", ".join(f"{k}: '{v[0]}' -> '{v[1]}'" for k, v in changes.items())
                        )
                    total_updated += 1
                else:
                    if verbose:
                        self.stdout.write(f"  [OK] Customer {customer.pk} ({customer.name}): no changes needed")
                    total_skipped += 1

                if conflicts:
                    self.stdout.write(
                        self.style.WARNING(
                            f"  [CONFLICT] Customer {customer.pk} ({customer.name}): "
                            + "; ".join(f"{k}: {v}" for k, v in conflicts.items())
                        )
                    )
                    total_conflicts += 1

                if apply_changes and changes:
                    with transaction.atomic():
                        customer.refresh_from_db()
                        _propagate_customer_fields_from_ledger(customer, ledger)
                        customer.save(update_fields=[
                            "state", "state_code", "gst_registration_type",
                            "country", "pincode", "pan",
                            "place_of_supply", "place_of_supply_code",
                        ])

        self.stdout.write("\n=== Summary ===")
        self.stdout.write(f"Records that would be updated: {total_updated}")
        self.stdout.write(f"Records with conflicts (not auto-resolved): {total_conflicts}")
        self.stdout.write(f"Records skipped (no linked ledger or no changes): {total_skipped}")

        if not apply_changes:
            self.stdout.write(self.style.NOTICE("\nDry-run complete. Re-run with --apply to commit changes."))
        else:
            self.stdout.write(self.style.SUCCESS("\nBackfill applied successfully."))