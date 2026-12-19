from datetime import timedelta
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep, time
from unittest import mock, skipUnless
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache, caches
from django.core import signing
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agents.models import Agent, AgentItem
from apps.business.datasets import advance_workspace_revision, commercial_operation, operating_context
from apps.business.models import Brand, CommercialDataset
from apps.business.test_historical_ownership import user
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import Order

from .company_onboarding import ACTIVATE, PREPARE, active_scope
from .automatic_onboarding import CONTRACT
from .master_sync import ACTUAL_CUSTOMERS, MASTER, _hash
from .models import (TallyCompanyConnection, TallyInvoiceSyncJob, TallyLedgerGroup, TallyManagementAudit,
                     TallyFinancialCheckpoint, TallyMasterCheckpoint, TallyOutstandingSnapshot, TallySyncRequest, TallySyncRun)
from .source_reviews import REVIEW


@skipUnless("tally_authority" in settings.DATABASES, "requires a separate PostgreSQL review login")
@override_settings(TALLY_DISCOVERY_PAIRING_ENABLED=True, TALLY_ACTUAL_MASTER_BASELINE=None,
                   TALLY_PREPARED_LEDGER_BASELINE=None, TALLY_FINANCIAL_YEAR_MASTER_BASELINES=[],
                   TALLY_DURABLE_ONBOARDING_ENABLED=True, SECURE_SSL_REDIRECT=False,
                   CACHES={**settings.CACHES, "realtime": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class DurableOnboardingTests(TransactionTestCase):
    databases = {"default", "tally_authority"}
    prepared_url = "/api/tally/connector/prepared-masters/"
    fleet_url = "/api/tally/connector/fleet/"
    idle = {"provider_idle": True, "ledger": "CLEAR", "invoice": "CLEAR"}
    pin = "724605"

    def setUp(self):
        cache.clear()
        caches["realtime"].clear()
        reviewer_login = connection.ops.quote_name(settings.DATABASES["tally_authority"]["USER"])
        with connection.cursor() as cursor:
            cursor.execute("GRANT EXECUTE ON FUNCTION public.sf_tally_record_year_decision(bigint,bigint,bigint,text,jsonb)"
                           f" TO {reviewer_login}")
            cursor.execute("GRANT EXECUTE ON FUNCTION public.sf_tally_record_source_review(bigint,bigint,bigint,jsonb)"
                           f" TO {reviewer_login}")
        self.brand = Brand.objects.create(name="Onboarding test tenant")
        standalone = CommercialDataset.objects.create(brand=self.brand, name="Standalone", mode="STANDALONE")
        CommercialDataset.objects.filter(pk=standalone.pk).update(status="ACTIVE")
        advance_workspace_revision(tenant=self.brand, expected_revision=0)
        self.admin_user = user(self.brand, "onboarding-admin", "ADMIN")
        self.admin_user.set_pin(self.pin)
        self.admin_user.save(update_fields=["pin"])
        self.reviewer_user = user(self.brand, "onboarding-reviewer", "ADMIN")
        self.reviewer_user.is_staff = self.reviewer_user.is_superuser = True
        self.reviewer_user.save(update_fields=["is_staff", "is_superuser"])
        self.admin = self.client_for(self.admin_user)
        self.reviewer = self.client_for(self.reviewer_user)
        self.device = str(uuid4())

    @staticmethod
    def client_for(actor):
        client = APIClient()
        client.force_authenticate(actor)
        return client

    def post(self, client, url, **data):
        return client.post(url, data, format="json", **headers(self.brand))

    def enroll(self, name, identity=None):
        identity = identity or str(uuid4())
        issued = self.post(self.admin, "/api/tally/device-pairing/", action="prepare_company",
                           company_guid=identity, device=self.device)
        self.assertEqual(issued.status_code, 201, issued.data)
        connector = APIClient()
        enrolled = connector.post("/api/tally/connector/device-pairing/", {
            "code": issued.data["code"], "device": self.device, "observed_guid": identity,
            "observed_company": name, "payload_sha256": "a" * 64,
        }, format="json")
        self.assertEqual(enrolled.status_code, 201, enrolled.data)
        connector.credentials(HTTP_AUTHORIZATION=f"Bearer {enrolled.data['token']}",
            HTTP_X_TALLY_INSTALLATION=enrolled.data["installation"], HTTP_X_TALLY_INSTALLATION_KEY=enrolled.data["secret"])
        company = TallyCompanyConnection.objects.get(company=self.brand, external_id=identity)
        group, ledger = str(uuid4()), str(uuid4())
        rows = {
            "ledger_groups": [{"identity": group, "marker": 0, "operation": "UPSERT",
                               "data": {"external_id": group, "name": "Sundry Debtors"}}],
            "ledgers": [{"identity": ledger, "marker": 0, "operation": "UPSERT",
                         "data": {"external_id": ledger, "name": f"{name} Buyer", "group_external_id": group}}],
        }
        manifest = {
            "company_guid": identity, "epoch": str(uuid4()), "profile": ACTUAL_CUSTOMERS,
            "endpoint": "http://127.0.0.1:9000", "data_directory": f"C:\\Isolated\\{name}",
            "provider_version": "7.1.0.29327", "provider_edition": "Fixture",
            "evidence_digest": "b" * 64,
            "components": {k: {"count": len(v), "digest": _hash(v)} for k, v in rows.items()},
        }
        return company, connector, manifest, rows

    def test_enrolled_admin_authorizes_first_master_capture(self):
        from .automatic_onboarding import STATISTICS
        from .master_sync import COMPONENTS
        from .scheduling import configured_intervals, master_diagnostics, synchronization_status

        password = str(uuid4())
        self.admin_user.set_password(password)
        self.admin_user.save(update_fields=["password"])
        self.admin = APIClient()
        session = self.admin.post("/api/auth/login/", {"email": self.admin_user.email, "password": password}, format="json")
        self.assertEqual(session.status_code, 200)
        self.admin.credentials(HTTP_AUTHORIZATION=f"Bearer {session.data['access']}")
        actual_file = os.environ.get("STOCKFLOW_INSTALLED_MASTER_WIRE")
        installed = json.loads(Path(actual_file).read_text(encoding="utf-8")) if actual_file else None
        company, connector, manifest, rows = self.enroll(
            installed["company"] if installed else "First connected books",
            installed["company_guid"] if installed else None,
        )
        if not installed:
            group, ledger, voucher_type = (f"{company.dataset_observed_guid}-{suffix:08x}" for suffix in (1, 2, 16))
            rows = {component: [{"identity": identity, "marker": 0, "operation": "UPSERT",
                                  "data": {"external_id": identity, **data}}]
                    for component, identity, data in (
                        ("ledger_groups", group, {"name": "Sundry Debtors"}),
                        ("ledgers", ledger, {"name": "Fixture buyer", "group_external_id": group}),
                        ("voucher_types", voucher_type, {"name": "Journal", "guid": voucher_type}),
                    )}
        self.assertEqual(self.post(connector, self.prepared_url, action="claim").status_code, 403)
        self.assertEqual(self.post(self.admin, self.url(company, "onboarding/"), action="request").status_code, 204)
        challenge = self.post(connector, self.prepared_url, action="claim").data["initial_probe"]["challenge"]
        window = str(uuid4())
        pages = installed["pages"] if installed else [
            {"window": window, "component": name, "page": 0, "lower": 0, "upper": 0,
             "terminal": True, "records": rows.get(name, [])} for name in COMPONENTS
        ]
        proof = installed["evidence"] if installed else {
            "statistics": {label: len(rows.get(name, [])) for name, label in STATISTICS.items()},
            "components": {name: {"count": len(part), "digest": _hash(part),
                                  "census_sha256": _hash([row["identity"] for row in part])}
                           for name in COMPONENTS for part in (rows.get(name, []),)},
            "tax_units": 0,
        }
        runtime = installed or manifest
        packet = {key: runtime[key] for key in ("endpoint", "data_directory", "provider_version")}
        packet.update(challenge=challenge, proof=proof, observed_at=timezone.now().isoformat(), provider_edition="TallyPrime")
        invalid = {**proof, "statistics": {**proof["statistics"], "Ledgers": proof["statistics"]["Ledgers"] + 1}}
        self.assertEqual(self.post(connector, self.prepared_url, action="initial_evidence",
                                   **{**packet, "proof": invalid}).status_code, 400)
        result = self.post(connector, self.prepared_url, action="initial_evidence", **packet)
        self.assertEqual(result.status_code, 200, result.data)
        claim = self.post(connector, self.prepared_url, action="claim")
        self.assertEqual(claim.status_code, 200, claim.data)
        lease = {key: claim.data[key] for key in ("request", "claim")}
        for page in pages:
            receipt = self.post(connector, self.prepared_url, action="page", **lease, page=page)
            self.assertEqual(receipt.status_code, 200, receipt.data)
        self.assertEqual(self.post(connector, self.prepared_url, action="page", **lease, page=pages[-1]).status_code, 200)
        finished = self.post(connector, self.prepared_url, action="finish", **lease)
        self.assertEqual(finished.status_code, 200, finished.data)
        state = self.post(connector, self.prepared_url, action="status")
        self.assertEqual(state.status_code, 200, state.data)
        self.assertTrue(state.data["active"])
        self.assertEqual(TallyMasterCheckpoint.objects.filter(connection=company).count(), 7)
        self.assertTrue(TallySyncRequest.objects.filter(connection=company, status="QUEUED").exists())
        self.assertEqual(configured_intervals(operating_context(self.brand.pk))["master"], 1800)
        company.refresh_from_db()
        diagnostics = master_diagnostics(company, 1800, timezone.now())
        self.assertIn("Vouchers and ledger balances · Initial financial synchronization pending",
                      synchronization_status(company, diagnostics))
        additional, _, _, _ = self.enroll("Additional connected books")
        self.assertEqual(operating_context(self.brand.pk).dataset_id, company.dataset_id)
        self.assertEqual(additional.dataset.status, "PREPARING")
        opened = self.post(connector, self.fleet_url, action="open")
        self.assertEqual(opened.status_code, 200, opened.data)
        window_headers = {"HTTP_X_TALLY_PROVIDER_WINDOW": opened.data["window"]}
        claimed = connector.get("/api/tally/connector/sync-requests/?supports_master_schedule=true",
                                **window_headers, **headers(self.brand))
        self.assertEqual(claimed.status_code, 200, claimed.data)
        request = claimed.data["request"]
        window_headers["HTTP_X_TALLY_WORK_LEASE"] = request["lease"]

        def active_post(path, body):
            return connector.post(path, body, format="json", **window_headers, **headers(self.brand))

        admission = active_post(self.fleet_url, {"action": "start_master", "request": request["id"],
            "actual_master": True, "routine_finance_connected": True, "routine_finance_initial": True,
            "routine_finance_initial_paged": True})
        self.assertEqual(admission.status_code, 200, admission.data)
        self.assertTrue(admission.data["actual_master"]["routine_finance_initial"])
        previous = active_post("/api/tally/sync/master-checkpoints/", {"sync_request_id": request["id"]}).data
        parts, window = {}, str(uuid4())
        pages = [{**page, "window": window} for page in pages]
        for name, part in proof["components"].items():
            subset = [page for page in pages if page["component"] == name]
            parts[name] = {"strategy": "FULL", "previous": previous.get(name, {}).get("publication"),
                           "lower": 0, "upper": 0, "pages": len(subset), "records": part["count"], "digest": _hash(subset)}
        sync_id = str(uuid4())
        started = active_post("/api/tally/sync/start/", {"sync_id": sync_id, "sync_request_id": request["id"],
            "tally_company_identifier": str(company.dataset_observed_guid), "source_snapshot_at": timezone.now().isoformat(),
            "expected_batches": len(pages), "total_ledger_count": 0,
            "master_capture": {"company_guid": str(company.dataset_observed_guid), "epoch": claim.data["epoch"],
                               "profile": claim.data["profile"], "window": window, "components": parts, "provider_census": proof}})
        self.assertEqual(started.status_code, 201, started.data)
        for page in pages:
            stage = active_post(f"/api/tally/sync/{sync_id}/master-pages/", page)
            self.assertEqual(stage.status_code, 200, stage.data)
        final = active_post(f"/api/tally/sync/{sync_id}/finalize/", {})
        self.assertEqual(final.status_code, 200, final.data)
        prepared = active_post(self.fleet_url, {"action": "routine_finance_prepare"})
        self.assertEqual(prepared.status_code, 200, prepared.data)
        self.assertTrue(prepared.data["basis"]["InitialPaged"])
        if finance_file := os.environ.get("STOCKFLOW_INSTALLED_FINANCE_WIRE"):
            financial = json.loads(Path(finance_file).read_text(encoding="utf-8"))
            self.publish_installed_first_finance(company, prepared.data, financial, active_post)
            closed = active_post(self.fleet_url, {"action": "close", "window": opened.data["window"],
                                                 "completion": self.idle})
            self.assertEqual(closed.status_code, 200, closed.data)
            schedule = self.admin.patch(f"/api/tally/connections/{company.pk}/schedule/", {"intervals": {"master": 900}},
                                        format="json", **headers(self.brand))
            self.assertEqual(schedule.status_code, 200, schedule.data)
            completed = TallySyncRequest.objects.get(pk=request["id"]).completed_at
            next_window = self.post(connector, self.fleet_url, action="open")
            self.assertEqual(next_window.status_code, 200, next_window.data)
            request_url = "/api/tally/connector/sync-requests/?supports_master_schedule=true"
            next_headers = {**headers(self.brand), "HTTP_X_TALLY_PROVIDER_WINDOW": next_window.data["window"]}
            with mock.patch("apps.tally.views.timezone.now", return_value=completed + timedelta(seconds=899)):
                waiting = connector.get(request_url, **next_headers)
                self.assertEqual(waiting.status_code, 200, waiting.data)
                self.assertIsNone(waiting.data["request"])
            with mock.patch("apps.tally.views.timezone.now", return_value=completed + timedelta(seconds=900)):
                due = connector.get(request_url, **next_headers)
                self.assertEqual(due.status_code, 200, due.data)
                self.assertIsNotNone(due.data["request"])
                self.assertEqual(TallySyncRequest.objects.get(pk=due.data["request"]["id"]).scheduling["origin"], "scheduled")
                concurrent = connector.get(request_url, **next_headers)
                self.assertEqual(concurrent.status_code, 200, concurrent.data)
                self.assertIsNone(concurrent.data["request"])

    def publish_installed_first_finance(self, company, work, financial, post):
        self.assertFalse(TallyFinancialCheckpoint.objects.filter(connection=company).exists())
        self.assertEqual(financial["company_guid"], str(company.dataset_observed_guid))
        vouchers, ledgers = financial["voucher_pages"], financial["ledger_pages"]
        fields = ("voucher_guid", "master_id", "alter_id", "voucher_date", "voucher_type", "state")
        census = _hash(sorted([row[key] for key in fields] for page in vouchers for row in page))
        envelope = {"authority": work["authority"], "connection": work["connection"],
                    "request": work["intent"]["request"], "nonce": work["intent"]["nonce"],
                    "voucher_types": work["basis"]["VoucherTypes"], "observation": {
                        "Company": work["basis"]["Company"], "Epoch": work["basis"]["Epoch"],
                        "Publication": work["basis"]["Publication"], "ObservedAt": timezone.now().isoformat(),
                        "From": financial["from"], "To": financial["to"], "Currency": financial["currency"],
                        "CensusSha256": census, "ReferenceSha256": _hash(financial),
                        "VoucherCount": sum(map(len, vouchers)), "LedgerCount": sum(map(len, ledgers)),
                        "VoucherBatches": len(vouchers), "LedgerBatches": len(ledgers),
                        "VoucherDigests": list(map(_hash, vouchers)), "LedgerDigests": list(map(_hash, ledgers)),
                    }}
        submitted = post(self.fleet_url, {"action": "routine_finance_submit", "envelope": envelope})
        self.assertEqual(submitted.status_code, 200, submitted.data)
        plan = post(self.fleet_url, {"action": "routine_finance_ready"}).data["plan"]["start"]
        begun = post("/api/tally/sync/start/", {**plan, "routine_finance": True})
        self.assertEqual(begun.status_code, 201, begun.data)
        url = f"/api/tally/sync/{plan['sync_id']}/"
        for resource, field, pages in (("vouchers", "vouchers", vouchers), ("ledgers", "rows", ledgers)):
            for index, page in enumerate(pages):
                body = {"batch_index": index, "company_guid": financial["company_guid"], "envelope_sha256": census, field: page}
                receipt = post(url + resource + "/", body)
                if receipt.status_code == 429:
                    sleep(min(int(receipt["Retry-After"]), 60))
                    receipt = post(url + resource + "/", body)
                self.assertEqual(receipt.status_code, 200, receipt.data)
        finalized = post(url + "finalize/", {})
        self.assertEqual(finalized.status_code, 200, finalized.data)
        checkpoint = TallyFinancialCheckpoint.objects.get(connection=company)
        expected = {row["voucher_guid"]: row for page in vouchers for row in page}
        persisted = dict(checkpoint.publication.voucher_versions.values_list("external_id", "evidence"))
        self.assertEqual(checkpoint.record_count, len(expected))
        self.assertEqual(set(persisted), set(expected))
        for guid, row in persisted.items():
            self.assertEqual(row["state"], expected[guid]["state"])
            self.assertEqual(len(row["postings"]), len(expected[guid]["postings"]))
            self.assertEqual(sum(len(posting["allocations"]) for posting in row["postings"]),
                             sum(len(posting["allocations"]) for posting in expected[guid]["postings"]))
            if row["state"] in ("OPTIONAL", "CANCELLED"):
                self.assertFalse(row["postings"])
        self.assertEqual(checkpoint.publication.snapshot.customer_outstandings.count(), sum(map(len, ledgers)))
        from .scheduling import component_diagnostics, master_diagnostics

        context = operating_context(self.brand.pk)
        diagnostics = component_diagnostics(company, context, master_diagnostics(company, 900, timezone.now()))
        self.assertEqual(diagnostics["ledger_balance"]["records"], sum(map(len, ledgers)))
        self.assertEqual(diagnostics["outstanding"]["state"], "UNAVAILABLE")
        replay = post(url + "finalize/", {})
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(TallyFinancialCheckpoint.objects.get(connection=company).publication_id, checkpoint.publication_id)

    @staticmethod
    def url(company, ending=""):
        return f"/api/tally/workspaces/{company.dataset_id}/{ending}"

    def approve(self, company, manifest, rows, connector, *, activate=True):
        review = self.url(company, "onboarding/")
        self.assertEqual(self.post(self.admin, review, action="request").status_code, 204)
        self.assertEqual(self.post(self.admin, review, action="prepare", **manifest).status_code, 403)
        self.assertEqual(self.post(self.reviewer, review, action="prepare",
                                  **{**manifest, "company_guid": str(uuid4())}).status_code, 400)
        result = self.post(self.reviewer, review, action="prepare", **manifest)
        self.assertEqual(result.status_code, 204, result.data)
        self.publish_prepared(company, rows, connector)
        if activate:
            approval = self.post(self.reviewer, review, action="activate")
            self.assertEqual(approval.status_code, 204, approval.data)

    def publish_prepared(self, company, rows, connector):
        self.assertTrue(self.post(connector, self.prepared_url, action="status").data["initial_automatic"])
        claim = self.post(connector, self.prepared_url, action="claim")
        self.assertEqual(claim.status_code, 200, claim.data)
        proof = {key: claim.data[key] for key in ("request", "claim")}
        window = str(uuid4())
        for component, records in rows.items():
            result = self.post(connector, self.prepared_url, action="page", **proof, page={
                "window": window, "component": component, "page": 0, "lower": 0, "upper": 0,
                "terminal": True, "records": records,
            })
            self.assertEqual(result.status_code, 200, result.data)
        result = self.post(connector, self.prepared_url, action="finish", **proof)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertIsNone(self.post(connector, self.prepared_url, action="claim").data["request"])
        self.assertFalse(Customer.objects.filter(dataset_id=company.dataset_id).exists())

    @override_settings(TALLY_SYNTHETIC_LIFECYCLE_ENABLED=True)
    def test_signed_synthetic_onboarding_approves_and_synchronizes_without_manual_review(self):
        technical, connector, manifest, rows = self.enroll("Synthetic books")
        from .company_onboarding import installation

        state, owner = installation(technical)
        secret = "independent-synthetic-reference-fixture-key"
        scope = {**manifest, "contract": CONTRACT, "brand": self.brand.pk, "company": technical.name,
                 "installation": owner, "credential": state.scope["credential"], "provider_edition": "Synthetic",
                 "revision": state.workspace_revision}
        with TemporaryDirectory() as directory, override_settings(TALLY_SYNTHETIC_ONBOARDING={
            "contract": CONTRACT, "provider_version": manifest["provider_version"], "reviewer": self.reviewer_user.pk,
            "reference_directory": directory, "reference_key": secret,
        }):
            status_url = self.url(technical, "onboarding/")
            self.assertTrue(self.admin.get(status_url).data["automatic_pending"])
            path = Path(directory) / f"{technical.dataset_observed_guid}.signed"
            path.write_text(signing.dumps(scope, key="invalid-signature", salt=CONTRACT), encoding="ascii")
            self.assertEqual(self.post(connector, self.prepared_url, action="claim").status_code, 403)
            path.write_text(signing.dumps({**scope, "revision": scope["revision"] + 1}, key=secret, salt=CONTRACT),
                            encoding="ascii")
            self.assertEqual(self.post(connector, self.prepared_url, action="claim").status_code, 403)
            self.assertFalse(TallyManagementAudit.objects.filter(connection=technical, action=PREPARE).exists())
            path.write_text(signing.dumps(scope, key=secret, salt=CONTRACT), encoding="ascii")
            with mock.patch.dict(os.environ, {"STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY": ""}):
                self.assertFalse(self.admin.get(status_url).data["automatic_pending"])
                self.assertEqual(self.post(connector, self.prepared_url, action="claim").status_code, 403)
            claim = self.post(connector, self.prepared_url, action="claim")
            self.assertEqual(claim.status_code, 200, claim.data)
            status = self.admin.get(status_url).data
            self.assertFalse(status["automatic_pending"])
            self.assertEqual(status["initial_sync"]["status"], "CLAIMED")
            self.assertEqual(self.post(connector, self.prepared_url, action="claim").data["request"], None)
            self.assertFalse(TallyManagementAudit.objects.filter(connection=technical, action=ACTIVATE).exists())
            first_request = claim.data["request"]
            TallySyncRequest.objects.filter(pk=first_request).update(claim_expires_at=timezone.now() - timedelta(seconds=1))
            self.assertIsNone(self.post(connector, self.prepared_url, action="claim").data["request"])
            claim = self.post(connector, self.prepared_url, action="claim")
            self.assertEqual(claim.status_code, 200, claim.data)
            self.assertNotEqual(first_request, claim.data["request"])
            self.assertEqual(TallySyncRequest.objects.get(pk=first_request).status, "FAILED")
            proof = {key: claim.data[key] for key in ("request", "claim")}
            window = str(uuid4())
            for component, records in rows.items():
                page = {"window": window, "component": component, "page": 0, "lower": 0, "upper": 0,
                        "terminal": True, "records": records}
                self.assertEqual(self.post(connector, self.prepared_url, action="page", **proof, page=page).status_code, 200)
                self.assertEqual(self.post(connector, self.prepared_url, action="page", **proof, page=page).status_code, 200)
            self.assertEqual(self.post(connector, self.prepared_url, action="finish", **proof).status_code, 200)
            self.assertTrue(self.post(connector, self.prepared_url, action="status").data["automatic"])
            self.assertIsNone(self.post(connector, self.prepared_url, action="claim").data["request"])
            self.assertEqual(TallySyncRequest.objects.filter(connection=technical).count(), 2)
            self.assertTrue(self.admin.get(self.url(technical, "onboarding/")).data["activation_approved"])
            self.assertFalse(Customer.objects.filter(dataset_id=technical.dataset_id).exists())
            before_switch = headers(self.brand)
            self.switch(technical)
            self.assertEqual(Customer.objects.filter(dataset_id=technical.dataset_id).count(), 1)
            for path in ("/api/tally/connections/", "/api/tally/stock-masters/", "/api/tally/stock-masters/?catalog=true"):
                self.assertEqual(self.admin.get(path, **before_switch).status_code, 409)
                self.assertEqual(self.admin.get(path, **headers(self.brand)).status_code, 200)
            self.assertEqual(self.post(connector, self.fleet_url, action="claim_optional_invoice").data, {"claim": None})

    def switch(self, company, outgoing=None, *, check_pin=False):
        path = self.url(company)
        if outgoing:
            opened = self.post(outgoing, self.fleet_url, action="open")
            self.assertEqual(opened.status_code, 200, opened.data)
            pause = self.post(self.admin, path, action="pause_for_switch")
            self.assertEqual(pause.status_code, 200, pause.data)
            self.assertEqual(self.post(outgoing, self.fleet_url, action="ack", pause=pause.data["pause"],
                                       completion=self.idle).status_code, 409)
            self.assertNotIn("confirmation", self.admin.get(path).data)
            self.assertEqual(self.post(outgoing, self.fleet_url, action="close", window=opened.data["window"],
                                       completion=self.idle).status_code, 200)
            ack = self.post(outgoing, self.fleet_url, action="ack", pause=pause.data["pause"], completion=self.idle)
            self.assertEqual(ack.data["state"], "DRAINED", ack.data)
        preview = self.admin.get(path)
        self.assertEqual(preview.data["blockers"], [], preview.data)
        body = {"archive_current": True, "confirmation": preview.data["confirmation"]}
        workspace = headers(self.brand)
        if check_pin:
            self.assertTrue(preview.data["pin_required"])
            self.assertEqual(self.post(self.admin, path, **body).status_code, 403)
            self.assertEqual(self.post(self.admin, path, **body, pin="000000").status_code, 403)
            self.assertEqual(self.post(self.reviewer, path, **body, pin=self.pin).status_code, 400)
            with mock.patch("django.core.signing.time", mock.Mock(time=lambda: time() + 121)):
                self.assertEqual(self.post(self.admin, path, **body, pin=self.pin).status_code, 400)
            self.assertFalse(TallyManagementAudit.objects.filter(connection=company, action=ACTIVATE,
                details__has_key="pin_preview_sha256").exists())
            for _ in range(3):
                self.assertEqual(self.post(self.admin, path, **body, pin="000000").status_code, 403)
            self.assertEqual(self.post(self.admin, path, **body, pin=self.pin).status_code, 429)
            self.assertEqual(operating_context(self.brand.pk).dataset_id, preview.data["current"]["id"])
            with mock.patch("django.core.cache.backends.locmem.time", mock.Mock(time=lambda: time() + 301)):
                body["confirmation"] = self.admin.get(path).data["confirmation"]
                result = self.post(self.admin, path, **body, pin=self.pin)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(self.admin.post(path, {**body, "pin": self.pin}, format="json", **workspace).status_code, 409)
            return
        if preview.data.get("pin_required"):
            body["pin"] = self.pin
        result = self.post(self.admin, path, **body)
        self.assertEqual(result.status_code, 200, result.data)

    def switch_with_connected_sessions(self, company, outgoing, observers, *, check_pin=False):
        from asyncio import timeout
        from asgiref.sync import async_to_sync, sync_to_async
        from channels.testing import WebsocketCommunicator
        from apps.sync.tickets import issue_ticket
        from config.asgi import application

        previous = operating_context(self.brand.pk).event_scope

        async def connect(actor):
            ticket = await sync_to_async(issue_ticket)(actor)
            socket = WebsocketCommunicator(application, f"/ws/v1/sync/?mode=hint&ticket={ticket}")
            self.assertTrue((await socket.connect())[0])
            event = await socket.receive_json_from()
            self.assertEqual(event["type"], "sync.ready")
            return socket, event

        async def verify():
            peers = []
            try:
                for actor in observers:
                    socket, state = await connect(actor)
                    peers.append(socket)
                    self.assertEqual(state["workspace"], previous)
                await sync_to_async(self.switch)(company, outgoing, check_pin=check_pin)
                current = await sync_to_async(operating_context)(self.brand.pk)
                for socket, actor in zip(peers, observers):
                    async with timeout(5):
                        signal = await socket.receive_output(timeout=5)
                        while signal["type"] != "websocket.close":
                            signal = await socket.receive_output(timeout=5)
                    self.assertEqual(signal["code"], 4408)
                    recovered, state = await connect(actor)
                    await recovered.disconnect()
                    self.assertEqual(state["workspace"], current.event_scope)
                    self.assertEqual(state["company_id"], self.brand.pk)
            finally:
                for socket in peers:
                    await socket.disconnect()

        async_to_sync(verify)()

    @override_settings(SYNC_REALTIME_ENABLED=True,
                       CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
    def test_first_company_handoff_return_and_revocation_use_durable_decisions(self):
        item = Item.objects.create(brand=self.brand, name="Shared item", price="25.00", type="gents")
        variant = ItemVariant.objects.create(item=item, image="fixture/image.jpg")
        stock = ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=37)
        agent = Agent.objects.create(user=user(self.brand, "onboarding-agent", "AGENT"))
        AgentItem.objects.create(agent=agent, variant=variant)
        first, first_connector, manifest, rows = self.enroll("Company A")
        first_manifest = manifest
        self.approve(first, manifest, rows, first_connector)
        with self.assertRaises(IntegrityError), transaction.atomic():
            record = TallyManagementAudit.objects.get(connection=first, action=ACTIVATE)
            TallyManagementAudit.objects.create(company=self.brand, connection=first, action=ACTIVATE,
                                               actor_id=record.actor_id, details=record.details)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyManagementAudit.objects.filter(connection=first, action=PREPARE).update(details={})
        self.switch(first)
        first_scope = active_scope(first)
        self.assertEqual(first_scope["workspace_revision"], operating_context(self.brand.pk).revision)
        published_at = timezone.now()
        first_master = TallySyncRun.objects.create(company=self.brand, connection=first, agent=first.agent,
            workspace_revision=first_scope["workspace_revision"], status="COMPLETED", completed_at=published_at,
            source_snapshot_at=published_at)
        TallyOutstandingSnapshot.objects.create(company=self.brand, connection=first, sync_run=first_master,
            snapshot_at=published_at, status="SUPERSEDED", reconciliation={MASTER: {
                "source": {"epoch": first_scope["epoch"], "company_guid": first_scope["company_guid"]},
                "reference_digest": _hash(first_scope["components"]),
            }})
        self.assertEqual(self.post(first_connector, self.fleet_url, action="claim_optional_invoice").data, {"claim": None})
        prior_customer = Customer.objects.get(dataset_id=first.dataset_id)
        prior_group = TallyLedgerGroup.objects.get(connection=first)
        self.assertEqual(self.post(self.admin, "/api/tally/assignments/", group=prior_group.pk, agent=agent.pk).status_code, 201)
        agent_api = self.client_for(agent.user)
        prior = self.post(agent_api, "/api/orders/", customer=prior_customer.pk)
        self.assertEqual(prior.status_code, 201, prior.data)
        prior_order_url = f"/api/orders/{prior.data['id']}/"
        reserved = self.post(agent_api, prior_order_url + "add-item/", qr_code=str(variant.qr_code),
                             size_group="M,L,XL", quantity=2)
        self.assertEqual(reserved.status_code, 201, reserved.data)
        self.assertEqual(self.post(agent_api, prior_order_url + "place-order/").status_code, 200)
        second, second_connector, manifest, rows = self.enroll("Company B")
        self.approve(second, manifest, rows, second_connector, activate=False)
        self.assertIsNone(active_scope(second))
        unrelated, _, _, _ = self.enroll("Unrelated standby company")
        pending = TallySyncRequest.objects.create(company=self.brand, connection=unrelated,
            workspace_revision=operating_context(self.brand.pk).provenance, requested_by=self.admin_user)

        def read_preview():
            try:
                return self.client_for(self.admin_user).get(self.url(second))
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with commercial_operation(self.brand.pk, lane="orders"):
                live_preview = executor.submit(read_preview).result(timeout=10)
        self.assertEqual(live_preview.status_code, 200, live_preview.data)
        self.assertEqual(live_preview.data["pending_sync"], 0)
        second_admin = user(self.brand, "second-switch-admin", "ADMIN")
        peers = [self.admin_user, self.admin_user, second_admin, agent.user]
        self.switch_with_connected_sessions(second, first_connector, peers, check_pin=True)
        pending.refresh_from_db()
        self.assertEqual(pending.status, "QUEUED")
        self.assertEqual(self.admin.get(prior_order_url).status_code, 404)
        stock.refresh_from_db()
        self.assertEqual(stock.stock, 35)
        customer = Customer.objects.get(dataset_id=second.dataset_id)
        group = TallyLedgerGroup.objects.get(connection=second)
        result = self.post(self.admin, "/api/tally/assignments/", group=group.pk, agent=agent.pk)
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual([row["id"] for row in agent_api.get("/api/customers/").data["results"]], [customer.pk])
        order = self.post(agent_api, "/api/orders/", customer=customer.pk)
        self.assertEqual(order.status_code, 201, order.data)
        order_id = order.data["id"]
        order_url = f"/api/orders/{order_id}/"
        reserved = self.post(agent_api, order_url + "add-item/", qr_code=str(variant.qr_code),
                             size_group="M,L,XL", quantity=1)
        self.assertEqual(reserved.status_code, 201, reserved.data)
        placed = self.post(agent_api, order_url + "place-order/")
        self.assertEqual(placed.status_code, 200, placed.data)
        self.assertEqual(self.admin.get(order_url).status_code, 200)
        line = Order.objects.get(pk=order_id).items.get()
        packed = self.admin.patch(f"/api/orders/order-items/{line.pk}/", {"packed_quantity": 3},
                                  format="json", **headers(self.brand))
        self.assertEqual(packed.status_code, 200, packed.data)
        dispatched = self.post(self.admin, order_url + "dispatch/", stockflow_only=True)
        self.assertEqual(dispatched.status_code, 200, dispatched.data)
        self.assertFalse(TallyInvoiceSyncJob.objects.filter(connection=second).exists())
        review = self.url(first, "onboarding/")
        self.switch_with_connected_sessions(first, second_connector, peers)
        returned = TallyManagementAudit.objects.filter(connection=first, action="MOBILE_WORKSPACE_SWITCHED").latest("pk")
        self.assertEqual(returned.details["proof"]["run"], first_master.pk)
        self.assertEqual(self.admin.get(order_url).status_code, 404)
        self.assertEqual(self.admin.get(prior_order_url).status_code, 200)
        self.assertTrue(Order.objects.get(pk=prior.data["id"]).items.get().stock_reserved)
        self.assertEqual(Order.objects.get(pk=order_id).dataset_id, second.dataset_id)
        path = "/api/tally/outstanding/summary/"
        query = {"report": "archive", "company": self.brand.pk, "part": "orders",
                 "dataset": second.dataset_id, "connection": second.pk}
        history = self.admin.get(path, query, **headers(self.brand))
        self.assertEqual(history.status_code, 200, history.data)
        self.assertTrue(history.data["read_only"])
        self.assertIn(order_id, {row["id"] for row in history.data["results"]})
        self.assertEqual(self.admin.get(path, {**query, "dataset": first.dataset_id}, **headers(self.brand)).status_code, 404)
        self.assertEqual(agent_api.get(path, query, **headers(self.brand)).status_code, 403)
        self.assertEqual(operating_context(self.brand.pk).dataset_id, first.dataset_id)
        stock.refresh_from_db()
        self.assertEqual(stock.stock, 34)
        window = self.post(first_connector, self.fleet_url, action="open")
        self.assertEqual(window.status_code, 200, window.data)
        recovery = self.post(first_connector, self.fleet_url, action="status").data["unassigned_provider_window"]
        self.assertEqual(recovery["window"], window.data["window"])
        self.assertEqual(recovery["data_directory"], active_scope(first)["manual_customer_refresh"]["data_directory"])
        provider = first_connector.post(self.fleet_url, {"action": "actual_master_scope"}, format="json",
            HTTP_X_TALLY_PROVIDER_WINDOW=window.data["window"], **headers(self.brand))
        self.assertEqual(provider.status_code, 200, provider.data)
        self.assertEqual(provider.data["company_guid"], first.external_id)
        queued = self.post(self.admin, "/api/tally/sync-requests/", connection=first.pk)
        self.assertEqual(queued.status_code, 201, queued.data)
        self.assertEqual(self.post(self.reviewer, review, action="revoke").status_code, 204)
        self.assertIsNone(active_scope(first))
        self.assertNotIn("unassigned_provider_window", self.post(first_connector, self.fleet_url, action="status").data)
        self.assertEqual(self.post(self.admin, "/api/tally/sync-requests/", connection=first.pk).status_code, 403)
        self.assertEqual(self.post(first_connector, self.fleet_url, action="open").status_code, 403)
        closed = self.post(first_connector, self.fleet_url, action="close", window=window.data["window"],
                           completion=self.idle)
        self.assertEqual(closed.status_code, 200, closed.data)
        self.assertEqual(self.post(first_connector, self.fleet_url, action="status").status_code, 200)
        revision = operating_context(self.brand.pk).revision
        self.assertEqual(self.post(self.admin, review, action="request").status_code, 204)
        self.assertEqual(self.post(self.reviewer, review, action="prepare", **first_manifest).status_code, 204)
        self.assertEqual(self.post(self.reviewer, review, action="activate").status_code, 204)
        self.assertTrue(active_scope(first)["onboarding_adopted"])
        self.assertEqual(operating_context(self.brand.pk).revision, revision)

    def test_one_financial_authorization_publishes_two_signed_deltas_through_the_master_window(self):
        import json
        from copy import deepcopy

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from . import actual_financial as finance, routine_financial
        from .financial_baseline_review import ACTION, ROUTINE, routine_authority, routine_scope
        from .models import TallyFinancialCheckpoint, TallyLedger, TallyOutstandingSnapshot, TallySyncRun, TallyVoucherType
        from .scheduling import master_diagnostics, synchronization_status
        from .serializers import ActualVoucherBatchInput, SyncStartSerializer
        from .voucher_history import _json

        reviewer_login = connection.ops.quote_name(settings.DATABASES["tally_authority"]["USER"])
        with connection.cursor() as cursor:
            cursor.execute("GRANT EXECUTE ON FUNCTION public.sf_tally_record_financial_baseline(bigint,bigint,bigint,jsonb)"
                           f" TO {reviewer_login}")
        company, connector, manifest, master_rows = self.enroll("Routine ledger")
        self.approve(company, manifest, master_rows, connector)
        self.switch(company)
        company.refresh_from_db()
        scope = active_scope(company)
        revision, identity = scope["workspace_revision"], scope["company_guid"]
        review_url = self.url(company, "onboarding/")
        key = Ed25519PrivateKey.generate()
        pub = key.public_key().public_bytes_raw().hex()
        challenge = self.post(connector, self.fleet_url, action="routine_finance_registration")
        self.assertEqual(challenge.status_code, 200, challenge.data)
        proof = {"public_key": pub, "signature": key.sign(routine_financial.signature_message(challenge.data["statement"])).hex()}
        rejected = self.post(connector, self.fleet_url, action="routine_finance_register", **{**proof, "signature": "0" * 128})
        self.assertEqual(rejected.status_code, 403, rejected.data)
        registered = self.post(connector, self.fleet_url, action="routine_finance_register", **proof)
        self.assertEqual(registered.status_code, 200, registered.data)
        self.assertIsNone(routine_authority(company, scope))
        qualification = {"scope": routine_scope(scope), "epoch": scope["epoch"],
                         "verifier_public_key": pub, "qualification_sha256": "b" * 64}
        with self.settings(TALLY_QUALIFIED_FINANCIAL_VERIFIERS=[qualification]):
            connected = routine_authority(company, scope)
            self.assertEqual(connected.pk, scope["onboarding_decision"])
            self.assertEqual(connected.details["authorization"], "company_connection")
            self.assertIsNone(routine_authority(company, {**scope, "epoch": str(uuid4())}))
            self.assertIsNone(routine_authority(company, {**scope, "workspace_revision": revision + 1}))
            status = synchronization_status(company, master_diagnostics(company, None, timezone.now()))
            self.assertIn("Vouchers and affected ledger balances · Awaiting verified financial baseline", status)
        with self.settings(TALLY_QUALIFIED_FINANCIAL_VERIFIERS=[{**qualification, "verifier_public_key": "0" * 64}]):
            self.assertIsNone(routine_authority(company, scope))
        evidence = {"decision": "authorize", "use_registered_key": True, "expected_public_key": pub,
                    "qualification_sha256": "b" * 64}
        self.assertEqual(self.post(self.admin, review_url, action="review_routine_finance", evidence=evidence).status_code, 403)
        stale = {**evidence, "expected_public_key": "0" * 64}
        self.assertEqual(self.post(self.reviewer, review_url, action="review_routine_finance", evidence=stale).status_code, 400)
        grant = self.post(self.reviewer, review_url, action="review_routine_finance", evidence=evidence)
        self.assertEqual(grant.status_code, 204, grant.data)
        decision = routine_authority(company, scope)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyManagementAudit.objects.filter(pk=decision.pk).update(details={})

        day = timezone.localdate()
        month = day.replace(day=1)
        source = {"epoch": scope["epoch"], "company_guid": identity, "movement_currency": "INR",
                  "period_start": month.isoformat(), "period_end": day.isoformat(), "version": finance.PROTOCOL}
        baseline = TallySyncRun.objects.create(company=self.brand, connection=company, agent=company.agent,
            workspace_revision=revision, status="COMPLETED", source_snapshot_at=timezone.now() - timedelta(minutes=5),
            expected_batches=0, expected_voucher_batches=0, total_ledger_count=0)
        TallyOutstandingSnapshot.objects.create(company=self.brand, connection=company, sync_run=baseline,
            snapshot_at=baseline.source_snapshot_at, status="COMPLETE", reconciliation={
                "verified": True, "movements_verified": True, "financial_capture": {
                    "protocol": finance.PROTOCOL, "capture_type": finance.HISTORY, "source_epoch": scope["epoch"],
                    "dataset_id": company.dataset_id, "period_start": month.isoformat(), "period_end": day.isoformat(),
                    "base_currency": "INR",
                },
            })
        cp = TallyFinancialCheckpoint.objects.create(connection=company, workspace_revision=revision, baseline=baseline,
            publication=baseline, source=source, cursor=0, record_count=0, manifest_digest="a" * 64)
        ledgers = [TallyLedger.objects.create(company=self.brand, connection=company, external_id=f"{identity}-{i:08x}",
                                             name=f"Scoped ledger {i}") for i in (101, 102)]
        TallyVoucherType.objects.create(company=self.brand, connection=company, external_id=f"{identity}-00000070", name="Journal")

        def post(path, body=None, **extra):
            return connector.post(path, body or {}, format="json", **extra, **headers(self.brand))

        def package(amount, marker):
            voucher = {"voucher_guid": identity + "-000003e8", "master_id": 1000, "alter_id": marker,
                "voucher_date": day.isoformat(), "voucher_type": "Journal", "voucher_number": "1", "reference_number": "",
                "party_ledger_guid": None, "state": "REGULAR", "accounting_effect": "POSTED",
                "postings": [{"ledger_guid": ledger.external_id, "amount": signed, "is_deemed_positive": signed[0] == "-",
                              "currency": None, "allocations": []} for ledger, signed in zip(ledgers, ("-" + amount, amount))]}
            if marker == 103:
                voucher["postings"][0]["allocations"] = [
                    {"bill_id": "", "bill_reference": "SF-001", "bill_type": "New Ref", "bill_date": None,
                     "amount": "-" + amount, "currency": None}
                ]
            ledger_evidence = [{"ledger_guid": ledger.external_id, "opening": "0.00", "report_sha256": "e" * 64,
                "months": [{"debit": debit, "credit": credit, "closing": closing}]} for ledger, debit, credit, closing in (
                    (ledgers[0], "-" + amount, "0.00", "-" + amount), (ledgers[1], "0.00", amount, amount))]
            digest = _hash([[voucher[key] for key in ("voucher_guid", "master_id", "alter_id", "voucher_date", "voucher_type", "state")]])
            capture = {"protocol": finance.PROTOCOL, "capture_type": finance.HISTORY, "transport": "XML",
                "completeness": "COMPLETE", "company_guid": identity, "base_currency": "INR",
                "period_start": month.isoformat(), "period_end": day.isoformat(), "accounting_date": day.isoformat(),
                "voucher_scope": finance.POSTED_MOVEMENTS, "movement_base": str(cp.publication.sync_id),
                "envelope_sha256": digest, "movement_balances": ledger_evidence}
            body = {"sync_id": str(uuid4()), "tally_company_identifier": identity, "source_snapshot_at": timezone.now().isoformat(),
                    "expected_batches": 0, "total_ledger_count": 0, "expected_voucher_batches": 1, "total_voucher_count": 1,
                    "financial_capture": capture}
            batch = {"batch_index": 0, "company_guid": identity, "envelope_sha256": digest, "vouchers": [voucher]}
            b, s = ActualVoucherBatchInput(data=batch), SyncStartSerializer(data=body)
            b.is_valid(raise_exception=True)
            s.is_valid(raise_exception=True)
            approval = {"reference_sha256": "f" * 64, "batch_sha256": [_hash(finance.voucher_batch(b.validated_data))],
                "manifest": _json({"capture": s.validated_data["financial_capture"], "sync_id": s.validated_data["sync_id"],
                    "source_snapshot_at": s.validated_data["source_snapshot_at"], "ledger_batches": 0, "ledger_count": 0,
                    "voucher_batches": 1, "voucher_count": 1})}
            return {"authority": decision.pk, "start": body, "approval": approval, "batches": [batch], "voucher_types": ["Journal"]}

        schedule = {f"{self.brand.pk}:{operating_context(self.brand.pk).event_scope}": {"master": 360}}
        with TemporaryDirectory() as folder, self.settings(TALLY_FINANCIAL_REFERENCE_DIRECTORY=folder, TALLY_SCHEDULE_INTERVALS=schedule):
            for index, amount in enumerate(("10.00", "20.00", "30.00"), 1):
                payload = package(amount, 100 + index)
                packet = Path(folder) / f"{company.pk}-{cp.publication.sync_id}.json"
                signature = key.sign(routine_financial.signature_message(payload)).hex()
                packet.write_text(json.dumps({"payload": payload, "signature": "0" * 128}))
                self.assertIsNone(routine_financial.load(company, scope))
                if index == 1:
                    packet.write_text(json.dumps({"payload": payload, "signature": signature}))
                    self.assertIsNotNone(routine_financial.load(company, scope))
                    queued = self.post(self.admin, "/api/tally/sync-requests/", connection=company.pk)
                    self.assertEqual(queued.status_code, 201, queued.data)
                else:
                    TallySyncRequest.objects.filter(pk=lease["id"]).update(completed_at=timezone.now() - timedelta(seconds=361))
                opened = post(self.fleet_url, {"action": "open"})
                self.assertEqual(opened.status_code, 200, opened.data)
                window = {"HTTP_X_TALLY_PROVIDER_WINDOW": opened.data["window"]}
                claim = connector.get("/api/tally/connector/sync-requests/?supports_master_schedule=true",
                                      **window, **headers(self.brand))
                self.assertEqual(claim.status_code, 200, claim.data)
                lease = claim.data["request"]
                self.assertEqual(TallySyncRequest.objects.get(pk=lease["id"]).scheduling["origin"],
                                 "manual" if index == 1 else "scheduled")
                window["HTTP_X_TALLY_WORK_LEASE"] = lease["lease"]
                with self.settings(TALLY_FINANCIAL_REFERENCE_DIRECTORY=folder if index == 1 else ""):
                    admitted = post(self.fleet_url, {"action": "start_master", "request": lease["id"],
                        "actual_master": True, "routine_finance": True, "routine_finance_live": index != 3,
                        "routine_finance_connected": index == 3}, **window)
                self.assertEqual(admitted.status_code, 200, admitted.data)
                if index == 1:
                    plan = admitted.data["actual_master"]["routine_finance"]
                    self.assertEqual(post("/api/tally/sync/start/", {**plan["start"], "routine_finance": True}, **window).status_code, 409)
                else:
                    self.assertTrue(admitted.data["actual_master"][
                        "routine_finance_connected" if index == 3 else "routine_finance_live"])
                    self.assertEqual(post(self.fleet_url, {"action": "routine_finance_prepare"}, **window).status_code, 403)

                pages, parts = [], {}
                checkpoints = post("/api/tally/sync/master-checkpoints/", {"sync_request_id": lease["id"]}, **window)
                self.assertEqual(checkpoints.status_code, 200, checkpoints.data)
                capture_id = str(uuid4())
                for component, records in master_rows.items():
                    page = {"window": capture_id, "component": component, "page": 0, "lower": 0, "upper": 0,
                            "terminal": True, "records": records}
                    pages.append(page)
                    parts[component] = {"strategy": "FULL", "previous": checkpoints.data.get(component, {}).get("publication"),
                                        "lower": 0, "upper": 0,
                                        "pages": 1, "records": len(records), "digest": _hash([page])}
                master = {"sync_id": str(uuid4()), "sync_request_id": lease["id"], "tally_company_identifier": identity,
                    "source_snapshot_at": timezone.now().isoformat(), "expected_batches": len(pages), "total_ledger_count": 0,
                    "master_capture": {"profile": ACTUAL_CUSTOMERS, "company_guid": identity,
                        "epoch": scope["epoch"], "window": capture_id, "components": parts}}
                started = post("/api/tally/sync/start/", master, **window)
                self.assertEqual(started.status_code, 201, started.data)
                for page in pages:
                    result = post(f"/api/tally/sync/{master['sync_id']}/master-pages/", page, **window)
                    self.assertEqual(result.status_code, 200, result.data)
                result = post(f"/api/tally/sync/{master['sync_id']}/finalize/", **window)
                self.assertEqual(result.status_code, 200, result.data)

                if index > 1:
                    with mock.patch.object(routine_financial, "live_basis", return_value={"Published": str(cp.publication.sync_id)}):
                        prepared = post(self.fleet_url, {"action": "routine_finance_prepare"}, **window)
                    self.assertEqual(prepared.status_code, 200, prepared.data)
                    if index == 2:
                        held = post(self.fleet_url, {"action": "close", "window": opened.data["window"], "completion": self.idle})
                        self.assertEqual(held.status_code, 409, held.data)
                        with mock.patch.object(routine_financial, "live_basis", return_value={"Published": str(cp.publication.sync_id)}):
                            basis = post(self.fleet_url, {"action": "routine_finance_basis"})
                    else:
                        basis = prepared
                        self.assertEqual(post(self.fleet_url, {"action": "routine_finance_basis"}).status_code, 409)
                    self.assertEqual(basis.status_code, 200, basis.data)
                    intent = basis.data["intent"]
                    capture = payload["start"]["financial_capture"]
                    attestation = {"authority": basis.data["authority"], "connection": company.pk, "request": lease["id"],
                        "nonce": intent["nonce"], "voucher_types": ["Journal"],
                        "observation": {"Company": identity, "Epoch": scope["epoch"], "Publication": str(cp.publication.sync_id),
                            "ObservedAt": timezone.now().isoformat(), "From": capture["period_start"], "To": capture["period_end"],
                            "Currency": "INR", "CensusSha256": capture["envelope_sha256"], "VoucherCount": 1,
                            "Vouchers": payload["batches"][0]["vouchers"], "AffectedLedgers": capture["movement_balances"],
                            "ReferenceSha256": "f" * 64}}
                    self.assertTrue(post(self.fleet_url, {"action": "routine_finance_ready"}, **window).data["pending"])
                    signature = key.sign(routine_financial.signature_message(attestation)).hex()
                    if index == 3:
                        attestation["observation"] = {key[0].lower() + key[1:]: value
                                                      for key, value in attestation["observation"].items()}
                        upload = {"action": "routine_finance_submit", "envelope": attestation}
                        wrong_checkpoint = deepcopy(upload)
                        wrong_checkpoint["envelope"]["observation"]["publication"] = str(baseline.sync_id)
                        self.assertIn(post(self.fleet_url, wrong_checkpoint, **window).status_code, (400, 403))
                        self.assertEqual(post(self.fleet_url, upload).status_code, 409)
                    else:
                        upload = {"action": "routine_finance_submit", "envelope": {"payload": attestation, "signature": signature}}
                        self.assertEqual(post(self.fleet_url, {**upload, "envelope": {**upload["envelope"],
                            "signature": "0" * 128}}).status_code, 403)
                    for _ in range(2):
                        accepted = post(self.fleet_url, upload, **(window if index == 3 else {}))
                        self.assertEqual(accepted.status_code, 200, accepted.data)
                    self.assertIsNone(routine_financial.load(company, scope))
                    ready = post(self.fleet_url, {"action": "routine_finance_ready"}, **window)
                    self.assertEqual(ready.status_code, 200, ready.data)
                    plan = ready.data["plan"]

                start = {**plan["start"], "routine_finance": True}
                ordinary = post("/api/tally/sync/start/", plan["start"], **window)
                self.assertEqual(ordinary.status_code, 403, ordinary.data)
                started = post("/api/tally/sync/start/", start, **window)
                self.assertEqual(started.status_code, 201, started.data)
                url = f"/api/tally/sync/{start['sync_id']}"
                wrong = deepcopy(plan["batches"][0])
                wrong["vouchers"][0]["postings"][0]["amount"] = "-1000.00"
                self.assertEqual(post(url + "/vouchers/", wrong, **window).status_code, 409)
                result = post(url + "/vouchers/", plan["batches"][0], **window)
                self.assertEqual(result.status_code, 200, result.data)
                result = post(url + "/finalize/", **window)
                self.assertEqual(result.status_code, 200, result.data)
                replay = post(url + "/finalize/", **window)
                self.assertEqual(replay.status_code, 200, replay.data)
                self.assertEqual(replay.data["sync_id"], result.data["sync_id"])
                closed = post(self.fleet_url, {"action": "close", "window": opened.data["window"], "completion": self.idle})
                self.assertEqual(closed.status_code, 200, closed.data)
                cp.refresh_from_db()
                self.assertEqual(cp.record_count, 1)
                self.assertEqual(cp.cursor, 0)
                captured = cp.publication.snapshot.reconciliation["financial_capture"]
                if index == 3:
                    self.assertEqual(captured["routine_authority"], scope["onboarding_decision"])
                    self.assertEqual(captured["authorization"], "enrolled_company")
                    self.assertNotIn("verifier_signature", captured)
                    self.assertTrue(cp.publication.snapshot.reconciliation["allocation_evidence_held"])
                    posted = cp.publication.voucher_versions.get()
                    allocation, = next(posting["allocations"] for posting in posted.evidence["postings"]
                                       if posting["ledger_guid"] == ledgers[0].external_id)
                    self.assertEqual((allocation["bill_reference"], allocation["amount"], allocation["bill_date"]),
                                     ("SF-001", "-30.00", None))
                else:
                    self.assertEqual(captured["routine_authority"], decision.pk)
                    self.assertEqual(captured["verifier_signature"], signature)
                    contents = attestation if index == 2 else payload
                    self.assertEqual(captured["signed_payload_sha256"], _hash(contents))
                self.assertEqual(str(cp.publication.snapshot.customer_outstandings.get(ledger=ledgers[1]).signed_balance), amount)
                self.assertIsNone(routine_financial.load(company, scope))
        self.assertEqual(TallyManagementAudit.objects.filter(connection=company, action=ACTION, details__component=ROUTINE).count(), 1)
        revoked = self.post(self.reviewer, review_url, action="review_routine_finance", evidence={"decision": "revoke"})
        self.assertEqual(revoked.status_code, 204, revoked.data)
        self.assertIsNone(routine_financial.company_authority(company, scope))
        with self.settings(TALLY_QUALIFIED_FINANCIAL_VERIFIERS=[qualification]):
            self.assertIsNone(routine_authority(company, scope))

    def test_shared_guid_source_review_preserves_enrollment_and_authority(self):
        first, _, manifest, _ = self.enroll("Company A")
        url = self.url(first, "onboarding/")
        nomination = {"action": "request_source_review", "company_guid": manifest["company_guid"],
                      "name": "Company B", "data_directory": r"C:\Isolated\100001",
                      "books_from": "2026-09-01", "purpose": "successor"}
        self.assertEqual(self.post(self.admin, url, **{**nomination, "company_guid": str(uuid4())}).status_code, 400)
        request = self.post(self.admin, url, **nomination)
        self.assertEqual(request.status_code, 201, request.data)
        self.assertEqual(self.post(self.admin, url, **nomination).data, request.data)
        review = {"action": "record_source_review", "request": request.data["request"],
                  "finding": "split_verified", "evidence_digest": "a" * 64,
                  "note": "Independent split evidence for the fixture."}
        self.assertEqual(self.post(self.admin, url, **review).status_code, 403)
        pending = self.reviewer.get(url).data
        self.assertFalse(pending["requested"])
        self.assertTrue(pending["source_reviews"][0]["can_review"])
        result = self.post(self.reviewer, url, **review)
        self.assertEqual(result.status_code, 204, result.data)
        decision = TallyManagementAudit.objects.get(action=REVIEW, connection=first)
        self.assertEqual(decision.details["finding"], "split_verified")
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyManagementAudit.objects.create(company=self.brand, connection=first, actor=self.reviewer_user,
                                               action=REVIEW, details=decision.details)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyManagementAudit.objects.filter(pk=decision.pk).update(details={})
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyManagementAudit.objects.filter(pk=request.data["request"]).update(details={})
        self.assertEqual(self.post(self.reviewer, url, **review).status_code, 400)
        self.assertIsNone(active_scope(first))
        self.assertFalse(self.reviewer.get(url).data["activation_approved"])

        other_tenant = Brand.objects.create(name="Another tenant")
        foreign = self.client_for(user(other_tenant, "other-onboarding-admin", "ADMIN"))
        self.assertEqual(foreign.get(url).status_code, 404)
        invitation = self.post(self.admin, "/api/tally/device-pairing/", action="prepare_company",
                               company_guid=manifest["company_guid"], device=self.device)
        self.assertEqual(invitation.status_code, 201, invitation.data)
        rejected = APIClient().post("/api/tally/connector/device-pairing/", {
            "code": invitation.data["code"], "device": self.device, "observed_guid": manifest["company_guid"],
            "observed_company": "Company B", "payload_sha256": "a" * 64,
        }, format="json")
        self.assertEqual(rejected.status_code, 403, rejected.data)
        self.assertEqual(TallyCompanyConnection.objects.filter(company=self.brand).count(), 1)

    @override_settings(TALLY_SPLIT_SUCCESSOR_QUALIFICATIONS={
        "7.1.0.29327": {"edition": "Fixture", "evidence_digest": "c" * 64},
    })
    def test_qualified_same_guid_successor_enrolls_switches_and_keeps_its_scope(self):
        from .automatic_onboarding import STATISTICS
        from .master_sync import COMPONENTS
        from .switching_readiness import _resolve_destination_in_snapshot

        first, first_connector, manifest, rows = self.enroll("April books")
        self.approve(first, manifest, rows, first_connector)
        self.switch(first)
        guid = manifest["company_guid"]
        name, folder = "Next April books", r"C:\Isolated\Next April books"
        url = self.url(first, "onboarding/")
        nomination = self.post(self.admin, url, action="request_source_review", company_guid=guid,
            name=name, data_directory=folder, books_from="2027-04-01", purpose="successor")
        self.assertEqual(nomination.status_code, 201, nomination.data)
        review = {"action": "record_source_review", "request": nomination.data["request"],
            "finding": "split_verified", "evidence_digest": "d" * 64, "note": "Independently verified fixture split.",
            "successor": {"starting_from": "2027-04-01", "predecessor_books_from": "2026-04-01",
                          "predecessor_starting_from": "2026-04-01"}}
        with override_settings(TALLY_SPLIT_SUCCESSOR_QUALIFICATIONS={}):
            self.assertEqual(self.post(self.reviewer, url, **review).status_code, 400)
        self.assertEqual(self.post(self.reviewer, url, **review).status_code, 204)
        issued = self.post(self.admin, "/api/tally/device-pairing/", action="prepare_company",
                           company_guid=guid, company_name=name, device=self.device)
        self.assertEqual(issued.status_code, 201, issued.data)
        redeem_url = "/api/tally/connector/device-pairing/"
        connector = APIClient()
        base = {"code": issued.data["code"], "device": self.device}
        inspected = connector.post(redeem_url, {**base, "inspect_successor": True}, format="json")
        self.assertEqual(inspected.status_code, 200, inspected.data)
        successor = inspected.data["successor"]
        observation = {field: successor[field] for field in ("epoch", "endpoint", "data_directory",
            "provider_version", "books_from", "starting_from")}
        proof = {**base, "observed_guid": guid, "observed_company": name, "payload_sha256": "e" * 64}
        wrong_runtime = connector.post(redeem_url, {**proof, "successor_observation": {
            **observation, "data_directory": manifest["data_directory"],
        }}, format="json")
        self.assertEqual(wrong_runtime.status_code, 403)
        enrolled = connector.post(redeem_url, {**proof, "successor_observation": observation}, format="json")
        self.assertEqual(enrolled.status_code, 201, enrolled.data)
        self.assertEqual(connector.post(redeem_url, {**proof, "successor_observation": observation},
                                        format="json").status_code, 403)
        connector.credentials(HTTP_AUTHORIZATION=f"Bearer {enrolled.data['token']}",
            HTTP_X_TALLY_INSTALLATION=enrolled.data["installation"], HTTP_X_TALLY_INSTALLATION_KEY=enrolled.data["secret"])
        second = TallyCompanyConnection.objects.get(company=self.brand, successor_review__isnull=False)
        self.assertNotEqual(first.dataset_id, second.dataset_id)
        self.assertEqual(first.external_id, second.external_id)
        self.assertEqual(second.successor_review_id, second.dataset.tally_successor_review_id)
        self.assertNotEqual(successor["epoch"], manifest["epoch"])
        preview = self.admin.get(self.url(second)).data["destination"]
        self.assertEqual(preview["source_kind"], "ANNUAL_SUCCESSOR")
        self.assertEqual(preview["fiscal_year_end"], "2028-03-31")
        for technical in (first, second):
            audit = TallyManagementAudit.objects.get(action="SETUP_PAIRING_REDEEMED", connection=technical)
            destination, _ = _resolve_destination_in_snapshot(self.brand, audit.details["challenge"])
            self.assertEqual(destination["dataset_id"], technical.dataset_id)
        self.assertEqual(connector.get("/api/tally/connector/workspace/").data["successor"], successor)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyCompanyConnection.objects.filter(pk=second.pk).update(successor_review=None)
        with self.assertRaises(IntegrityError), transaction.atomic():
            CommercialDataset.objects.filter(pk=second.dataset_id).update(tally_successor_review=None)
        self.assertEqual(self.post(self.admin, self.url(second, "onboarding/"), action="request").status_code, 204)
        with override_settings(TALLY_SPLIT_SUCCESSOR_QUALIFICATIONS={}):
            self.assertEqual(self.post(connector, self.prepared_url, action="claim").status_code, 403)
        challenge = self.post(connector, self.prepared_url, action="claim").data["initial_probe"]["challenge"]
        group, ledger, voucher_type = (f"{guid}-{suffix:08x}" for suffix in (1, 2, 16))
        records = {name: [] for name in COMPONENTS}
        for name, identity, detail in (
            ("ledger_groups", group, {"name": "Sundry Debtors"}),
            ("ledgers", ledger, {"name": "Successor customer", "group_external_id": group}),
            ("voucher_types", voucher_type, {"name": "Journal", "guid": voucher_type}),
        ):
            records[name].append({"identity": identity, "marker": 0, "operation": "UPSERT",
                                  "data": {"external_id": identity, **detail}})
        proof = {"statistics": {label: len(records[name]) for name, label in STATISTICS.items()}, "tax_units": 0,
                 "components": {name: {"count": len(part), "digest": _hash(part),
                                       "census_sha256": _hash([row["identity"] for row in part])}
                                for name, part in records.items()}}
        evidence = {"challenge": challenge, "proof": proof, "observed_at": timezone.now().isoformat(),
                    "endpoint": successor["endpoint"], "provider_version": successor["provider_version"],
                    "provider_edition": successor["provider_edition"], "data_directory": folder}
        self.assertEqual(self.post(connector, self.prepared_url, action="initial_evidence",
                                   **{**evidence, "data_directory": manifest["data_directory"]}).status_code, 400)
        result = self.post(connector, self.prepared_url, action="initial_evidence", **evidence)
        self.assertEqual(result.status_code, 200, result.data)
        self.publish_prepared(second, records, connector)
        self.assertEqual(operating_context(self.brand.pk).dataset_id, first.dataset_id)
        self.switch(second, first_connector)
        self.assertEqual(active_scope(second)["epoch"], successor["epoch"])
        self.assertEqual(CommercialDataset.objects.filter(brand=self.brand, status="ACTIVE").count(), 1)
        self.assertEqual(self.post(first_connector, self.fleet_url, action="open").status_code, 403)
        self.assertEqual(self.post(connector, self.fleet_url, action="claim_optional_invoice").status_code, 403)
        opened = self.post(connector, self.fleet_url, action="open")
        self.assertEqual(opened.status_code, 200, opened.data)
        claim = connector.post(self.fleet_url, {"action": "claim_optional_invoice"}, format="json",
            HTTP_X_TALLY_OPTIONAL_CONTRACT="3", HTTP_X_TALLY_PROVIDER_WINDOW=opened.data["window"], **headers(self.brand))
        self.assertEqual((claim.status_code, claim.data), (200, {"claim": None}))
        self.assertEqual(self.post(connector, self.fleet_url, action="close", window=opened.data["window"],
                                   completion=self.idle).status_code, 200)
        queue = TallySyncRequest.objects.get(company=self.brand, connection=second, status="QUEUED")
        self.assertEqual(queue.workspace_revision, operating_context(self.brand.pk).provenance)
        self.assertFalse(TallyFinancialCheckpoint.objects.filter(connection=second).exists())
