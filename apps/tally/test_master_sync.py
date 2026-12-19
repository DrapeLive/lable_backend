import json
import os
from copy import deepcopy
from time import perf_counter
from types import SimpleNamespace
from unittest import mock, skipUnless
from uuid import UUID, uuid4

from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils import timezone

from apps.business.datasets import operating_context
from apps.business.models import Brand
from apps.business.test_commercial_relationships import accounting_fixture
from apps.customers.models import Customer

from .models import (TallyGstRate, TallyLedger, TallyMasterCheckpoint, TallyStockMaster,
                     TallyStockMasterConfiguration, TallySyncRequest, TallySyncRun)
from .master_sync import (ACTUAL, ACTUAL_CATALOG, ACTUAL_CUSTOMERS, ACTUAL_LEDGER_ADDITIONS, ACTUAL_SETUP,
                          CATALOG_FIELDS, COMPONENTS, LEDGER_REFERENCE_CHANGED)
from .services import canonical_hash
from .stock_mapping import current_master_run, explicit_mapping_issue, seen_in_master_run
from .test_activation import ActivationFixture
from . import test_fleet


class HostedCustomerQualificationTests(SimpleTestCase):
    def test_invoice_setup_baseline_can_admit_qualified_ledger_only_refresh(self):
        from . import master_sync

        scope = {
            "connection": 1, "dataset": 2, "agent": 3, "company_guid": str(uuid4()),
            "workspace_revision": 4, "epoch": str(uuid4()), "onboarding_decision": 5,
            "provider_version": "test-build", "provider_edition": "test-edition",
            "profile": ACTUAL_SETUP, "components": {"ledger_groups": {}, "ledgers": {}, "voucher_types": {}},
        }
        technical = SimpleNamespace(pk=1, dataset_id=2, company_id=6, dataset_observed_guid=scope["company_guid"])
        actor = SimpleNamespace(pk=3)
        qualifications = {"test-build": {"edition": "test-edition", "evidence_digest": "a" * 64}}
        with override_settings(TALLY_CUSTOMER_CENSUS_QUALIFICATIONS=qualifications), \
                mock.patch("apps.tally.company_onboarding.enabled", return_value=True), \
                mock.patch("apps.tally.company_onboarding.active_scope", return_value=scope), \
                mock.patch.object(master_sync, "_require_registered"), \
                mock.patch.object(master_sync, "operating_context", return_value=SimpleNamespace(provenance=4)), \
                mock.patch.object(master_sync, "_rows") as checkpoints:
            query = checkpoints.return_value.filter
            query.return_value.count.return_value = 2
            approved = master_sync.require_actual(technical, actor)
            self.assertTrue(approved["customer_statistics"])
            self.assertTrue(master_sync.actual_profile_allowed(approved, ACTUAL_LEDGER_ADDITIONS))
            self.assertIn(ACTUAL_SETUP, query.call_args.kwargs["source__version__in"])
            query.return_value.count.return_value = 1
            self.assertFalse(master_sync.actual_profile_allowed(master_sync.require_actual(technical, actor), ACTUAL_LEDGER_ADDITIONS))

    @override_settings(TALLY_ACTUAL_HTTPS_HOST="backendtest.xlapparals.in")
    def test_hosted_commercial_testing_requires_a_scoped_user(self):
        from .qualification_http import local_qualification_only

        headers = {"HTTP_HOST": "backendtest.xlapparals.in", "HTTP_X_FORWARDED_PROTO": "https", "HTTP_CF_RAY": "fixture"}
        approved = dict.fromkeys(("connection", "dataset", "agent", "workspace_revision", "company",
                                  "company_guid", "endpoint"), 1)
        approved.update(components={"ledgers": {}}, commercial_testing_brand=7, optional_sales={"prepare": True})
        factory = RequestFactory()
        gate = local_qualification_only(lambda request: HttpResponse(
            str(getattr(request, "tally_commercial_testing_brand", "allowed"))))
        with (mock.patch("apps.tally.qualification_http.require_actual_database", return_value=approved),
              mock.patch("apps.tally.qualification_http.HTTPJWTAuthentication.authenticate") as authenticate):
            authenticate.return_value = None
            self.assertEqual(gate(factory.get("/api/items/", **headers)).status_code, 401)
            self.assertEqual(gate(factory.post("/api/tally/assignments/", **headers)).status_code, 401)
            authenticate.return_value = (SimpleNamespace(brand_id=8, role="ADMIN", is_superuser=False), None)
            self.assertEqual(gate(factory.post("/api/orders/", **headers)).status_code, 403)
            self.assertEqual(gate(factory.delete("/api/tally/assignments/1/", **headers)).status_code, 403)
            authenticate.return_value = (SimpleNamespace(brand_id=7, role="ADMIN", is_superuser=True), None)
            self.assertEqual(gate(factory.get("/api/customers/", **headers)).status_code, 403)
            authenticate.return_value = (SimpleNamespace(brand_id=7, role="AGENT", is_superuser=False), None)
            self.assertEqual(gate(factory.post("/api/tally/assignments/", **headers)).status_code, 403)
            authenticate.return_value = (SimpleNamespace(brand_id=7, role="ADMIN", is_superuser=False), None)
            for route in ("/api/items/", "/api/orders/", "/api/dashboard/analytics/", "/api/sync/changes/", "/api/transports/active/"):
                self.assertEqual(gate(factory.get(route, **headers)).status_code, 200)
            for route in ("/api/orders/", "/api/orders/3/dispatch/", "/api/agents/"):
                self.assertEqual(gate(factory.post(route, **headers)).status_code, 200)
            self.assertEqual(gate(factory.post("/api/tally/assignments/", **headers)).status_code, 200)
            self.assertEqual(gate(factory.delete("/api/tally/assignments/1/", **headers)).status_code, 200)
            self.assertEqual(gate(factory.patch("/api/orders/order-items/3/", {}, **headers)).status_code, 200)
            self.assertEqual(gate(factory.post("/api/auth/login/", **headers)).content, b"7")
            for route in ("/api/docs/", "/api/tally/connector/invoice-sync/", "/api/tally/connector/ledger-sync/",
                          "/api/tally/connections/1/activate/", "/api/tally/assignments/bulk/", "/api/transports/"):
                self.assertEqual(gate(factory.post(route, **headers)).status_code, 403)

    @override_settings(TALLY_ACTUAL_HTTPS_HOST="backendtest.xlapparals.in")
    def test_https_requires_the_test_origin_and_holds_accounting(self):
        from .qualification_http import local_qualification_only

        headers = {"HTTP_HOST": "backendtest.xlapparals.in", "HTTP_X_FORWARDED_PROTO": "https", "HTTP_CF_RAY": "fixture"}
        approved = dict.fromkeys(("connection", "dataset", "agent", "workspace_revision", "company",
                                  "company_guid", "endpoint"), 1)
        approved.update(components={"ledgers": {}}, financial_approvals={"LEDGER_BALANCE": {}},
                        optional_sales={"prepare": True, "job_id": 1})
        factory = RequestFactory()
        check = local_qualification_only(lambda request: HttpResponse())
        with mock.patch("apps.tally.qualification_http.require_actual_database", return_value=approved):
            self.assertEqual(check(factory.get("/api/tally/ledgers/", **headers)).status_code, 200)
            self.assertEqual(check(factory.get("/api/tally/ledgers/1/", {"part": "vouchers"}, **headers)).status_code, 403)
            self.assertEqual(check(factory.get("/api/tally/sync-requests/", **headers)).status_code, 200)
            self.assertEqual(check(factory.get("/api/tally/sync-runs/", **headers)).status_code, 200)
            self.assertEqual(check(factory.get("/api/tally/ledgers/", HTTP_HOST=headers["HTTP_HOST"])).status_code, 403)
            self.assertEqual(check(factory.post("/api/tally/sync/start/", {"financial_capture": {}},
                                                content_type="application/json", **headers)).status_code, 403)
            self.assertEqual(check(factory.post("/api/tally/connector/fleet/", {"action": "claim_optional_invoice"},
                                                content_type="application/json", **headers)).status_code, 403)

    @override_settings(TALLY_ACTUAL_HTTPS_HOST="backendtest.xlapparals.in")
    def test_https_tally_pages_allow_review_without_admitting_changes(self):
        from .qualification_http import local_qualification_only

        headers = {"HTTP_HOST": "backendtest.xlapparals.in", "HTTP_X_FORWARDED_PROTO": "https", "HTTP_CF_RAY": "fixture"}
        approved = dict.fromkeys(("connection", "dataset", "agent", "workspace_revision", "company",
                                  "company_guid", "endpoint"), 1)
        approved.update(components={"ledgers": {}}, financial_approvals={"POSTED_MOVEMENTS": {}, "LEDGER_BALANCE": {}})
        factory = RequestFactory()
        check = local_qualification_only(lambda request: HttpResponse())
        with mock.patch("apps.tally.qualification_http.require_actual_database", return_value=approved):
            for route in ("customer-groups/", "stock-masters/", "agents/", "diagnostics/", "incidents/",
                          "management-audit/", "invoice-sync/", "ledger-sync/", "customer-migration/",
                          "connections/1/accounting-readiness/", "ledgers/1/", "vouchers/1/", "outstanding/summary/"):
                with self.subTest(route=route):
                    self.assertEqual(check(factory.get(f"/api/tally/{route}", **headers)).status_code, 200)
            for route in ("assignments/", "customer-migration/", "invoice-sync/", "stock-master-configurations/"):
                with self.subTest(write=route):
                    self.assertEqual(check(factory.post(f"/api/tally/{route}", **headers)).status_code, 403)
            self.assertEqual(check(factory.get("/api/tally/ledgers/1/", {"part": "vouchers"}, **headers)).status_code, 200)
            self.assertEqual(check(factory.get("/api/tally/connections/2/accounting-readiness/", **headers)).status_code, 403)
            self.assertEqual(check(factory.get("/api/tally/outstanding/summary/", {"report": "financial", "part": "bills"},
                                               **headers)).status_code, 403)

    @override_settings(TALLY_ACTUAL_HTTPS_HOST="backendtest.xlapparals.in")
    def test_https_customer_profile_allows_only_scoped_order_history_and_agent_reads(self):
        from .qualification_http import local_qualification_only

        headers = {"HTTP_HOST": "backendtest.xlapparals.in", "HTTP_X_FORWARDED_PROTO": "https", "HTTP_CF_RAY": "fixture"}
        approved = dict.fromkeys(("connection", "dataset", "agent", "workspace_revision", "company",
                                  "company_guid", "endpoint"), 1)
        approved["components"] = {"ledgers": {}}
        factory = RequestFactory()
        check = local_qualification_only(lambda request: HttpResponse(
            "history" if getattr(request, "tally_hosted_customer_history", False) else "read"))
        with mock.patch("apps.tally.qualification_http.require_actual_database", return_value=approved):
            self.assertEqual(check(factory.get("/api/agents/", **headers)).content, b"read")
            self.assertEqual(check(factory.get("/api/orders/", {"customer": 7, "page": 1, "page_size": 50},
                                               **headers)).content, b"history")
            for query in ({}, {"customer": [7, 8]}, {"customer": "missing"}, {"customer": 7, "status": "draft"}):
                self.assertEqual(check(factory.get("/api/orders/", query, **headers)).status_code, 403)
            for route in ("/api/agents/", "/api/orders/?customer=7", "/api/customers/7/"):
                self.assertEqual(check(factory.post(route, **headers)).status_code, 403)


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires disposable PostgreSQL")
@override_settings(TALLY_SYNTHETIC_MASTER_ENABLED=True, TALLY_SYNTHETIC_FLEET_ENABLED=True)
class MasterSyncFixture(ActivationFixture):
    fleet_url = test_fleet.FleetTests.fleet_url
    claims_url = test_fleet.FleetTests.claims_url
    clear = test_fleet.FleetTests.clear
    admin_fleet = test_fleet.FleetTests.admin_fleet
    post = test_fleet.FleetTests.post
    get = test_fleet.FleetTests.get
    initialize = test_fleet.FleetTests.initialize
    operate = test_fleet.FleetTests.operate
    window = test_fleet.FleetTests.window
    close = test_fleet.FleetTests.close
    queue = test_fleet.FleetTests.queue
    acknowledge = test_fleet.FleetTests.acknowledge
    acquire = test_fleet.FleetTests.acquire
    independent = test_fleet.FleetTests.independent

    def setUp(self):
        super().setUp()
        self.owner, self.other = self.initialize(2)
        self.epoch = str(uuid4())
        self.unit = str(uuid4())
        self.stock_group = str(uuid4())
        self.child = str(uuid4())
        self.stock_id = str(uuid4())
        self.headers = {}

    def open_request(self, *, actual=False):
        window = self.window(self.owner)
        lease = self.acquire(self.owner, window)
        admitted = self.begin(self.owner, window, lease, actual=actual)
        self.assertEqual(admitted.status_code, 200, admitted.data)
        self.headers = {"device": self.owner, "window": window, "lease": lease}
        response = self.send("/api/tally/sync/master-checkpoints/", {
            "sync_request_id": lease["id"],
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.master_checkpoint_response_bytes = len(response.content)
        return response.data

    def begin(self, owner, window, lease, *, actual=False):
        profile = "actual_master" if actual else "synthetic_master"
        return self.post(self.fleet_url, {"action": "start_master", "request": lease["id"], profile: True},
                         owner, window=window, lease=lease)

    def send(self, url, data=None):
        return self.post(url, data or {}, **self.headers)

    @staticmethod
    def upsert(identity, name, *, marker=0, **fields):
        return {"identity": identity, "marker": marker, "operation": "UPSERT",
                "data": {"external_id": identity, "name": name, **fields}}

    def baseline(self):
        return {
            "ledger_groups": [
                self.upsert(self.group_id, "Sundry Debtors"),
                self.upsert(self.child, "Buyers", parent_external_id=self.group_id),
            ],
            "ledgers": [self.upsert(self.ledger_id, "A Buyer", group_external_id=self.child)],
            "stock_masters": [self.upsert(self.stock_id, "Stock", guid=self.stock_id, unit="pcs",
                                          parent_group=self.stock_group, hsn="1234")],
            "stock_groups": [self.upsert(self.stock_group, "Stock group", guid=self.stock_group)],
            "units": [self.upsert(self.unit, "pcs", guid=self.unit)],
            "voucher_types": [self.upsert(self.unit, "Sales", guid=self.unit)],
            "gst_registrations": [self.upsert(self.unit, "Registration", gstin="27ABCDE1234F1Z5")],
        }

    def envelope(self, previous, rows, strategy, upper, *, page_size=500, epoch=None, coverage=None):
        window = str(uuid4())
        pages = []
        components = {}
        for component in COMPONENTS:
            if component not in rows:
                continue
            prior = previous.get(component, {})
            lower = prior["cursor"] if strategy != "FULL" else 0
            entries = sorted(rows[component], key=lambda row: (row["marker"], row["identity"]))
            batches = [entries[i:i + page_size] for i in range(0, len(entries), page_size)] or [[]]
            packets = [{"window": window, "component": component, "page": i, "lower": lower, "upper": upper,
                        "terminal": i == len(batches) - 1, "records": batch} for i, batch in enumerate(batches)]
            pages.extend(packets)
            components[component] = {
                "strategy": strategy, "previous": prior.get("publication"), "lower": lower, "upper": upper,
                "pages": len(packets), "records": len(entries), "digest": canonical_hash(packets),
            }
            if strategy == "FINGERPRINT":
                fingerprints = coverage[component]
                components[component].update(coverage_count=len(fingerprints), coverage_digest=canonical_hash(fingerprints))
        body = {"tally_company_identifier": self.first.external_id, "sync_id": str(uuid4()),
                "sync_request_id": self.headers["lease"]["id"], "source_snapshot_at": timezone.now().isoformat(),
                "expected_batches": len(pages), "total_ledger_count": 0, "master_capture": {
                    "profile": "1", "epoch": epoch or self.epoch, "company_guid": self.first.external_id,
                    "window": window, "components": components,
                }}
        return body, f"/api/tally/sync/{body['sync_id']}", pages

    def publish(self, body, url, pages, *, check_replay=False):
        response = self.send("/api/tally/sync/start/", body)
        self.assertEqual(response.status_code, 201, response.data)
        for page in pages:
            response = self.send(url + "/master-pages/", page)
            self.assertEqual(response.status_code, 200, response.data)
        if check_replay:
            replay = self.send(url + "/master-pages/", pages[0])
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertTrue(replay.data["duplicate"])
            modified = deepcopy(pages[0])
            modified["records"][0]["data"]["name"] = "Conflicting replay"
            self.assertEqual(self.send(url + "/master-pages/", modified).status_code, 409)
        response = self.send(url + "/finalize/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "COMPLETED")
        closed = self.close(self.owner, self.headers["window"])
        self.assertEqual(closed.status_code, 200, closed.data)

    def committed(self):
        return {row.component: (row.publication_id, row.cursor, row.digest)
                for row in TallyMasterCheckpoint.objects.filter(connection=self.first)}

    def verified(self, master):
        return seen_in_master_run(master, current_master_run(self.first, operating_context(self.brand.pk)))


class MasterSyncTests(MasterSyncFixture):
    def test_independently_signed_native_census_holds_omitted_changes(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from django.core import signing
        from .company_observations import credential_fingerprint
        from .master_sync import PROFILE, SYNTHETIC_REFERENCE

        baseline = self.baseline()
        self.publish(*self.envelope(self.open_request(), baseline, "FULL", 6))
        old = baseline["ledgers"][0]
        replacement = self.upsert(old["identity"], "Renamed buyer", marker=7, group_external_id=self.group_id,
                                  email="buyer@example.invalid", gstin="27ABCDE1234F1Z5")
        with TemporaryDirectory() as folder:
            secret = "trusted-synthetic-master-reference-fixture"

            def sign(body, expected):
                raw = body["master_capture"]
                manifest = {"window": raw["window"], "source": {**PROFILE, "company_guid": self.first.external_id,
                             "epoch": self.epoch}, "components": raw["components"]}
                reference = {"scope": {"brand": self.brand.pk, "dataset": self.a.pk, "connection": self.first.pk,
                             "revision": operating_context(self.brand.pk).provenance,
                             "credential": credential_fingerprint(self.first.agent), "manifest": canonical_hash(manifest)},
                             "census": {"ledgers": {"count": 1, "digest": canonical_hash({
                                 old["identity"]: canonical_hash(expected["data"]),
                             })}}}
                Path(folder, f"{raw['window']}.signed").write_text(
                    signing.dumps(reference, key=secret, salt=SYNTHETIC_REFERENCE), encoding="ascii")

            with self.settings(TALLY_SYNTHETIC_MASTER_REFERENCE={"reference_directory": folder, "reference_key": secret}):
                capture = self.envelope(self.open_request(), {"ledgers": [replacement]}, "NATIVE", 7)
                self.assertEqual(self.send("/api/tally/sync/start/", capture[0]).status_code, 403)
                sign(capture[0], replacement)
                self.publish(*capture, check_replay=True)
                self.ledger.refresh_from_db()
                self.assertEqual((self.ledger.name, self.ledger.parent_group_id, self.ledger.email),
                                 ("Renamed buyer", self.group.pk, "buyer@example.invalid"))
                committed = self.committed()
                body, url, pages = self.envelope(self.open_request(), {"ledgers": []}, "NATIVE", 8)
                next_change = self.upsert(old["identity"], "Another rename", marker=8, group_external_id=self.group_id)
                sign(body, next_change)
                opened = self.send("/api/tally/sync/start/", body)
                self.assertEqual(opened.status_code, 201, opened.data)
                self.assertEqual(self.send(url + "/master-pages/", pages[0]).status_code, 200)
                self.assertEqual(self.send(url + "/finalize/").status_code, 400)
                self.assertEqual(self.committed(), committed)
    @override_settings(TALLY_SYNTHETIC_MASTER_ENABLED=False, TALLY_OUTBOUND_WRITES_ENABLED=False,
                       TALLY_INVOICE_WRITES_ENABLED=False, TALLY_LEDGER_WRITES_ENABLED=False,
                       TALLY_TEST_IMPORT_ENABLED=False, TALLY_OPTIONAL_VOUCHER_ENABLED=False)
    def test_actual_profile_replays_full_baseline_and_holds_unapproved_evidence(self):
        self.check_actual_full(compound=False)

    @override_settings(TALLY_SYNTHETIC_MASTER_ENABLED=False, TALLY_OUTBOUND_WRITES_ENABLED=False,
                       TALLY_INVOICE_WRITES_ENABLED=False, TALLY_LEDGER_WRITES_ENABLED=False,
                       TALLY_TEST_IMPORT_ENABLED=False, TALLY_OPTIONAL_VOUCHER_ENABLED=False)
    def test_actual_compound_masters_preserve_native_identity_and_customer_links(self):
        self.check_actual_full(compound=True)

    def check_actual_full(self, *, compound):
        self.first.refresh_from_db()
        root = None
        if compound:
            prefix = str(self.first.dataset_observed_guid)
            self.group_id, self.child, self.ledger_id, self.stock_id, self.stock_group, self.unit, root = (
                f"{prefix}-{i:08x}" for i in range(10, 17))
            self.group.external_id = self.group_id.upper()
            self.group.save(update_fields=["external_id"])
            self.ledger.external_id = self.ledger_id.upper()
            self.ledger.save(update_fields=["external_id"])
        rows = self.baseline()
        if root:
            new_buyer = f"{prefix}-00000011"
            rows["ledgers"].append(self.upsert(root, "Profit & Loss A/c", group_external_id=""))
            rows["ledgers"].append(self.upsert(new_buyer, "New buyer", group_external_id=self.child))
            existing_stock = TallyStockMaster.objects.create(company=self.brand, connection=self.first,
                external_id=self.stock_id.upper(), guid=self.stock_id.upper(), name="Existing stock")
            mapping = TallyStockMasterConfiguration.objects.create(company=self.brand, connection=self.first,
                category="Stock mapping", hsn="1234", unit="pcs", verified_stock_master=existing_stock,
                verified_tally_identity=existing_stock.external_id, mapping_status="VERIFIED")
        scope = {
            "database": connection.settings_dict["NAME"], "connection": self.first.pk, "dataset": self.first.dataset_id,
            "agent": self.first.agent.pk, "company_guid": str(self.first.dataset_observed_guid),
            "workspace_revision": operating_context(self.brand.pk).provenance, "company": "Isolated test company",
            "endpoint": "http://127.0.0.1:9099", "epoch": self.epoch, "components": {
                key: {"count": len(records), "digest": canonical_hash(sorted(records, key=lambda row: row["identity"]))}
                for key, records in rows.items()
            },
        }
        workspace = "/api/tally/connector/workspace/"
        self.assertNotIn("approved_xml_master", self.get(workspace, self.owner).data)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.assertTrue(self.get(workspace, self.owner).data["approved_xml_master"])
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE={**scope, "agent": -1}):
                self.assertNotIn("approved_xml_master", self.get(workspace, self.owner).data)
            association = None
            for _ in range(2):
                body, path, pages = self.envelope(self.open_request(actual=True), rows, "FULL", 0, page_size=1)
                body["master_capture"]["profile"] = ACTUAL
                self.publish(body, path, pages, check_replay=compound)
                buyer = Customer.objects.get(company=self.brand, tally_ledger__external_id__iexact=self.ledger_id)
                ledger = buyer.tally_ledger
                self.assertEqual(buyer.dataset_id, self.first.dataset_id)
                self.assertEqual(buyer.pk, self.customer.pk)
                self.assertEqual(buyer.agent_id, self.agent.pk)
                self.assertEqual(ledger.pk, self.ledger.pk)
                self.assertEqual(ledger.customer_id, buyer.pk)
                self.assertEqual(ledger.parent_group.external_id, self.child)
                self.assertEqual(ledger.parent_group.parent.external_id.lower(), self.group_id)
                self.assertEqual(buyer.tally_ancestry, [ledger.parent_group_id, ledger.parent_group.parent_id])
                if association is not None:
                    self.assertEqual(association, (buyer.pk, ledger.pk))
                association = (buyer.pk, ledger.pk)
            self.assertEqual(TallyLedger.objects.filter(connection=self.first, external_id__iexact=self.ledger_id).count(), 1)
            stock = TallyStockMaster.objects.get(connection=self.first)
            if root:
                self.assertEqual(stock.pk, existing_stock.pk)
                self.assertEqual(stock.external_id, self.stock_id.upper())
                self.assertEqual(stock.guid, self.stock_id)
                mapping.refresh_from_db()
                self.assertEqual(mapping.verified_stock_master_id, stock.pk)
                self.assertIsNone(explicit_mapping_issue(self.first, mapping, stock))
                reserved = TallyLedger.objects.get(connection=self.first, external_id=root)
                self.assertIsNone(reserved.parent_group_id)
                self.assertIsNone(reserved.customer_id)
                self.assertEqual(reserved.party_type, "OTHER")
                self.assertTrue(self.verified(reserved))
                imported = Customer.objects.get(company=self.brand, tally_ledger__external_id=new_buyer)
                self.assertEqual(imported.agent_id, self.agent.pk)
                self.assertEqual(imported.tally_ledger.customer_id, imported.pk)
                self.assertEqual(Customer.objects.filter(company=self.brand).count(), 2)
            self.assertTrue(self.verified(stock))
            self.assertEqual(TallyMasterCheckpoint.objects.filter(connection=self.first,
                             source__verification="INDEPENDENT_REFERENCE", cursor=0).count(), len(COMPONENTS))
            approved = self.committed()
            before = self.open_request(actual=True)
            changed = deepcopy(rows)
            changed["ledgers"][0]["data"]["name"] = "Unapproved replacement"
            body, path, pages = self.envelope(before, changed, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL
            self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
            for page in pages:
                self.assertEqual(self.send(path + "/master-pages/", page).status_code, 200)
            denied = self.send(path + "/finalize/")
            self.assertEqual(denied.status_code, 400, denied.data)
            self.assertEqual(self.committed(), approved)
            self.assertEqual(TallyLedger.objects.get(connection=self.first, external_id__iexact=self.ledger_id).name, "A Buyer")
            recovered = self.send(self.fleet_url, {"action": "recover_actual_master", "completion": self.clear})
            self.assertEqual(recovered.status_code, 200, recovered.data)
            self.assertFalse(recovered.data["published"])

    def test_legacy_refresh_invalidates_checkpoint_and_cannot_modify_after_failure(self):
        from types import SimpleNamespace

        from .master_sync import capture_contract, validate_start
        from .serializers import SyncStartSerializer
        from .services import SyncConflict

        self.publish(*self.envelope(self.open_request(), self.baseline(), "FULL", 7))
        stock = TallyStockMaster.objects.get(connection=self.first, external_id=self.stock_id)
        self.assertTrue(self.verified(stock))
        previous = {row.component: {"publication": str(row.publication.sync_id), "cursor": row.cursor}
                    for row in TallyMasterCheckpoint.objects.filter(connection=self.first).select_related("publication")}
        window = self.window(self.owner)
        lease = self.acquire(self.owner, window)
        self.assertEqual(test_fleet.FleetTests.begin(self, self.owner, window, lease).status_code, 200)
        self.headers = {"device": self.owner, "window": window, "lease": lease}
        body, path, _ = self.envelope(previous, self.baseline(), "FULL", 8)
        legacy = {key: value for key, value in body.items() if key != "master_capture"}
        with self.settings(TALLY_SYNTHETIC_MASTER_ENABLED=False):
            self.assertEqual(self.send("/api/tally/sync/start/", legacy).status_code, 201)
        self.assertEqual(set(TallyMasterCheckpoint.objects.filter(connection=self.first)
                             .values_list("recovery_reason", flat=True)), {"legacy_refresh"})
        self.assertFalse(self.verified(stock))
        self.first.refresh_from_db()
        self.first.agent.refresh_from_db()
        prospective = SimpleNamespace(pk=None, connection_id=self.first.pk, workspace_revision=1)
        serializer = SyncStartSerializer(data=body)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        contract = capture_contract(self.first, self.first.agent, serializer.validated_data)
        with self.assertRaisesMessage(SyncConflict, "Finish the original legacy master refresh"):
            validate_start(prospective, contract)
        self.assertEqual(self.send(path + "/fail/").status_code, 200)
        packet = {"stock_masters": [{"external_id": self.stock_id, "guid": self.stock_id, "name": "Late update"}]}
        self.assertEqual(self.send(path + "/stock-masters/", packet).status_code, 409)
        self.assertEqual(self.send(path + "/master-extraction/", {}).status_code, 409)
        stock.refresh_from_db()
        self.assertEqual(stock.name, "Stock")
        self.assertEqual(self.close(self.owner, window).status_code, 200)
        self.publish(*self.envelope(self.open_request(), self.baseline(), "FULL", 8))
        stock.refresh_from_db()
        self.assertTrue(self.verified(stock))

    def test_complete_native_fingerprint_and_exact_recovery(self):
        initial_inventory = (self.stock.stock, self.variant.item.price, self.permanent.pk)
        original_approval = self.invoice.approved_tally_snapshot
        first = self.open_request()
        self.assertEqual(first, {})
        body, url, pages = self.envelope(first, self.baseline(), "FULL", 7, page_size=1)
        legacy = {key: value for key, value in body.items() if key != "master_capture"}
        self.assertEqual(self.send("/api/tally/sync/start/", legacy).status_code, 409)
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 200)
        self.assertEqual(self.send(url + "/master-pages/", pages[1]).status_code, 409)
        self.assertEqual(self.send(url + "/master-pages/", pages[0]).status_code, 200)
        self.assertTrue(self.send(url + "/master-pages/", pages[0]).data["duplicate"])
        conflicting = deepcopy(pages[0])
        conflicting["records"][0]["data"]["name"] = "Conflicting same page"
        self.assertEqual(self.send(url + "/master-pages/", conflicting).status_code, 409)
        incomplete = self.send(url + "/finalize/")
        self.assertEqual(incomplete.status_code, 400, incomplete.data)
        self.assertEqual(self.committed(), {})
        self.assertFalse(TallyStockMaster.objects.filter(connection=self.first).exists())
        for page in pages[1:]:
            self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
        self.assertEqual(self.send(url + "/ledgers/", {"batch_index": 0, "ledgers": []}).status_code, 403)
        self.assertEqual(self.send(url + "/finalize/").data["status"], "COMPLETED")
        initial = self.committed()
        self.assertEqual(len(initial), len(COMPONENTS))
        self.assertEqual(self.send(url + "/finalize/").data["status"], "COMPLETED")
        self.assertEqual(self.committed(), initial)
        self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)

        checkpoint = self.open_request()
        new_ledger, stock_added = str(uuid4()), str(uuid4())
        stock = TallyStockMaster.objects.get(connection=self.first, external_id=self.stock_id)
        delta = {
            "ledgers": [self.upsert(self.ledger_id, "Renamed Buyer", group_external_id=self.child, marker=8),
                        self.upsert(new_ledger, "Renamed Buyer", group_external_id=self.child, marker=8)],
            "stock_masters": [self.upsert(self.stock_id, "Renamed stock", guid=self.stock_id, unit="pcs",
                                          parent_group=self.stock_group, hsn="876543", marker=10),
                              self.upsert(stock_added, "Additional stock", guid=stock_added, unit="pcs", marker=10)],
        }
        body, url, pages = self.envelope(checkpoint, delta, "NATIVE", 10, page_size=1)
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
        for page in pages:
            self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
        with mock.patch("apps.tally.incidents.enqueue_work", side_effect=RuntimeError("rollback")):
            self.assertEqual(self.send(url + "/finalize/").status_code, 500)
        self.assertEqual(self.committed(), initial)
        self.ledger.refresh_from_db()
        self.assertEqual(self.ledger.name, "A Buyer")
        self.assertEqual(self.send(url + "/finalize/").data["status"], "COMPLETED")
        self.assertEqual(self.send(url + "/finalize/").data["status"], "COMPLETED")
        request = TallySyncRequest.objects.select_related("sync_run__snapshot").get(pk=self.headers["lease"]["id"])
        from .serializers import TallySyncRequestSerializer

        progress = TallySyncRequestSerializer(request).data["progress"]
        self.assertEqual((progress["records_added"], progress["records_updated"]), (2, 2))
        self.assertTrue(self.send(url + "/master-pages/", pages[-1]).data["duplicate"])
        self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
        stock.refresh_from_db()
        self.assertEqual((stock.name, stock.hsn), ("Renamed stock", "876543"))
        self.ledger.refresh_from_db()
        self.assertEqual(self.ledger.name, "Renamed Buyer")
        self.assertEqual(self.ledger.customer_id, self.customer.pk)
        self.assertEqual(self.committed()["units"], initial["units"])
        self.assertTrue(self.verified(stock))
        self.assertTrue(self.verified(self.ledger))

        checkpoint = self.open_request()
        tombstone = {"identity": new_ledger, "marker": 0, "operation": "DELETE"}
        before = self.committed()
        body, url, pages = self.envelope(checkpoint, {"ledgers": [tombstone]}, "FINGERPRINT", 11,
                                        coverage={"ledgers": {}})
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
        self.assertEqual(self.send(url + "/master-pages/", pages[0]).status_code, 200)
        rejected = self.send(url + "/finalize/")
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(self.committed(), before)
        self.assertEqual(self.send(url + "/fail/").status_code, 200)
        self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)

        checkpoint = self.open_request()
        pin = {key: checkpoint["ledgers"][key] for key in ("baseline", "publication", "digest")}
        lookup = {"sync_request_id": self.headers["lease"]["id"], "component": "ledgers", **pin}
        page = self.send("/api/tally/sync/master-checkpoints/", lookup)
        self.assertEqual(page.status_code, 200, page.data)
        self.assertIsNone(page.data["next"])
        stale = self.send("/api/tally/sync/master-checkpoints/", {**lookup, "publication": str(uuid4())})
        self.assertEqual(stale.status_code, 409)
        coverage = {"ledgers": {self.ledger_id: page.data["fingerprints"][self.ledger_id]}}
        before_seen = self.ledger.last_seen_at
        body, url, pages = self.envelope(checkpoint, {"ledgers": [tombstone]}, "FINGERPRINT", 11, coverage=coverage)
        self.publish(body, url, pages)
        self.ledger.refresh_from_db()
        self.assertEqual(self.ledger.last_seen_at, before_seen)
        self.assertTrue(self.verified(self.ledger))
        deleted = TallyLedger.objects.get(connection=self.first, external_id=new_ledger)
        self.assertFalse(self.verified(deleted))
        self.assertEqual(Customer.objects.get(pk=deleted.customer_id).import_status, "MISSING")
        checkpoint = self.open_request()
        reset = str(uuid4())
        body, _, _ = self.envelope(checkpoint, {"ledgers": []}, "NATIVE", 11, epoch=reset)
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 409)
        reference = self.baseline()
        reference["ledgers"] = [self.upsert(self.ledger_id, "Renamed Buyer", group_external_id=self.child)]
        reference["stock_masters"] = [
            self.upsert(self.stock_id, "Renamed stock", guid=self.stock_id, unit="pcs",
                        parent_group=self.stock_group, hsn="876543"),
            self.upsert(stock_added, "Additional stock", guid=stock_added, unit="pcs"),
        ]
        projection = list(TallyStockMaster.objects.filter(connection=self.first).order_by("external_id").values_list(
            "pk", "external_id", "name", "hsn", "unit"))
        body, url, pages = self.envelope(checkpoint, reference, "FULL", 1, epoch=reset)
        self.publish(body, url, pages)
        self.assertEqual(list(TallyStockMaster.objects.filter(connection=self.first).order_by("external_id").values_list(
            "pk", "external_id", "name", "hsn", "unit")), projection)
        self.assertEqual(TallyLedger.objects.get(pk=self.ledger.pk).name, "Renamed Buyer")
        self.assertFalse(self.verified(deleted))
        self.assertEqual({cursor for _, cursor, _ in self.committed().values()}, {1})
        self.stock.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual((self.stock.stock, self.variant.item.price, self.permanent.pk), initial_inventory)
        self.assertEqual(self.invoice.approved_tally_snapshot, original_approval)
        other_brand = Brand.objects.create(name="Separate synthetic tenant")
        _, other_conn, _ = accounting_fixture(other_brand)
        self.assertFalse(TallyMasterCheckpoint.objects.filter(connection=other_conn).exists())
        print("PHASE12D1_SCENARIOS " + json.dumps({
            "complete_components": sorted(initial), "baseline_cursor": 7, "recovered_epoch_cursor": 1,
            "two_same_marker_pages": True, "same_name_distinct_guid": True, "publication_replay": True,
            "ambiguous_omission_rejected": True, "explicit_retirement_retained": True,
            "unchanged_detail_not_uploaded": True, "rollback": True, "missing_conflicting_reordered_pages": True,
            "inventory_hash": canonical_hash(initial_inventory), "approval_hash": canonical_hash(original_approval),
            "reference_projection_matched": True, "second_tenant_isolated": True,
        }), flush=True)

    def test_fingerprint_pages_pin_authority_and_publication(self):
        data = self.baseline()
        data["ledgers"].append(self.upsert(str(uuid4()), "Other buyer", group_external_id=self.child))
        self.publish(*self.envelope(self.open_request(), data, "FULL", 7))
        checkpoint = self.open_request()
        url = "/api/tally/sync/master-checkpoints/"
        pin = {k: checkpoint["ledgers"][k] for k in ("publication", "baseline", "digest")}
        lookup = {"component": "ledgers", "sync_request_id": self.headers["lease"]["id"], **pin}
        self.assertNotIn("fingerprints", checkpoint["ledgers"])
        self.assertEqual(self.send(url, {**lookup, "after": str(uuid4())}).status_code, 409)
        self.assertEqual(self.send(url, {k: v for k, v in lookup.items() if k != "component"}).status_code, 400)
        with mock.patch("apps.tally.master_sync.MAX_ROWS", 1):
            first = self.send(url, lookup)
            self.assertEqual(first.status_code, 200, first.data)
            self.assertEqual(first.data["count"], 2)
            self.assertEqual(first.data, self.send(url, lookup).data)
            next_page = {**lookup, "after": first.data["next"]}
            second = self.send(url, next_page)
            self.assertEqual(second.status_code, 200, second.data)
            self.assertIsNone(second.data["next"])
            self.assertEqual(len(first.data["fingerprints"].keys() | second.data["fingerprints"].keys()), 2)
        self.publish(*self.envelope(checkpoint, {"ledgers": []}, "NATIVE", 8))
        self.open_request()
        next_page["sync_request_id"] = self.headers["lease"]["id"]
        self.assertEqual(self.send(url, next_page).status_code, 409)
        self.assertEqual(self.post(url, next_page, **self.headers, scope={
            "HTTP_X_STOCKFLOW_WORKSPACE": "999:dataset:999@1"}).status_code, 409)
        credential = self.first.agent
        credential.revoke()
        credential.save(update_fields=["is_active", "revoked_at"])
        self.assertEqual(self.send(url, next_page).status_code, 401)

    def test_admitted_window_pause_and_exact_concurrent_finalize(self):
        prior = self.open_request()
        body, url, pages = self.envelope(prior, self.baseline(), "FULL", 5)
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
        paused = self.admin_fleet("pause", purpose="RETIREMENT")
        self.assertEqual(paused.status_code, 200, paused.data)
        self.assertEqual(self.operate(self.other, "open").status_code, 409)
        self.assertEqual(self.post(url + "/master-pages/", pages[0], self.other,
                                   window=self.headers["window"], lease=self.headers["lease"]).status_code, 403)
        for page in pages:
            self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
        responses = self.independent(lambda: self.send(url + "/finalize/"), lambda: self.send(url + "/finalize/"))
        self.assertEqual([response.status_code for response in responses], [200, 200])
        self.assertEqual(TallySyncRun.objects.filter(sync_id=UUID(body["sync_id"]), status="COMPLETED").count(), 1)
        self.assertEqual(len(self.committed()), len(COMPONENTS))
        recovered = self.operate(self.owner, "recover_published", pause=paused.data["pause"], completion=self.clear)
        self.assertEqual(recovered.status_code, 200, recovered.data)

    def test_wrong_complete_metadata_and_cursor_bounds_preserve_baseline(self):
        self.publish(*self.envelope(self.open_request(), self.baseline(), "FULL", 6))
        checkpoint = self.open_request()
        body, url, pages = self.envelope(checkpoint, {"ledgers": [
            self.upsert(self.ledger_id, "Outside", marker=6, group_external_id=self.group_id),
        ]}, "NATIVE", 7)
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
        self.assertEqual(self.send(url + "/master-pages/", {**pages[0], "upper": 8}).status_code, 400)
        self.assertEqual(self.send(url + "/master-pages/", pages[0]).status_code, 200)
        self.assertEqual(self.send(url + "/finalize/").status_code, 400)
        self.assertEqual(self.committed()["ledgers"][1], 6)
        self.assertEqual(self.send(url + "/fail/").status_code, 200)
        self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)

    def test_restart_recovers_interrupted_work_from_committed_cursor(self):
        from .models import TallySyncRequest

        self.publish(*self.envelope(self.open_request(), self.baseline(), "FULL", 7))
        before = self.committed()
        checkpoint = self.open_request()
        body, url, pages = self.envelope(checkpoint, {"ledgers": [
            self.upsert(self.ledger_id, "A Buyer", group_external_id=self.child, bill_credit_period="30 Days", marker=8),
        ]}, "NATIVE", 8)
        request_id = self.headers["lease"]["id"]
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
        self.assertEqual(self.send(url + "/master-pages/", pages[0]).status_code, 200)
        refused = self.operate(self.owner, "recover_master_capture", completion={**self.clear, "invoice": "REPORT_PENDING"})
        self.assertEqual(refused.status_code, 409)
        self.assertFalse(self.operate(self.other, "recover_master_capture", completion=self.clear).data["recovered"])
        started = perf_counter()
        recovered = self.operate(self.owner, "recover_master_capture", completion=self.clear)
        recovery_ms = round((perf_counter() - started) * 1000, 3)
        self.assertEqual((recovered.status_code, recovered.data), (200, {"recovered": True, "published": False}))
        self.assertEqual(TallySyncRequest.objects.get(pk=request_id).status, "FAILED")
        self.assertEqual(self.send(url + "/finalize/").status_code, 409)
        self.assertEqual(self.committed(), before)
        current = self.open_request()
        self.assertEqual(current["ledgers"]["cursor"], 7)
        started = perf_counter()
        self.publish(*self.envelope(current, {"ledgers": pages[0]["records"]}, "NATIVE", 8))
        self.assertEqual(self.committed()["ledgers"][1], 8)
        print("PHASE12D1_RESTART " + json.dumps({"interrupted_window_recovered": True, "protected_journal_rejected": True,
            "other_installation_cannot_recover": True, "old_finalize_rejected": True, "committed_before": 7,
            "committed_after_retry": 8, "interruption_recovery_ms": recovery_ms,
            "retry_publication_and_close_ms": round((perf_counter() - started) * 1000, 3)}), flush=True)

    def test_dependencies_hold_without_advancing_unrelated_coverage(self):
        from .stock_mapping import master_observed_at

        initial = self.baseline()
        initial["stock_groups"][0]["data"]["hsn"] = "1234"
        initial["stock_masters"][0]["data"]["hsn_source"] = "STOCK_GROUP"
        self.publish(*self.envelope(self.open_request(), initial, "FULL", 7))
        stock = TallyStockMaster.objects.get(connection=self.first, external_id=self.stock_id)
        self.ledger.refresh_from_db()
        opening = self.committed()
        observed = master_observed_at(self.ledger, current_master_run(self.first, operating_context(self.brand.pk)))
        self.assertTrue(self.verified(stock))
        self.publish(*self.envelope(self.open_request(), {"stock_groups": [
            self.upsert(self.stock_group, "Stock group", guid=self.stock_group, hsn="9999", marker=8),
        ]}, "NATIVE", 8))
        self.assertFalse(self.verified(stock))
        self.assertTrue(self.verified(self.ledger))
        self.assertEqual(master_observed_at(self.ledger, current_master_run(self.first, operating_context(self.brand.pk))), observed)
        self.assertEqual(self.committed()["ledgers"], opening["ledgers"])
        self.assertEqual(self.committed()["stock_masters"][:2], opening["stock_masters"][:2])
        self.publish(*self.envelope(self.open_request(), {"ledger_groups": [
            self.upsert(self.group_id, "Moved group", parent_external_id=self.child, marker=8),
        ]}, "NATIVE", 8))
        self.assertFalse(self.verified(self.ledger))
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.import_status, "MISSING")
        self.assertEqual(self.customer.tally_ledger_id, self.ledger.pk)

    def test_populated_schema_and_evidence_retaining_downgrade(self):
        from django.db import connection
        from django.db.migrations.exceptions import IrreversibleError
        from django.db.migrations.executor import MigrationExecutor

        previous = [("tally", "0051_diagnostic_acknowledgments_and_notices")]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        executor.migrate(previous)
        try:
            self.assertTrue(TallyLedger.objects.filter(pk=self.ledger.pk).exists())
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertFalse(TallyMasterCheckpoint.objects.exists())
        self.publish(*self.envelope(self.open_request(), self.baseline(), "FULL", 7))
        try:
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate(previous)
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertEqual(len(self.committed()), len(COMPONENTS))

    @skipUnless(os.environ.get("STOCKFLOW_PHASE13A_WINDOWS_ROUNDTRIP"), "opt-in Windows master loopback")
    def test_actual_windows_master_loopback(self):
        from pathlib import Path
        from subprocess import run
        from tempfile import TemporaryDirectory
        from django.test.testcases import LiveServerThread, _StaticFilesHandler

        def listener():
            server = LiveServerThread("127.0.0.1", _StaticFilesHandler)
            server.daemon = True
            server.start()
            self.assertTrue(server.is_ready.wait(10))
            if server.error:
                raise server.error
            return server

        def protected():
            for obj in (self.invoice, self.job, self.stock, self.order):
                obj.refresh_from_db()
            return canonical_hash([self.invoice.approved_tally_snapshot, self.job.invoice_snapshot,
                self.job.reconciliation_details, self.stock.stock, self.order.customer_id, self.order.dataset_id])

        original = protected()
        full = self.baseline()
        for i in range(501):
            full["ledgers"].append(self.upsert(str(uuid4()), f"Windows buyer {i}", group_external_id=self.child))
        changed = {**full["ledgers"][0], "data": {**full["ledgers"][0]["data"], "name": "Windows verified rename"}}
        project = Path(__file__).resolve().parents[3] / "tally-agent/tests/StockFlowTallyAgent.Tests/StockFlowTallyAgent.Tests.csproj"
        server = listener()
        metrics = []
        try:
            with TemporaryDirectory(prefix="stockflow-13a-master-") as directory:
                base = Path(directory)
                for cursor, (strategy, records) in enumerate((
                    ("FULL", full), ("NATIVE", {"ledgers": [{**changed, "marker": 2}]}),
                    ("FINGERPRINT", {"ledgers": [changed, *full["ledgers"][1:]]}),
                ), 1):
                    self.assertEqual(self.queue().status_code, 201)
                    path = base / "masters.json"
                    path.write_text(json.dumps({k: sorted(v, key=lambda r: (r["marker"], r["identity"]))
                                                for k, v in records.items()}), encoding="utf-8")
                    fixture = base / "fixture.json"
                    report = base / "report.json"
                    fixture.write_text(json.dumps({"Url": f"http://127.0.0.1:{server.port}",
                        "Company": self.first.external_id, "Epoch": self.epoch, "Token": self.token,
                        "Agent": str(self.first.agent.identifier), "Installation": self.owner["installation"],
                        "InstallationKey": self.owner["secret"], "Database": str(base / "master.sqlite3"),
                        "Xml": str(path), "Report": str(report), "Strategy": strategy, "Lower": cursor - 1,
                        "Upper": cursor, "CoverageCount": len(full["ledgers"]), "LoseFinalize": cursor == 1}), encoding="utf-8")
                    result = run(["dotnet", "test", str(project), "--no-build", "--filter",
                                  "FullyQualifiedName~ActualIncrementalMasterLoopback"], capture_output=True,
                                 text=True, timeout=140, env={**os.environ, "STOCKFLOW_PHASE13A_WINDOWS_FIXTURE": str(fixture)})
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    sample = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual(sample["previous_cursor"], cursor - 1 or None)
                    self.assertEqual(self.committed()["ledgers"][1], cursor)
                    requests = [row for row in sample["traffic"] if row["Path"].endswith("/master-checkpoints/")]
                    self.assertEqual(len(requests), 3 if cursor == 3 else 1)
                    self.assertEqual(TallyLedger.objects.filter(connection=self.first).count(), 502)
                    self.assertEqual(protected(), original)
                    metrics.append(sample)
                    if cursor == 1:
                        self.assertEqual(sample["completed_acknowledgments_dropped"], 3)
                        server.terminate()
                        server.join(15)
                        self.assertFalse(server.is_alive())
                        server = listener()
            self.ledger.refresh_from_db()
            self.assertEqual((self.ledger.name, self.ledger.customer_id), ("Windows verified rename", self.customer.pk))
            pause = self.admin_fleet("pause", purpose="MAINTENANCE").data["pause"]
            self.assertNotEqual(self.acknowledge(self.owner, pause).data["state"], "DRAINED")
            self.assertEqual(self.acknowledge(self.other, pause).data["state"], "DRAINED")
            self.assertNotEqual(self.operate(self.owner, "open").status_code, 200)
            print("PHASE13A_MASTER_WINDOWS " + json.dumps({"waves": metrics, "protected_sha256": original,
                  "positive_drain": True, "ledger_count": 502}), flush=True)
        finally:
            server.terminate()
            server.join(15)

    def test_commercial_writers_during_native_publication(self):
        from apps.business.test_phase_one_cutover import headers
        from apps.orders.models import Order, OrderItem
        from .test_scheduler_performance import measure_overlap, profile

        self.publish(*self.envelope(self.open_request(), self.baseline(), "FULL", 7))
        order = Order.objects.create(customer=self.customer, agent=self.agent, dataset=self.a, status="PENDING")
        line = OrderItem.objects.create(order=order, item=self.variant.item, variant=self.variant, item_name="Synthetic",
            item_price="25.00", size_group="M,L,XL", item_type="gents", quantity=1, packed_quantity=0, stock_reserved=True)

        def order_post():
            return self.admin_api().post("/api/orders/", {"customer": self.customer.pk, "agent": self.agent.pk},
                                         format="json", **headers(self.brand))

        def pack():
            return self.admin_api().patch(f"/api/orders/order-items/{line.pk}/", {"packed_quantity": 3},
                                          format="json", **headers(self.brand))

        measurements = {}
        strategy = "FULL" if os.environ.get("STOCKFLOW_PHASE13A_FULL_WRITER_OVERLAP") else "NATIVE"
        for cursor, key, action, status in ((8, "order", order_post, 201), (9, "packing", pack, 200)):
            response, idle = profile(action)
            self.assertEqual(response.status_code, status, response.data)
            rows = self.baseline() if strategy == "FULL" else {"ledgers": []}
            rows["ledgers"] = [self.upsert(self.ledger_id, "A Buyer", group_external_id=self.child,
                                         bill_credit_period=f"{cursor} Days",
                                         marker=0 if strategy == "FULL" else cursor)]
            body, url, pages = self.envelope(self.open_request(), rows, strategy, cursor)
            self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
            for page in pages:
                self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
            measured = measure_overlap(self.brand.pk, lambda: self.send(url + "/finalize/"), action)
            self.assertEqual(measured["status"], status)
            measurements[key] = {"idle": idle, "during": measured}
            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
        line.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(line.packed_quantity, 3)
        self.assertEqual(self.stock.stock, 37)
        print("PHASE12D1_COMMERCIAL " + json.dumps({"strategy": strategy, **measurements}), flush=True)

    @skipUnless(connection.vendor == "postgresql", "requires independent PostgreSQL sessions")
    def test_unrelated_packing_commits_during_full_and_native_master_publication(self):
        from apps.business.test_phase_one_cutover import headers
        from apps.orders.models import Order, OrderItem
        from .contention_rehearsal import commit_while_held

        buyer = Customer.objects.create(company=self.brand, dataset=self.a, name="Independent packing buyer",
                                        agent=self.agent)
        for cursor, strategy, rollback in [(7, "FULL", False), (8, "NATIVE", True)]:
            with self.subTest(strategy=strategy, rollback=rollback):
                order = Order.objects.create(customer=buyer, agent=self.agent, dataset=self.a, status="PENDING")
                line = OrderItem.objects.create(order=order, item=self.variant.item, variant=self.variant,
                    item_name="Independent packing", item_price="25.00", size_group="M,L,XL", item_type="gents",
                    quantity=1, packed_quantity=0, stock_reserved=True)
                before = self.committed()
                rows = self.baseline() if strategy == "FULL" else {"ledgers": [
                    self.upsert(self.ledger_id, "A Buyer", group_external_id=self.child,
                                bill_credit_period="8 Days", marker=8),
                ]}
                body, url, pages = self.envelope(self.open_request(), rows, strategy, cursor)
                self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
                for page in pages:
                    self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)

                def pack():
                    return self.admin_api().patch(f"/api/orders/order-items/{line.pk}/", {"packed_quantity": 3},
                                                  format="json", **headers(self.brand))

                publication, packed = commit_while_held(f"{strategy} master publication and packing",
                    lambda: self.send(url + "/finalize/"), pack, rollback=rollback)
                self.assertEqual((publication.status_code, packed.status_code), (200, 200), (publication.data, packed.data))
                line.refresh_from_db()
                self.assertEqual(line.packed_quantity, 3)
                self.assertEqual(self.committed() == before, rollback)
                if rollback:
                    self.assertEqual(self.send(url + "/finalize/").status_code, 200)
                    self.assertNotEqual(self.committed(), before)
                self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE12D1_BENCHMARK"), "optional measured synthetic workload")
    def test_matched_master_workloads(self):
        from uuid import NAMESPACE_URL, uuid5
        from .test_scheduler_performance import profile

        size = int(os.environ["STOCKFLOW_PHASE12D1_BENCHMARK"])
        explicit_stock_size = os.environ.get("STOCKFLOW_PHASE12D3_STOCK_MASTERS")
        stock_size = int(explicit_stock_size or size)
        # Exercise the configured limiter across repeated full-census waves on one credential.
        from time import sleep
        original_post = self.post
        throttled = []
        def paced_post(*args, **kwargs):
            response = original_post(*args, **kwargs)
            if response.status_code == 429:
                delay = int(response["Retry-After"])
                self.assertIn(delay, range(1, 61))
                throttled.append({"path": args[0], "seconds": delay})
                sleep(delay)
                response = original_post(*args, **kwargs)
            return response
        self.post = paced_post
        full = self.baseline()
        for index in range(size - 1):
            ledger = str(uuid5(NAMESPACE_URL, f"synthetic-ledger-{index}"))
            full["ledgers"].append(self.upsert(ledger, f"Buyer {index}", group_external_id=self.child))
        for index in range(stock_size - 1):
            stock = str(uuid5(NAMESPACE_URL, f"synthetic-stock-{index}"))
            rates = {}
            if explicit_stock_size and index % 3 == 0:
                rates["gst_rates"] = [{"component": component, "rate": "2.50", "effective_from": "2026-04-01",
                                        "source": "STOCK_ITEM", "source_priority": 10}
                                       for component in ("CGST", "SGST")]
            full["stock_masters"].append(self.upsert(stock, f"Stock {index}", guid=stock, unit="pcs", hsn="1234",
                **rates))
        results = []

        def record(previous, rows, strategy, cursor, provider_rows=None, coverage=None):
            body, url, pages = self.envelope(previous, rows, strategy, cursor, coverage=coverage)
            provider_rows = provider_rows if provider_rows is not None else rows
            fingerprint_requests = fingerprint_bytes = 0
            traversal_start = perf_counter()
            if strategy == "FINGERPRINT":
                for component in rows:
                    pin = {k: previous[component][k] for k in ("publication", "baseline", "digest")}
                    after = None
                    changed = {row["identity"] for row in rows[component]}
                    known = {}
                    while True:
                        page = self.send("/api/tally/sync/master-checkpoints/", {
                            "sync_request_id": self.headers["lease"]["id"], "component": component, **pin, "after": after})
                        self.assertEqual(page.status_code, 200, page.data)
                        self.assertEqual(page.data["after"], after)
                        self.assertFalse(known.keys() & page.data["fingerprints"].keys())
                        known.update(page.data["fingerprints"])
                        fingerprint_requests += 1
                        fingerprint_bytes += len(page.content)
                        after = page.data["next"]
                        if after is None:
                            break
                    self.assertEqual(len(known), page.data["count"])
                    self.assertEqual({key for key, digest in coverage[component].items() if known.get(key) != digest}, changed)
            traversal_ms = round((perf_counter() - traversal_start) * 1000, 3)
            begin = perf_counter()
            def stage():
                response = self.send("/api/tally/sync/start/", body)
                self.assertEqual(response.status_code, 201, response.data)
                for page in pages:
                    response = self.send(url + "/master-pages/", page)
                    self.assertEqual(response.status_code, 200, response.data)
                return response

            _, staging = profile(stage)
            response, publication = profile(lambda: self.send(url + "/finalize/"))
            self.assertEqual(response.status_code, 200, response.data)
            ended = perf_counter()
            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
            results.append({
                "strategy": strategy, "size_each": size, "ledgers": size, "stock_masters": stock_size,
                "staging_ms": staging["ms"],
                "finalization_ms": publication["ms"], "total_ms": round((ended - begin) * 1000, 3),
                "staging_sql": staging["queries"], "publication_sql": publication["queries"],
                "publication_brand_acquire_ms": publication["brand_lock_acquire_ms"],
                "publication_brand_to_commit_ms": publication.get("lock_return_to_commit_ms"),
                "master_and_checkpoint_writes": {key: count for key, count in publication.get("sql_groups", {}).items()
                    if key.startswith(("INSERT ", "UPDATE ", "DELETE ")) and
                    key.split()[-1] in {"tally_tallyledger", "tally_tallystockmaster", "tally_tallymastercheckpoint"}},
                "pages_uploaded": len(pages), "dto_rows_uploaded": sum(
                    row["operation"] == "UPSERT" for page in pages for row in page["records"]),
                "upload_json_bytes": sum(len(json.dumps(value, separators=(",", ":")).encode())
                                         for value in [body, *pages]),
                "fixture_records_extracted": sum(map(len, provider_rows.values())),
                "fixture_response_json_bytes": len(json.dumps(provider_rows, separators=(",", ":")).encode()),
                "checkpoint_response_bytes": self.master_checkpoint_response_bytes,
                "fingerprint_requests": fingerprint_requests, "fingerprint_bytes": fingerprint_bytes,
                "fingerprint_traversal_ms": traversal_ms, "throttle_waits_to_date": list(throttled),
            })
            if explicit_stock_size:
                from django.db import connection

                with connection.cursor() as cursor_db:
                    cursor_db.execute("SELECT component, pg_column_size(evidence) FROM tally_tallymastercheckpoint "
                                      "WHERE connection_id = %s", [self.first.pk])
                    results[-1]["checkpoint_column_bytes"] = dict(cursor_db.fetchall())
                    cursor_db.execute("SELECT pg_database_size(current_database()), "
                                      "pg_indexes_size('tally_tallymastercheckpoint')")
                    results[-1]["database_bytes"], results[-1]["checkpoint_index_bytes"] = cursor_db.fetchone()
                print("PHASE12D3_SCALE_PROGRESS " + json.dumps(results[-1]), flush=True)

        record(self.open_request(), full, "FULL", 1)
        current = self.open_request()
        record(current, {"ledgers": [], "stock_masters": []}, "NATIVE", 2)
        for cursor, rate in enumerate((1, 5, 10), start=3):
            current = self.open_request()
            changed = {}
            for component in ("ledgers", "stock_masters"):
                selected = full[component][0:max(1, len(full[component]) * rate // 100)]
                for row in selected:
                    row["data"]["name"] += f" changed {rate}"
                changed[component] = [{**row, "marker": cursor} for row in selected]
            record(current, changed, "NATIVE", cursor)
        current = self.open_request()
        scoped = {key: full[key] for key in ("ledgers", "stock_masters")}
        record(current, dict.fromkeys(scoped, []), "FINGERPRINT", 6, provider_rows=scoped,
                coverage={key: {row["identity"]: canonical_hash(row["data"]) for row in rows}
                          for key, rows in scoped.items()})
        for cursor, rate in enumerate((1, 5, 10), start=7):
            current = self.open_request()
            affected = {key: rows[:max(1, len(rows) * rate // 100)] for key, rows in scoped.items()}
            for rows in affected.values():
                for entry in rows:
                    entry["data"]["name"] += f" fingerprint {rate}"
            record(current, affected, "FINGERPRINT", cursor, provider_rows=scoped,
                   coverage={key: {row["identity"]: canonical_hash(row["data"]) for row in rows}
                             for key, rows in scoped.items()})
        if explicit_stock_size:
            record(self.open_request(), full, "FULL", 10)
            self.assertEqual(dict(TallyLedger.objects.filter(connection=self.first).values_list("external_id", "name")),
                             {row["identity"]: row["data"]["name"] for row in full["ledgers"]})
            self.assertEqual(dict(TallyStockMaster.objects.filter(connection=self.first).values_list("external_id", "name")),
                             {row["identity"]: row["data"]["name"] for row in full["stock_masters"]})
            self.assertEqual(TallyGstRate.objects.filter(connection=self.first).count(),
                             sum(len(row["data"].get("gst_rates", ())) for row in full["stock_masters"]))
        print("PHASE12D1_BENCHMARK " + json.dumps(results), flush=True)


class CustomerOnlyMasterSyncTests(MasterSyncFixture):
    create_financial_history = False

    def test_sync_status_reports_latest_scoped_publication_during_a_later_request(self):
        from .serializers import TallySyncRequestSerializer

        now = timezone.now()
        revision = operating_context(self.brand.pk).revision
        self.first.last_successful_sync_at = now - timezone.timedelta(days=1)
        self.first.save(update_fields=["last_successful_sync_at"])
        for status, delay in (("COMPLETED", 0), ("FAILED", 1)):
            run = TallySyncRun.objects.create(
                company=self.brand, connection=self.first, workspace_revision=revision,
                status=status, source_snapshot_at=now,
                completed_at=now + timezone.timedelta(seconds=delay),
            )
            TallySyncRequest.objects.create(
                company=self.brand, connection=self.first, workspace_revision=revision,
                status=status, completed_at=run.completed_at, sync_run=run,
            )
        later = TallySyncRequest.objects.create(
            company=self.brand, connection=self.first, workspace_revision=revision,
            status="FAILED", scheduling={"failure": "verification_pending"}, completed_at=timezone.now(),
        )
        data = TallySyncRequestSerializer(later).data
        self.assertEqual(timezone.datetime.fromisoformat(data["last_successful_sync_at"]), now)
        self.assertTrue(data["verification_pending"])

    def test_manual_sync_publishes_vouchers_only_after_complete_batches(self):
        from hashlib import sha256
        from apps.business.test_phase_one_cutover import headers
        from .dispatch_readiness import master_publication_id
        from .ledger_voucher_sync import PROFILE as VOUCHER_PROFILE, _wire_vouchers
        from .models import TallyFinancialCheckpoint, TallyVoucher, TallyVoucherVersion

        self.first.refresh_from_db()
        company = str(self.first.dataset_observed_guid)
        buyer, sales = [f"{company}-{i:08x}" for i in (11, 12)]
        self.ledger.external_id = buyer
        self.ledger.save(update_fields=["external_id"])
        masters = self.baseline()
        records = {"ledger_groups": masters["ledger_groups"], "ledgers": [
            self.upsert(buyer, self.ledger.name, group_external_id=self.child),
            self.upsert(sales, "Sales", group_external_id=self.group_id),
        ]}
        baseline = {
            "database": connection.settings_dict["NAME"], "connection": self.first.pk, "dataset": self.a.pk,
            "agent": self.first.agent.pk, "company_guid": company, "company": "Fixture",
            "workspace_revision": operating_context(self.brand.pk).provenance, "epoch": self.epoch,
            "endpoint": "http://127.0.0.1:9000/", "profile": ACTUAL_CUSTOMERS, "restored_connector": True,
            "manual_customer_refresh": {"installation": self.owner["installation"], "data_directory": r"C:\fixture",
                                        "provider_version": "1.0.0.0"},
            "components": {key: {"count": len(rows), "digest": canonical_hash(sorted(rows, key=lambda r: r["identity"]))}
                           for key, rows in records.items()},
        }
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=baseline):
            window = self.window(self.owner)
            lease = self.acquire(self.owner, window)
            self.headers = {"device": self.owner, "window": window, "lease": lease}
            admitted = self.send(self.fleet_url, {"action": "start_master", "request": lease["id"],
                                                "actual_master": True, "ledger_vouchers": True})
            self.assertEqual(admitted.status_code, 200, admitted.data)
            self.assertIn("ledger_vouchers", admitted.data["actual_master"])
            early = self.send(self.fleet_url, {"action": "ledger_vouchers_start"})
            self.assertEqual(early.status_code, 403)
            master_records = records
            body, url, pages = self.envelope({}, records, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_CUSTOMERS
            created = self.send("/api/tally/sync/start/", body)
            self.assertEqual(created.status_code, 201, created.data)
            for page in pages:
                self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
            done = self.send(url + "/finalize/")
            self.assertEqual(done.status_code, 200, done.data)
            context = operating_context(self.brand.pk)
            master_publication = master_publication_id(context)
            self.assertIsNotNone(master_publication)
            self.ledger.refresh_from_db()
            request_headers = headers(self.brand)
            customer = {"customer": self.ledger.customer_id}
            path = f"/api/tally/ledgers/{self.ledger.pk}/"
            api = self.admin_api()

            records = [{"voucher_guid": f"{company}-{i:08x}", "master_id": i, "alter_id": i + 100,
                        "voucher_date": "2026-08-03", "voucher_number": "DUP/1", "voucher_type": "Sales" if i == 20 else "Receipt",
                        "reference_number": "", "party_ledger_guid": buyer, "state": "REGULAR",
                        "accounting_effect": "POSTED", "postings": [
                            {"ledger_guid": ledger, "amount": amount, "is_deemed_positive": None,
                             "currency": None, "allocations": []}
                            for ledger, amount in ((buyer, "-20.00"), (sales, "20.00"))]}
                       for i in (20, 21)]
            records[1]["postings"][0]["amount"] = "30.00"
            records[1]["postings"][1]["amount"] = "-30.00"
            digest = sha256("".join(f"{r['voucher_guid']}/{r['master_id']}/{r['alter_id']}/{r['voucher_date']}\n"
                                    for r in records).encode()).hexdigest()
            item = {"tally_stock_item_name": "Sample Shirt", "billed_quantity": "2.50 Box = 25 pcs",
                    "actual_quantity": "3.00 Box = 30 pcs", "source_rate": "459.125/Box",
                    "source_amount": "1147.81", "discount": "", "hsn": "62052000", "direction": ""}
            records[0].update(entry_mode="Item Invoice", persisted_view="Invoice Voucher View", narration="From Tally",
                              item_lines=[item, {**item, "billed_quantity": "1 Box", "source_rate": "500.00/Box"}])
            records[1].update(entry_mode="Accounting Invoice", item_lines=[])
            books = {"as_of": "2026-08-03", "amounts": {buyer: "-125.00", sales: "0.00"}}
            start = {"action": "ledger_vouchers_start", "count": 2, "batches": 2, "digest": digest, "item_details": True,
                     "books_opening": books, "fingerprint_upload": True}
            foreign = {**start, "books_opening": {**books, "amounts": {str(uuid4()): "5.00"}}}
            self.assertEqual(self.send(self.fleet_url, foreign).status_code, 400)
            started = self.send(self.fleet_url, start)
            self.assertEqual(started.status_code, 200, started.data)
            self.assertTrue(started.data["fingerprint_upload"])
            self.assertFalse(started.data["has_baseline"])
            run = started.data["run"]
            self.assertEqual(self.send(self.fleet_url, start).data["run"], run)
            changed = {**start, "books_opening": {**books, "as_of": "2026-08-02"}}
            self.assertEqual(self.send(self.fleet_url, changed).status_code, 409)
            finish = {"action": "ledger_vouchers_finish", "run": run}
            for i, record in enumerate(records):
                page = {"action": "ledger_vouchers_page", "run": run, "page": {"batch_index": i,
                        "company_guid": company, "envelope_sha256": digest, "vouchers": [record]}}
                staged = self.send(self.fleet_url, page)
                self.assertEqual(staged.status_code, 200, staged.data)
                self.assertTrue(self.send(self.fleet_url, page).data["duplicate"])
                self.assertEqual(api.get(path + "statement/", customer, **request_headers).data["count"], 0)
                if i == 0:
                    self.assertEqual(self.send(self.fleet_url, finish).status_code, 409)
            self.assertEqual(self.send(self.fleet_url, finish).data, {"status": "COMPLETED", "vouchers": 2})
            self.assertEqual(self.send(self.fleet_url, finish).data, {"status": "COMPLETED", "vouchers": 2})
            self.assertIsNone(current_master_run(self.first, context))
            self.assertEqual(master_publication_id(context), master_publication)
            statement = api.get(path + "statement/", customer, **request_headers)
            self.assertEqual(statement.status_code, 200, statement.data)
            self.assertFalse(statement.data["complete"])
            summary = statement.data["summary"]
            self.assertEqual((summary["opening"], summary["opening_basis"]), ("-125.00", "TALLY_BOOKS"))
            self.assertEqual((summary["debit"], summary["credit"], summary["totals_basis"]),
                             ("20.00", "30.00", "SYNCED_VOUCHERS"))
            self.assertIsNone(summary["closing"])
            self.assertTrue(all(row["balance"] is None for row in statement.data["results"]))
            filtered = api.get(path + "statement/", {**customer, "category": "sales"}, **request_headers).data
            self.assertEqual(filtered["count"], 1)
            self.assertEqual(filtered["summary"], summary)
            wider = api.get(path + "statement/", {**customer, "from": "2026-08-02", "to": "2026-08-03"},
                            **request_headers).data["summary"]
            self.assertEqual((wider["books_opening"], wider["books_opening_as_of"]), ("-125.00", "2026-08-03"))
            self.assertIsNone(wider["opening"])
            self.assertIsNone(wider["debit"])
            self.assertEqual(api.get(path + "statement/", {**customer, "export": "statement",
                "version": statement.data["version"]}, **request_headers).status_code, 400)
            self.assertEqual(statement.data["count"], 2)
            self.assertEqual(TallyVoucher.objects.filter(connection=self.first).count(), 2)
            details = {}
            for row in statement.data["results"]:
                detail = api.get(path + f"vouchers/{row['id']}/", {**customer, "kind": "capture",
                                 "version": row["version"]}, **request_headers)
                self.assertEqual(detail.status_code, 200, detail.data)
                self.assertEqual(detail.data["reference"], "")
                details[detail.data["voucher_format"]] = detail.data
            invoice = details["Item Invoice"]
            self.assertEqual(invoice["narration"], "From Tally")
            self.assertEqual([line["source_rate"] for line in invoice["item_lines"]], ["459.125/Box", "500.00/Box"])
            self.assertEqual(invoice["item_lines"][0]["quantity_pieces"], "2.50 Box = 25 pcs")
            self.assertEqual(invoice["item_lines"][0]["actual_quantity"], "3.00 Box = 30 pcs")
            self.assertEqual(invoice["item_lines"][0]["amount"], "1147.81")
            self.assertEqual(details["Accounting Invoice"]["item_lines"], [])
            self.assertEqual(len(details["Accounting Invoice"]["postings"]), 2)
            self.assertFalse(TallyFinancialCheckpoint.objects.exists())
            self.assertEqual(self.close(self.owner, window).status_code, 200)

            index = api.get(path + "statement/", {**customer, "mirror": "index"}, **request_headers)
            self.assertEqual(index.status_code, 200, index.data)
            self.assertEqual(len(index.data["index"]), 2)
            old_revisions = {entry["key"]: entry["revision"] for entry in index.data["index"]}
            cached = api.get(path + "statement/", {**customer, "mirror": "index", "known": index.data["marker"]},
                             **request_headers)
            self.assertTrue(cached.data["unchanged"])
            self.assertNotIn("index", cached.data)

            window = self.window(self.owner)
            lease = self.acquire(self.owner, window)
            self.headers = {"device": self.owner, "window": window, "lease": lease}
            admitted = self.send(self.fleet_url, {"action": "start_master", "request": lease["id"],
                                                "actual_master": True, "ledger_vouchers": True})
            self.assertEqual(admitted.status_code, 200, admitted.data)
            previous = {row.component: {"publication": str(row.publication.sync_id), "cursor": row.cursor}
                        for row in TallyMasterCheckpoint.objects.filter(connection=self.first)}
            body, url, pages = self.envelope(previous, master_records, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_CUSTOMERS
            self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
            for page in pages:
                self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
            self.assertEqual(self.send(url + "/finalize/").status_code, 200)

            records[0]["voucher_type"] = "SALES"
            records[0]["voucher_number"] = "DUP/1 revised"
            digest = sha256("".join(f"{r['voucher_guid']}/{r['master_id']}/{r['alter_id']}/{r['voucher_date']}\n"
                                    for r in records).encode()).hexdigest()
            replay = self.send(self.fleet_url, {**start, "digest": digest, "batches": 1})
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertTrue(replay.data["has_baseline"])
            run = replay.data["run"]
            ids = [record["voucher_guid"] for record in records]
            match = self.send(self.fleet_url, {"action": "ledger_vouchers_match", "run": run, "identities": ids})
            self.assertEqual(match.status_code, 200, match.data)
            proofs = match.data["fingerprints"]
            self.assertNotEqual(proofs[ids[0]], canonical_hash(records[0]))
            self.assertEqual(proofs[ids[1]], canonical_hash(records[1]))
            compact = {"voucher_guid": ids[1], "wire_sha256": proofs[ids[1]]}
            page = {"batch_index": 0, "company_guid": company, "envelope_sha256": digest}
            batch = {"action": "ledger_vouchers_page", "run": run}
            rejected = self.send(self.fleet_url, {**batch, "page": {**page,
                "vouchers": [records[0], {**compact, "wire_sha256": "0" * 64}]}})
            self.assertEqual(rejected.status_code, 409, rejected.data)
            upload = {**batch, "page": {**page, "vouchers": [records[0], compact]}}
            staged = self.send(self.fleet_url, upload)
            self.assertEqual(staged.status_code, 200, staged.data)
            self.assertTrue(self.send(self.fleet_url, upload).data["duplicate"])
            self.assertEqual(self.send(self.fleet_url, {**finish, "run": run}).status_code, 200)
            self.assertEqual(set(TallyVoucherVersion.objects.filter(run_id=run).values_list("disposition", flat=True)),
                             {"VERIFIED", "REPLAY"})
            receipt = TallyVoucherVersion.objects.get(run_id=run, external_id=ids[1])
            self.assertEqual(receipt.evidence["wire_sha256"], proofs[ids[1]])
            scope = receipt.run.snapshot.reconciliation[VOUCHER_PROFILE]
            repeated, fingerprints = _wire_vouchers(receipt.run, {**scope, "previous_run": run}, [compact])
            self.assertEqual(repeated[0]["voucher_guid"], ids[1])
            self.assertEqual(repeated[0]["postings"][0]["currency"], None)
            self.assertEqual(fingerprints, {ids[1]: proofs[ids[1]]})

            updated = api.get(path + "statement/", {**customer, "mirror": "index", "known": index.data["marker"]},
                              **request_headers)
            self.assertEqual(updated.status_code, 200, updated.data)
            changed = [entry for entry in updated.data["index"] if old_revisions.get(entry["key"]) != entry["revision"]]
            self.assertEqual(len(changed), 1)
            query = {**customer, "mirror": "rows", "key": [changed[0]["key"]]}
            self.assertEqual(api.get(path + "statement/", {**query, "version": index.data["version"]},
                                     **request_headers).status_code, 409)
            result = api.get(path + "statement/", {**query, "version": updated.data["version"]}, **request_headers)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["rows"][0]["revision"], changed[0]["revision"])
            revised = result.data["rows"][0]["record"]
            self.assertEqual((revised["voucher_type"], revised["voucher_number"]), ("SALES", "DUP/1 revised"))
            current_summary = api.get(path + "statement/", customer, **request_headers).data["summary"]
            for field in ("opening", "closing", "debit", "credit"):
                self.assertEqual(current_summary[field], summary[field])
            self.assertEqual(self.close(self.owner, window).status_code, 200)

    def test_verified_ledger_additions_keep_the_independent_baseline_and_replay_safely(self):
        from datetime import timedelta
        from apps.agents.models import Agent
        from apps.business.test_dataset_operating_context import user
        from apps.business.test_phase_one_cutover import headers
        from apps.orders.models import Order
        from .dispatch_readiness import dispatch_company_observed_at, dispatch_freshness_policy, dispatch_sales_ledger_options
        from .models import TallyAgentGroupAssignment, TallyCustomerSalesLedger, TallyLedgerGroup

        self.first.refresh_from_db()
        rows = {key: value for key, value in self.baseline().items() if key in ("ledger_groups", "ledgers")}
        sales_group, new_customer_group = str(uuid4()), str(uuid4())
        rows["ledger_groups"].append(self.upsert(sales_group, "Sales Accounts"))
        rows["ledger_groups"].append(self.upsert(new_customer_group, "Separate Debtors", parent_external_id=self.group_id))
        old_profile = {"address": "Old billing address", "email": "old@fixture.invalid", "gstin": "",
                       "gst_registration_type": "Unregistered", "state": "Kerala", "bill_credit_period": "30 Days"}
        new_profile = {"address": "New billing address", "email": "new@fixture.invalid", "gstin": "33ABCDE1234F1Z5",
                       "gst_registration_type": "Regular", "state": "Tamil Nadu", "bill_credit_period": "45 Days"}
        context = operating_context(self.brand.pk)
        scope = {
            "database": connection.settings_dict["NAME"], "connection": self.first.pk, "dataset": self.first.dataset_id,
            "agent": self.first.agent.pk, "company_guid": str(self.first.dataset_observed_guid),
            "workspace_revision": context.provenance, "company": "Fixture", "endpoint": "http://127.0.0.1:9099",
            "epoch": self.epoch, "profile": ACTUAL_CUSTOMERS, "routine_ledger_additions": True, "customer_statistics": True,
            "named_ledger_fields": ["group_external_id", "mobile", "name", *old_profile],
            "components": {key: {"count": len(items), "digest": canonical_hash(sorted(items, key=lambda row: row["identity"]))}
                           for key, items in rows.items()},
        }
        native_id = f"{self.first.dataset_observed_guid}-0000a041"
        sales_id = f"{self.first.dataset_observed_guid}-0000a042"

        def capture():
            body, url, pages = self.envelope(self.open_request(actual=True), rows, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_LEDGER_ADDITIONS
            for component, items in rows.items():
                coverage = body["master_capture"]["components"][component]
                coverage["census_digest"] = canonical_hash(sorted(row["identity"] for row in items))
                coverage["statistics_count"] = len(items)
            return body, url, pages

        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            body, url, pages = self.envelope(self.open_request(actual=True), rows, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_CUSTOMERS
            self.publish(body, url, pages)
            original = self.committed()
            self.assignment.delete()
            TallyAgentGroupAssignment.objects.create(company=self.brand, agent=self.agent,
                group=TallyLedgerGroup.objects.get(connection=self.first, external_id=self.child))
            rows["ledgers"].append(self.upsert(native_id, "New ledger buyer", group_external_id=self.child,
                                              is_customer=True, mobile="5550001", **old_profile))
            rows["ledgers"].append(self.upsert(sales_id, "Test Sales ledger", group_external_id=sales_group))
            body, url, pages = capture()
            ledger_coverage = body["master_capture"]["components"]["ledgers"]
            ledger_coverage["statistics_count"] -= 1
            self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 400)
            ledger_coverage["statistics_count"] += 1
            self.publish(body, url, pages, check_replay=True)
            customer = Customer.objects.get(tally_ledger__external_id=native_id)
            self.assertEqual(customer.tally_ledger.customer_id, customer.pk)
            self.assertEqual(customer.dataset_id, self.first.dataset_id)
            replacement = Agent.objects.create(user=user(self.brand, "ledger-move-agent", role="AGENT"))
            TallyAgentGroupAssignment.objects.create(company=self.brand, agent=replacement,
                group=TallyLedgerGroup.objects.get(connection=self.first, external_id=new_customer_group))
            previous_api, replacement_api = self.admin_api(self.agent.user), self.admin_api(replacement.user)
            request_headers = headers(self.brand)
            customer_url = f"/api/customers/{customer.pk}/"
            self.assertEqual(previous_api.get(customer_url, **request_headers).status_code, 200)
            self.assertEqual(replacement_api.get(customer_url, **request_headers).status_code, 404)
            history = previous_api.post("/api/orders/", {"customer": customer.pk}, format="json", **request_headers)
            self.assertEqual(history.status_code, 201, history.data)
            customer.email = "customer-override@fixture.invalid"
            customer.save(update_fields=["email"])
            checkpoint = TallyMasterCheckpoint.objects.get(connection=self.first, component="ledgers")
            group_checkpoint = TallyMasterCheckpoint.objects.get(connection=self.first, component="ledger_groups")
            self.assertEqual(group_checkpoint.publication_id, checkpoint.publication_id)
            self.assertEqual(group_checkpoint.baseline_id, original["ledger_groups"][0])
            self.assertEqual(group_checkpoint.digest, original["ledger_groups"][2])
            self.assertEqual(checkpoint.baseline_id, original["ledgers"][0])
            self.assertIsNone(current_master_run(self.first, context))
            self.first.refresh_from_db()
            self.assertEqual(self.first.status, "CONNECTED")
            self.assertIsNone(self.first.last_successful_sync_at)
            sales = TallyLedger.objects.get(connection=self.first, external_id=sales_id)
            option = {"id": sales.pk, "name": sales.name}
            self.first.accounting_config = {"invoice_stock_catalog_id": self.stock_id}
            self.first.save(update_fields=["accounting_config"])
            dispatch_options = dispatch_sales_ledger_options(context, customer.pk)
            self.assertEqual(dispatch_options["ledgers"], [option])
            self.assertIn("on hold", dispatch_options["invoice_hold_reason"])
            TallyCustomerSalesLedger.objects.create(customer=customer, ledger=sales)
            self.assertEqual(dispatch_sales_ledger_options(context, customer.pk)["saved_ledger"], option)
            approved = {
                **scope, "commercial_testing_brand": self.brand.pk,
                "manual_customer_refresh": {"installation": self.owner["installation"]},
                "dispatch_freshness_seconds": dict.fromkeys((
                    "company_identity", "master_sync", "customer_ledger", "stock_master", "accounting_config",
                ), 86400),
            }
            with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=approved):
                self.assertEqual(dispatch_freshness_policy(context)["company_identity"], timedelta(days=1))
                self.assertIsNone(dispatch_freshness_policy())
                self.assertEqual(dispatch_company_observed_at(context, self.first, self.first.agent, None),
                                 checkpoint.publication.source_snapshot_at)
                with self.settings(TALLY_ACTUAL_MASTER_BASELINE={**approved, "epoch": str(uuid4())}):
                    self.assertEqual(dispatch_company_observed_at(context, self.first, self.first.agent, None),
                                     self.first.dataset_verified_at)
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE={**scope, "epoch": str(uuid4())}):
                denied = dispatch_sales_ledger_options(context, customer.pk)
                self.assertFalse(denied["ledgers"])
                self.assertIsNone(denied["saved_ledger"])
            self.publish(*capture())
            self.assertEqual(Customer.objects.get(tally_ledger__external_id=native_id).pk, customer.pk)
            self.assertEqual(self.committed()["ledgers"][2], checkpoint.digest)

            committed = self.committed()
            self.first.refresh_from_db()
            previous_connection_status = self.first.status
            rows["ledgers"][0]["data"]["name"] = "Unapproved existing ledger edit"
            body, url, pages = capture()
            self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
            for page in pages:
                self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
            failed = self.send(url + "/finalize/")
            self.assertEqual(failed.status_code, 200, failed.data)
            self.assertEqual(failed.data["status"], "FAILED")
            self.assertEqual(failed.data["errors"], [LEDGER_REFERENCE_CHANGED])
            request = TallySyncRequest.objects.get(pk=self.headers["lease"]["id"])
            self.assertEqual((request.status, request.scheduling["failure"]), ("FAILED", "reference_changed"))
            self.assertEqual(self.send(url + "/finalize/").data["status"], "FAILED")
            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
            self.assertEqual(self.committed(), committed)
            self.first.refresh_from_db()
            self.assertEqual(self.first.status, previous_connection_status)
            self.assertEqual(TallyLedger.objects.get(connection=self.first, external_id=self.ledger_id).name, "A Buyer")

            rows["ledgers"][0]["data"]["name"] = "A Buyer"
            buyer = next(row for row in rows["ledgers"] if row["identity"] == native_id)
            buyer["data"].update(name="Renamed ledger buyer", mobile="5550002", group_external_id=new_customer_group,
                                 **new_profile)

            def selective_capture(marker):
                body, url, pages = capture()
                page = next(page for page in pages if page["component"] == "ledgers")
                page["records"] = [buyer]
                page["ledger_observations"] = {native_id: {"master_id": 0xa041, "alter_id": marker,
                    "fields": {"name": "Renamed ledger buyer", "mobile": "5550002",
                               "group_external_id": "Separate Debtors", **new_profile}}}
                body["master_capture"]["components"]["ledgers"].update(
                    strategy="FINGERPRINT", records=1, digest=canonical_hash([page]), coverage_count=len(rows["ledgers"]),
                    coverage_digest=canonical_hash({row["identity"]: canonical_hash(row["data"]) for row in rows["ledgers"]}),
                )
                return body, url, pages

            self.publish(*selective_capture(7), check_replay=True)
            customer.refresh_from_db()
            self.assertEqual((customer.name, customer.contact, customer.tally_ledger.mobile),
                             ("Renamed ledger buyer", "5550002", "5550002"))
            self.assertEqual(customer.tally_ledger.parent_group.external_id, new_customer_group)
            self.assertEqual({field: getattr(customer.tally_ledger, field) for field in new_profile}, new_profile)
            self.assertEqual((customer.address, customer.state, customer.gst, customer.email),
                (new_profile["address"], new_profile["state"], new_profile["gstin"], "customer-override@fixture.invalid"))
            self.assertEqual(customer.agent_id, replacement.pk)
            self.assertEqual(previous_api.get(customer_url, **request_headers).status_code, 404)
            self.assertEqual(replacement_api.get(customer_url, **request_headers).status_code, 200)
            self.assertEqual(Order.objects.get(pk=history.data["id"]).agent_id, self.agent.pk)
            new_order = replacement_api.post("/api/orders/", {"customer": customer.pk}, format="json", **request_headers)
            self.assertEqual(new_order.status_code, 201, new_order.data)
            self.assertEqual(Order.objects.get(pk=new_order.data["id"]).agent_id, replacement.pk)
            new_checkpoint = TallyMasterCheckpoint.objects.get(connection=self.first, component="ledgers")
            self.assertEqual(new_checkpoint.cursor, 0)
            self.assertEqual(new_checkpoint.evidence["records"][native_id]["named_revision"], 7)
            self.assertEqual(new_checkpoint.publication.snapshot.reconciliation["master_change_counts"],
                             {"records_added": 0, "records_updated": 1})

            extra = [self.upsert(f"{self.first.dataset_observed_guid}-{marker:08x}", f"Batch buyer {marker}",
                                 group_external_id=self.child, is_customer=True, mobile="5550101")
                     for marker in range(0xb000, 0xb015)]
            rows["ledgers"].extend(extra)
            self.publish(*capture())
            original_links = dict(Customer.objects.filter(tally_ledger__external_id__in=[
                row["identity"] for row in extra]).values_list("tally_ledger__external_id", "pk"))
            for row in extra:
                row["data"]["mobile"] = "5550102"
            body, url, pages = capture()
            group_page = next(page for page in pages if page["component"] == "ledger_groups")
            template = next(page for page in pages if page["component"] == "ledgers")
            ledger_pages = []
            for index, batch in enumerate((extra[:20], extra[20:])):
                ledger_pages.append({**template, "page": index, "terminal": index == 1, "records": batch,
                    "ledger_observations": {
                        row["identity"]: {"master_id": int(row["identity"][-8:], 16), "alter_id": 8,
                                          "fields": {"mobile": "5550102"}}
                        for row in batch
                    }})
            body["expected_batches"] = 3
            body["master_capture"]["components"]["ledgers"].update(
                strategy="FINGERPRINT", pages=2, records=len(extra), digest=canonical_hash(ledger_pages),
                coverage_count=len(rows["ledgers"]),
                coverage_digest=canonical_hash({row["identity"]: canonical_hash(row["data"]) for row in rows["ledgers"]}),
            )
            self.publish(body, url, [group_page, *ledger_pages], check_replay=True)
            self.assertEqual(dict(Customer.objects.filter(tally_ledger__external_id__in=original_links,
                contact="5550102").values_list("tally_ledger__external_id", "pk")), original_links)
            new_checkpoint.refresh_from_db()
            self.assertEqual(new_checkpoint.cursor, 0)
            self.assertEqual(new_checkpoint.publication.snapshot.reconciliation["master_change_counts"],
                             {"records_added": 0, "records_updated": 21})

    def test_stock_catalog_publishes_descriptive_rows_without_accounting_authority(self):
        from apps.business.test_phase_one_cutover import headers

        self.first.refresh_from_db()
        context = operating_context(self.brand.pk)
        full = self.baseline()
        rows = {component: full[component] for component in ("ledger_groups", "ledgers", *CATALOG_FIELDS)}
        for component, fields in CATALOG_FIELDS.items():
            for entry in rows[component]:
                data = entry["data"]
                defaults = {"guid": entry["identity"], "formal_name": "Pieces", "path": "", "depth": 0,
                            "decimal_places": 0, "parent_external_id": "", "parent_group": ""}
                entry["data"] = {field: data.get(field, defaults.get(field)) for field in fields}
        # The saved Tally catalog includes items whose base unit is explicitly absent.
        rows["stock_masters"][0]["data"]["unit"] = ""
        verified_item_id = str(uuid4())
        rows["stock_masters"].append(self.upsert(verified_item_id, "Invoice Shirt", guid=verified_item_id, parent_group="", unit="pcs"))
        scope = {"database": connection.settings_dict["NAME"], "connection": self.first.pk, "dataset": self.first.dataset_id,
                 "agent": self.first.agent.pk, "company_guid": str(self.first.dataset_observed_guid),
                 "workspace_revision": context.provenance, "company": "Fixture", "endpoint": "http://127.0.0.1:9099",
                 "epoch": self.epoch, "profile": ACTUAL_CATALOG,
                 "components": {key: {"count": len(records), "digest": canonical_hash(sorted(records, key=lambda row: row["identity"]))}
                                for key, records in rows.items()}}
        admin = self.admin_api()
        params = {"connection": self.first.pk, "catalog": "true"}
        units = "/api/tally/units/"
        stock = "/api/tally/stock-masters/"
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            body, url, pages = self.envelope(self.open_request(actual=True), rows, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_CATALOG
            self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
            for page in pages[:-1]:
                self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
            self.assertEqual(self.send(url + "/finalize/").status_code, 400)
            self.assertEqual(admin.get(stock, params, **headers(self.brand)).data["count"], 0)
            self.assertEqual(self.send(url + "/master-pages/", pages[-1]).status_code, 200)
            result = self.send(url + "/finalize/")
            self.assertEqual(result.status_code, 200, result.data)
            self.assertIsNone(current_master_run(self.first, context))
            self.assertFalse(TallyStockMaster.objects.filter(connection=self.first).exists())
            self.assertEqual(set(self.committed()), set(rows))
            for path, component in ((units, "units"), (stock, "stock_masters")):
                published = admin.get(path, params, **headers(self.brand))
                self.assertEqual(published.status_code, 200, published.data)
                self.assertEqual({row["external_id"] for row in published.data["results"]},
                                 {row["identity"] for row in rows[component]})
                self.assertTrue(all(row["catalog_only"] and "gst_rates" not in row for row in published.data["results"]))
            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)

        voucher_rows = full["voucher_types"]
        rows["voucher_types"] = voucher_rows
        setup = {**scope, "profile": ACTUAL_SETUP, "routine_ledger_additions": True,
                 "components": {**scope["components"], "voucher_types": {
            "count": len(voucher_rows), "digest": canonical_hash(voucher_rows),
        }}}
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=setup):
            body, url, pages = self.envelope(self.open_request(actual=True), rows, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_SETUP
            result = self.send("/api/tally/sync/start/", body)
            self.assertEqual(result.status_code, 201, result.data)
            for page in pages:
                self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
            result = self.send(url + "/finalize/")
            self.assertEqual(result.status_code, 200, result.data)
            self.assertIsNone(current_master_run(self.first, context))
            self.assertEqual(set(self.committed()), set(rows))
            self.assertEqual(admin.get(units, {"connection": self.first.pk}, **headers(self.brand)).data["count"], 1)
            voucher = admin.get("/api/tally/voucher-types/", {"connection": self.first.pk}, **headers(self.brand)).data["results"][0]
            self.assertEqual(voucher["name"], "Sales")
            self.assertIsNone(voucher["is_inventory_voucher"])
            self.assertFalse(TallyStockMaster.objects.filter(connection=self.first).exists())

            from .views import AdminConnectionDetailView

            original_patch = AdminConnectionDetailView.patch

            def hosted_patch(view, request, pk):
                request.tally_hosted_invoice_draft = True
                return original_patch(view, request, pk)

            with (mock.patch.object(AdminConnectionDetailView, "patch", hosted_patch),
                    mock.patch("apps.tally.views.installed_optional_profile", return_value={"prepare": True})):
                route = f"/api/tally/connections/{self.first.pk}/"
                saved = admin.patch(route, {"invoice_stock_catalog_id": self.stock_id}, format="json", **headers(self.brand))
                self.assertEqual(saved.status_code, 200, saved.data)
                self.assertEqual(saved.data["accounting_config"]["invoice_stock_catalog_id"], self.stock_id)
                self.assertNotIn("invoice_stock_master_id", saved.data["accounting_config"])
                self.assertFalse(saved.data["ready"])
                existing = {**saved.data["accounting_config"], "voucher_class": "5%", "supplier_gstin": "32AAAFX2362C1ZP"}
                self.first.accounting_config = existing
                self.first.save(update_fields=["accounting_config"])
                saved = admin.patch(route, {"accounting_config": {
                    "invoice_representation": "INVENTORY",
                    "invoice_stock_catalog_id": self.stock_id,
                    "invoice_stock_master_id": None,
                }}, format="json", **headers(self.brand))
                self.assertEqual(saved.status_code, 200, saved.data)
                self.assertEqual(saved.data["accounting_config"], {
                    **existing, "invoice_representation": "INVENTORY", "voucher_mode": "INVENTORY", "unit": "", "unit_id": None,
                })
                denied = admin.patch(route, {"invoice_stock_catalog_id": str(uuid4())}, format="json", **headers(self.brand))
                self.assertEqual(denied.status_code, 400, denied.data)
                self.first.refresh_from_db()
                self.assertEqual(self.first.accounting_config["invoice_stock_catalog_id"], self.stock_id)
                self.assertFalse(TallyStockMaster.objects.filter(connection=self.first).exists())

                from .models import TallyStockDeductionAuthorization

                submitted = {"invoice_representation": "INVENTORY", "invoice_stock_master_id": None,
                             "invoice_stock_catalog_id": self.stock_id, "tally_stock_deduction_allowed": True}
                auth = TallyStockDeductionAuthorization.objects.filter(connection=self.first)
                denied = admin.patch(route, {"accounting_config": submitted}, format="json", **headers(self.brand))
                self.assertEqual(denied.status_code, 403, denied.data)
                self.assertFalse(auth.exists())
                with (mock.patch("apps.tally.views.installed_optional_profile",
                                 return_value={"prepare": True, "verified_gst_item_profiles": [{}]}),
                      mock.patch("apps.tally.views.installed_optional_runtime", return_value=True),
                      mock.patch("apps.tally.views.installed_gst_item_pilot", return_value=None) as pilot):
                    denied = admin.patch(route, {"accounting_config": submitted}, format="json", **headers(self.brand))
                    self.assertEqual(denied.status_code, 400, denied.data)
                    self.assertFalse(auth.exists())

                    pilot.return_value = {"voucher_class": "5%"}
                    approved = admin.patch(route, {"accounting_config": submitted}, format="json", **headers(self.brand))
                    self.assertEqual(approved.status_code, 200, approved.data)
                    self.assertTrue(approved.data["optional_stock_effect_approved"])
                    self.assertEqual(approved.data["accounting_config"], {
                        **saved.data["accounting_config"], "tally_stock_deduction_allowed": True,
                    })
                    self.assertEqual(auth.get().authorized_by_id, self.admin.pk)
                    self.assertTrue(auth.get().risk_acknowledged)

                    submitted["tally_stock_deduction_allowed"] = False
                    revoked = admin.patch(route, {"accounting_config": submitted}, format="json", **headers(self.brand))
                    self.assertEqual(revoked.status_code, 200, revoked.data)
                    self.assertFalse(revoked.data["optional_stock_effect_approved"])
                    self.assertFalse(auth.get().is_authorized)

            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
            before_refresh = self.committed()
            refresh_rows = {key: rows[key] for key in ("ledger_groups", "ledgers", "voucher_types")}
            body, url, pages = self.envelope(self.open_request(actual=True), refresh_rows, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_LEDGER_ADDITIONS
            body["master_capture"]["components"]["ledgers"]["census_digest"] = canonical_hash(
                sorted(row["identity"] for row in rows["ledgers"]))
            voucher_page = next(page for page in pages if page["component"] == "voucher_types")
            sales_type = voucher_rows[0]["identity"]
            allocation = {"sales_ledger": "Sales at 12%", "tax_ledgers": ["Output IGST"]}
            catalog = {sales_type: {"New 12%": allocation}}
            voucher_page["voucher_classes"] = catalog
            body["master_capture"]["components"]["voucher_types"]["digest"] = canonical_hash([voucher_page])
            self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
            for page in pages:
                staged = self.send(url + "/master-pages/", page)
                self.assertEqual(staged.status_code, 200, staged.data)
            checkpoint = TallyMasterCheckpoint.objects.get(connection=self.first, component="voucher_types")
            self.assertNotIn("voucher_classes", checkpoint.evidence)
            replay = self.send(url + "/master-pages/", voucher_page)
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertTrue(replay.data["duplicate"])
            finalized = self.send(url + "/finalize/")
            self.assertEqual(finalized.status_code, 200, finalized.data)
            current = self.committed()
            self.assertEqual(current["stock_masters"], before_refresh["stock_masters"])
            for component in refresh_rows:
                self.assertNotEqual(current[component][0], before_refresh[component][0])
                if component != "voucher_types":
                    self.assertEqual(current[component][2], before_refresh[component][2])
            checkpoint = TallyMasterCheckpoint.objects.get(connection=self.first, component="voucher_types")
            self.assertEqual(checkpoint.evidence["voucher_classes"], catalog)

            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
            stock = TallyMasterCheckpoint.objects.select_related("publication").get(
                connection=self.first, component="stock_masters")
            body, url, pages = self.envelope(self.open_request(actual=True), rows, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_LEDGER_ADDITIONS
            body["master_capture"]["components"]["ledgers"]["census_digest"] = canonical_hash(
                sorted(row["identity"] for row in rows["ledgers"]))
            self.publish(body, url, pages)
            refreshed = TallyMasterCheckpoint.objects.select_related("publication").get(pk=stock.pk)
            self.assertEqual(refreshed.baseline_id, stock.baseline_id)
            self.assertEqual(refreshed.source, stock.source)
            self.assertEqual(refreshed.digest, stock.digest)
            self.assertGreater(refreshed.publication.source_snapshot_at, stock.publication.source_snapshot_at)

        from .dispatch_readiness import _catalog_stock_proof, _partial_dispatch_checkpoints, dispatch_sales_ledger_options

        self.first.accounting_config.update(invoice_stock_catalog_id=verified_item_id, invoice_representation="ACCOUNTING",
                                            invoice_tax_mode="NO_GST_TEST", sync_intent="OPTIONAL", optional_voucher_enabled=True)
        self.first.save(update_fields=["accounting_config"])
        checkpoint = TallyMasterCheckpoint.objects.get(connection=self.first, component="stock_masters")
        proof = dict(identity=verified_item_id, name="Invoice Shirt", unit="pcs", hsn="62052000",
                     catalog_digest=checkpoint.digest, observed_at=timezone.now().isoformat(),
                     provider_sha256="1" * 64, reference_sha256="2" * 64)
        for digest, draft in ((checkpoint.digest, False), ("0" * 64, True)):
            approved = {**setup, "commercial_testing_brand": self.brand.pk, "optional_sales": {
                "prepare": True, "no_gst_test": True, "no_gst_stock_item": {**proof, "catalog_digest": digest},
            }}
            with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=approved):
                options = dispatch_sales_ledger_options(context, None)
                self.assertEqual(options["stock_item"], {"name": "Invoice Shirt", "catalog_draft": draft})
                self.assertIn("invoice_hold_reason", options)
                sales = next(voucher for voucher in options["voucher_types"] if voucher["name"] == "Sales")
                self.assertIn({"name": "New 12%", "selectable": False, **allocation}, sales["classes"])
        with (self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE={
                **setup, "commercial_testing_brand": self.brand.pk,
                "optional_sales": {"no_gst_stock_item": {**proof, "observed_at": "2020-01-01T00:00:00+00:00"}},
              }),
              mock.patch("apps.tally.dispatch_readiness.installed_gst_item_pilot", return_value={"recurring_opt_in": True})):
            observed = _catalog_stock_proof(context, self.first, _partial_dispatch_checkpoints(self.first, context))
            self.assertEqual(observed["observed_at"], refreshed.publication.source_snapshot_at)

        from .models import TallyVoucherType

        voucher = TallyVoucherType.objects.get(connection=self.first, name="Sales")
        voucher.numbering_method = "Automatic"
        voucher.save(update_fields=["numbering_method"])
        self.first.accounting_config.update(voucher_type=voucher.name, voucher_type_id=voucher.pk,
                                            optional_voucher_type_id=voucher.pk, tax_ledgers=[])
        self.first.save(update_fields=["accounting_config"])
        voucher_date = timezone.localdate().isoformat()
        qualified = {
            **setup, "commercial_testing_brand": self.brand.pk,
            "dispatch_freshness_seconds": dict.fromkeys(
                ("company_identity", "master_sync", "customer_ledger", "stock_master", "accounting_config"), 86400,
            ),
            "optional_sales": {"prepare": True, "no_gst_test": True, "manual_execution": True,
                               "no_gst_stock_item": proof, "no_gst_accounting_invoice": {
                                   "voucher_type_guid": voucher.external_id, "voucher_date": voucher_date,
                                   "source_epoch": self.epoch, "readback_sha256": "a" * 64,
                               }},
            "manual_customer_refresh": {"installation": self.owner["installation"],
                                        "data_directory": r"C:\isolated\tally", "provider_version": "1.1.7.1"},
        }
        url = f"/api/tally/connections/{self.first.pk}/accounting-readiness/"
        with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=qualified):
            report = admin.get(url, {"preview": "true"}, **headers(self.brand)).data
            self.assertTrue(report["optional_sales_setup"]["manual_send_configured"])
            self.assertTrue(report["optional_sales_setup"]["uses_invoice_creation_date"])
            self.assertEqual(report["optional_sales_setup"]["stock_item"], {
                "external_id": verified_item_id, "name": "Invoice Shirt", "unit": "pcs",
            })
            self.assertNotIn("stock_masters_not_imported", {row["code"] for row in report["issues"]})
            self.first.accounting_config["invoice_stock_catalog_id"] = self.stock_id
            self.first.save(update_fields=["accounting_config"])
            report = admin.get(url, {"preview": "true"}, **headers(self.brand)).data
            self.assertIsNone(report["optional_sales_setup"]["stock_item"])
            self.assertIn("invoice_stock_item_unverified", {
                row["code"] for row in report["issues"] if row["invoice_blocking"]
            })
        self.assertFalse(TallyStockMaster.objects.filter(connection=self.first).exists())

    def test_https_workspace_signals_manual_queue_only_to_the_approved_installation(self):
        self.first.refresh_from_db()
        scope = {
            "database": connection.settings_dict["NAME"], "connection": self.first.pk, "dataset": self.first.dataset_id,
            "agent": self.first.agent.pk, "company_guid": str(self.first.dataset_observed_guid),
            "workspace_revision": operating_context(self.brand.pk).provenance, "company": "Fixture",
            "endpoint": "http://127.0.0.1:9099", "epoch": self.epoch, "profile": ACTUAL_CUSTOMERS,
            "manual_customer_refresh": {"installation": self.owner["installation"],
                "data_directory": r"C:\isolated\tally", "provider_version": "1.1.7.1"},
        }
        path = "/api/tally/connector/workspace/"
        with override_settings(TALLY_ACTUAL_MASTER_BASELINE=scope, TALLY_ACTUAL_HTTPS_HOST="backendtest.xlapparals.in"):
            self.first.connector_last_seen_at = None
            self.first.save(update_fields=["connector_last_seen_at"])
            self.assertNotIn("queued_customer_refresh", self.get(path, self.other).data)
            self.first.refresh_from_db()
            self.assertIsNone(self.first.connector_last_seen_at)
            idle = self.get(path, self.owner)
            self.assertEqual(idle.status_code, 200, idle.data)
            self.assertNotIn("queued_customer_refresh", idle.data)
            self.first.refresh_from_db()
            self.assertIsNotNone(self.first.connector_last_seen_at)
            self.assertEqual(self.queue().status_code, 201)
            pending = self.get(path, self.owner)
            self.assertEqual(pending.data["queued_customer_refresh"], {
                "data_directory": r"C:\isolated\tally", "provider_version": "1.1.7.1",
            })
            self.assertNotIn("queued_customer_refresh", self.get(path, self.other).data)
            self.assertEqual(self.admin_fleet("pause", purpose="MAINTENANCE").status_code, 200)
            self.assertNotIn("queued_customer_refresh", self.get(path, self.owner).data)

    def test_installed_desktop_can_queue_one_scoped_manual_request(self):
        from .fleet_views import ConnectorFleetView

        self.first.refresh_from_db()
        context = operating_context(self.brand.pk)
        scope = {
            "database": connection.settings_dict["NAME"], "connection": self.first.pk, "dataset": self.first.dataset_id,
            "agent": self.first.agent.pk, "company_guid": str(self.first.dataset_observed_guid),
            "workspace_revision": context.provenance, "profile": ACTUAL_CUSTOMERS,
            "manual_customer_refresh": {"installation": self.owner["installation"], "desktop_requested_by": self.admin.pk,
                                        "data_directory": r"C:\isolated\tally", "provider_version": "1.1.7.1"},
        }
        view = ConnectorFleetView.post

        def hosted(view_self, request):
            request.tally_hosted_desktop_sync = True
            return view(view_self, request)

        command = {"action": "queue_actual_master"}
        with override_settings(TALLY_ACTUAL_MASTER_BASELINE=scope), mock.patch.object(ConnectorFleetView, "post", hosted):
            self.assertEqual(self.post(self.fleet_url, command, self.other).status_code, 403)
            queued = self.post(self.fleet_url, command, self.owner)
            self.assertEqual(queued.status_code, 200, queued.data)
            self.assertEqual(self.post(self.fleet_url, command, self.owner).data, queued.data)
            mobile = self.queue()
            self.assertEqual(mobile.status_code, 200, mobile.data)
            self.assertEqual(mobile.data["id"], queued.data["request"])
            row = TallySyncRequest.objects.get(pk=queued.data["request"])
            self.assertEqual(row.status, "QUEUED")
            self.assertEqual(row.workspace_revision, context.provenance)
            self.assertEqual(row.scheduling, {"origin": "manual", "requested_installation": self.owner["installation"]})
            self.assertEqual(self.admin_fleet("pause", purpose="MAINTENANCE").status_code, 200)
            self.assertEqual(self.post(self.fleet_url, command, self.owner).status_code, 409)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE13B2_WINDOWS_ROUNDTRIP"), "opt-in Windows approved worker round trip")
    @override_settings(TALLY_SYNTHETIC_MASTER_ENABLED=False, TALLY_OUTBOUND_WRITES_ENABLED=False,
                       TALLY_INVOICE_WRITES_ENABLED=False, TALLY_LEDGER_WRITES_ENABLED=False,
                       TALLY_TEST_IMPORT_ENABLED=False, TALLY_OPTIONAL_VOUCHER_ENABLED=False)
    def test_regular_approved_xml_worker_round_trip(self):
        from pathlib import Path
        from subprocess import run
        from tempfile import TemporaryDirectory
        from django.test.testcases import LiveServerThread, _StaticFilesHandler
        from .models import TallyOutstandingSnapshot, TallySyncRequest

        self.first.refresh_from_db()
        company = str(self.first.dataset_observed_guid)
        group = self.upsert(self.group_id, "Sundry Debtors", parent_external_id="", path="Sundry Debtors", depth=0)
        records = {"ledger_groups": [group], "ledgers": []}
        approval = {
            "database": connection.settings_dict["NAME"], "connection": self.first.pk, "dataset": self.first.dataset_id,
            "agent": self.first.agent.pk, "company_guid": company,
            "workspace_revision": operating_context(self.brand.pk).provenance, "company": "Fixture",
            "endpoint": "http://127.0.0.1:18949", "epoch": self.epoch, "profile": ACTUAL_CUSTOMERS,
            "components": {key: {"count": len(rows), "digest": canonical_hash(rows)} for key, rows in records.items()},
        }
        self.assertEqual(self.queue().status_code, 201)
        project = Path(__file__).resolve().parents[3] / "tally-agent/tests/StockFlowTallyAgent.Tests/StockFlowTallyAgent.Tests.csproj"
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=approval), TemporaryDirectory(prefix="stockflow-13b2-worker-") as folder:
            recovery = self.post(self.fleet_url, {"action": "recover_actual_master", "completion": self.clear}, self.owner)
            self.assertEqual(recovery.status_code, 200, recovery.data)
            server = LiveServerThread("127.0.0.1", _StaticFilesHandler)
            server.daemon = True
            server.start()
            try:
                self.assertTrue(server.is_ready.wait(10))
                if server.error:
                    raise server.error
                fixture = Path(folder) / "fixture.json"
                fixture.write_text(json.dumps({"Backend": f"http://127.0.0.1:{server.port}",
                    "Profile": str(Path(folder) / "worker.db"), "Company": company, "Group": self.group_id,
                    "Token": self.token, "Agent": str(self.first.agent.identifier),
                    "Installation": self.owner["installation"], "InstallationKey": self.owner["secret"]}), encoding="utf-8")
                result = run(["dotnet", "test", str(project), "--no-build", "--filter",
                              "FullyQualifiedName~RegularApprovedXmlWorkerPublishesToDisposablePostgres"],
                             capture_output=True, text=True, timeout=120,
                             env={**os.environ, "STOCKFLOW_PHASE13B2_ATOMIC_WORKER_FIXTURE": str(fixture)})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                completed = TallySyncRequest.objects.get(connection=self.first, status="COMPLETED").sync_run
                self.assertEqual(completed.batches.count(), 2)
                self.assertTrue(TallyOutstandingSnapshot.objects.filter(sync_run=completed, status="SUPERSEDED").exists())
                self.assertEqual({key: row[1] for key, row in self.committed().items()}, {"ledger_groups": 0, "ledgers": 0})
                self.customer.refresh_from_db()
                self.ledger.refresh_from_db()
                self.assertEqual((self.customer.tally_ledger_id, self.customer.agent_id, self.ledger.customer_id),
                                 (self.ledger.pk, self.agent.pk, self.customer.pk))
            finally:
                server.terminate()
                server.join(15)

    @override_settings(TALLY_SYNTHETIC_MASTER_ENABLED=False, TALLY_OUTBOUND_WRITES_ENABLED=False,
                       TALLY_INVOICE_WRITES_ENABLED=False, TALLY_LEDGER_WRITES_ENABLED=False,
                       TALLY_TEST_IMPORT_ENABLED=False, TALLY_OPTIONAL_VOUCHER_ENABLED=False)
    def test_approved_customer_only_publication_is_atomic_and_cannot_release_stock(self):
        from apps.business.test_phase_one_cutover import headers
        from apps.orders.models import Order, OrderItem
        from .contention_rehearsal import commit_while_held
        from .financial_capture import FINANCIAL
        from .models import TallyOutstandingSnapshot
        from .scheduling import master_diagnostics, synchronization_status

        self.first.refresh_from_db()
        full = self.baseline()
        rows = {key: full[key] for key in ("ledger_groups", "ledgers")}
        native_id = f"{self.first.dataset_observed_guid}-0000a012"
        rows["ledgers"].append(self.upsert(native_id, "Independent buyer", group_external_id=self.child,
                                           mobile="5550001", email="fixture@example.test"))
        previous_success = self.first.last_successful_sync_at
        context = operating_context(self.brand.pk)
        approval = {
            "database": connection.settings_dict["NAME"], "connection": self.first.pk, "dataset": self.first.dataset_id,
            "agent": self.first.agent.pk, "company_guid": str(self.first.dataset_observed_guid),
            "workspace_revision": context.provenance, "company": "Isolated test company",
            "endpoint": "http://127.0.0.1:9099", "epoch": self.epoch, "profile": ACTUAL_CUSTOMERS,
            "components": {key: {"count": len(records), "digest": canonical_hash(sorted(records, key=lambda row: row["identity"]))}
                           for key, records in rows.items()},
        }
        admin = self.admin_api()
        actor = self.admin_api(self.agent.user)
        tenant = headers(self.brand)

        def stage(payload, profile):
            body, url, pages = self.envelope(self.open_request(actual=True), payload, "FULL", 0)
            body["master_capture"]["profile"] = profile
            accepted = self.send("/api/tally/sync/start/", body)
            self.assertEqual(accepted.status_code, 201, accepted.data)
            for page in pages:
                self.assertEqual(self.send(url + "/master-pages/", page).status_code, 200)
            replay = self.send(url + "/master-pages/", pages[0])
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertTrue(replay.data["duplicate"])
            return body, url

        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=approval):
            previous = self.open_request(actual=True)
            for components, profile, expected in ((rows, ACTUAL, 403), ({"ledgers": rows["ledgers"]}, ACTUAL_CUSTOMERS, 400),
                                                   (full, ACTUAL_CUSTOMERS, 400)):
                body, _, _ = self.envelope(previous, components, "FULL", 0)
                body["master_capture"]["profile"] = profile
                self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, expected)
            body, url, pages = self.envelope(previous, rows, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_CUSTOMERS
            start = self.send("/api/tally/sync/start/", body)
            self.assertEqual(start.status_code, 201, start.data)
            self.assertEqual(self.send(url + "/master-pages/", pages[0]).status_code, 200)
            requests = admin.get("/api/tally/sync-requests/", {"connection": self.first.pk}, **tenant)
            self.assertEqual(requests.status_code, 200, requests.data)
            self.assertEqual(requests.data["results"][0]["progress"], {
                "received_ledgers": 0, "total_ledgers": len(rows["ledgers"]), "status": "RUNNING",
            })
            self.assertEqual(self.send(url + "/finalize/").status_code, 400)
            self.assertFalse(TallyLedger.objects.filter(external_id=native_id).exists())
            self.assertEqual(self.committed(), {})
            self.assertEqual(self.send(url + "/master-pages/", pages[1]).status_code, 200)
            self.assertEqual(self.send(url + "/finalize/").data["status"], "COMPLETED")
            history = admin.get("/api/tally/sync-runs/", {"connection": self.first.pk}, **tenant)
            self.assertEqual(history.status_code, 200, history.data)
            self.assertEqual(history.data["results"][0]["received_ledger_count"], len(rows["ledgers"]))
            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
            buyer = Customer.objects.get(company=self.brand, tally_ledger__external_id=native_id)
            self.assertEqual((buyer.dataset_id, buyer.agent_id), (self.first.dataset_id, self.agent.pk))
            self.assertEqual((buyer.tally_ledger.mobile, buyer.tally_ledger.email), ("5550001", "fixture@example.test"))
            customer_view = admin.get(f"/api/customers/{buyer.pk}/", **tenant)
            self.assertEqual((customer_view.status_code, customer_view.data["name"]), (200, buyer.name))
            ledger_view = admin.get("/api/tally/ledgers/", {"search": buyer.name}, **tenant)
            self.assertEqual(ledger_view.status_code, 200, ledger_view.data)
            self.assertEqual([row["name"] for row in ledger_view.data["results"]], [buyer.name])
            lines = synchronization_status(self.first, master_diagnostics(self.first, None, timezone.now()))
            self.assertIn("Customers and ledgers · Verified publication", lines)
            self.assertIn("Stock and tax · Held", lines)
            self.assertIn("Financial synchronization · Held", lines)
            buyer.contact = "5550002"
            buyer.save(update_fields=["contact"])
            catalog_item = self.variant.item
            catalog_item.type = "gents"
            catalog_item.save(update_fields=["type"])
            self.stock.size = "M,L,XL"
            self.stock.save(update_fields=["size"])
            unrelated = Customer.objects.create(company=self.brand, dataset=self.a, agent=self.agent, name="Counter sale")
            order = Order.objects.create(customer=unrelated, agent=self.agent, dataset=self.a, status="PENDING")
            line = OrderItem.objects.create(order=order, item=self.variant.item, variant=self.variant,
                item_name="Fixture", item_price="25.00", size_group=self.stock.size, item_type="gents",
                quantity=1, packed_quantity=0, stock_reserved=True)
            settled = timezone.now()
            financial_run = TallySyncRun.objects.create(company=self.brand, connection=self.first,
                agent=self.first.agent, workspace_revision=context.provenance, status="COMPLETED",
                source_snapshot_at=settled, completed_at=settled)
            TallyOutstandingSnapshot.objects.create(company=self.brand, connection=self.first,
                sync_run=financial_run, snapshot_at=settled, status="COMPLETE", reconciliation={FINANCIAL: {}})

            def commercial_work():
                created = admin.post("/api/orders/", {"customer": unrelated.pk, "agent": self.agent.pk},
                                     format="json", **tenant)
                self.assertEqual(created.status_code, 201, created.data)
                draft = actor.post("/api/orders/", {"customer": unrelated.pk}, format="json", **tenant)
                self.assertEqual(draft.status_code, 201, draft.data)
                reserved = actor.post(f"/api/orders/{draft.data['id']}/add-item/", {
                    "qr_code": str(self.variant.qr_code), "size_group": self.stock.size, "quantity": 1,
                }, format="json", **tenant)
                self.assertEqual(reserved.status_code, 201, reserved.data)
                path = f"/api/orders/{order.pk}/"
                opened = actor.post(path + "start-edit/", {}, format="json", **tenant)
                self.assertEqual(opened.status_code, 200, opened.data)
                edited = actor.post(path + "save-edit/", {"notes": "Independent edit"}, format="json", **tenant)
                self.assertEqual(edited.status_code, 200, edited.data)
                return admin.patch(f"/api/orders/order-items/{line.pk}/", {"packed_quantity": 1}, format="json", **tenant)

            _, url = stage(rows, ACTUAL_CUSTOMERS)
            publication, packed = commit_while_held("customer publication and independent orders",
                lambda: self.send(url + "/finalize/"), commercial_work)
            self.assertEqual((publication.status_code, packed.status_code), (200, 200), packed.data)
            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
            self.assertEqual(Customer.objects.get(tally_ledger__external_id=native_id).pk, buyer.pk)
            self.assertEqual(set(self.committed()), {"ledger_groups", "ledgers"})
            self.assertFalse(TallyStockMaster.objects.filter(connection=self.first).exists())
            self.assertIsNone(current_master_run(self.first, context))
            self.first.refresh_from_db()
            self.assertEqual(self.first.last_successful_sync_at, previous_success)
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE=None):
                self.assertIsNone(current_master_run(self.first, context))
            self.stock.refresh_from_db()
            line.refresh_from_db()
            order.refresh_from_db()
            self.assertEqual((self.stock.stock, line.packed_quantity, order.notes), (36, 1, "Independent edit"))
            linked_order = Order.objects.create(customer=buyer, agent=self.agent, dataset=self.a, status="PENDING")
            committed = self.committed()
            retained = TallySyncRun.objects.get(pk=committed["ledgers"][0])
            receipts = list(retained.batches.values_list("payload_hash", flat=True))

        full_approval = {**approval, "profile": ACTUAL, "components": {
            key: {"count": len(records), "digest": canonical_hash(sorted(records, key=lambda row: row["identity"]))}
            for key, records in full.items()}}
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=full_approval):
            bad = deepcopy(full)
            bad["stock_masters"][0]["data"]["name"] = "Unapproved replacement"
            _, url = stage(bad, ACTUAL)
            self.assertEqual(self.send(url + "/finalize/").status_code, 400)
            self.assertEqual(self.committed(), committed)
            self.assertIsNone(current_master_run(self.first, context))
            recovery = self.send(self.fleet_url, {"action": "recover_actual_master", "completion": self.clear})
            self.assertEqual(recovery.status_code, 200, recovery.data)
            body, url = stage(full, ACTUAL)
            self.assertEqual(self.send(url + "/finalize/").status_code, 200)
            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
            self.assertEqual(set(self.committed()), set(COMPONENTS))
            self.assertEqual(current_master_run(self.first, context).sync_id, UUID(body["sync_id"]))
            self.assertEqual(list(retained.batches.values_list("payload_hash", flat=True)), receipts)
            buyer.refresh_from_db()
            linked_order.refresh_from_db()
            self.assertEqual((buyer.tally_ledger.external_id, buyer.agent_id, buyer.contact, linked_order.customer_id),
                             (native_id, self.agent.pk, "5550002", buyer.pk))
            self.assertEqual(TallyLedger.objects.filter(connection=self.first, external_id=native_id).count(), 1)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=approval):
            body, _, _ = self.envelope(self.open_request(actual=True), rows, "FULL", 0)
            body["master_capture"]["profile"] = ACTUAL_CUSTOMERS
            self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 409)
