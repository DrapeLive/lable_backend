from unittest import skipUnless
from uuid import uuid4

from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agents.models import Agent, AgentItem
from apps.business.datasets import operating_context
from apps.business.models import Brand, CommercialDataset
from apps.business.test_historical_ownership import user
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import Order

from .models import CompanyIdentityEvidence, TallyAgent, TallyCompanyConnection, TallyFleetState, TallyLedgerGroup
from .master_sync import _hash
from .operating_scope import operational_connections


@skipUnless(connection.vendor == "postgresql", "requires the PostgreSQL company binding guards")
@override_settings(TALLY_DISCOVERY_PAIRING_ENABLED=True, TALLY_SYNTHETIC_FLEET_ENABLED=False, SECURE_SSL_REDIRECT=False)
class CompanyDiscoveryPairingTests(TransactionTestCase):
    issue_url = "/api/tally/device-pairing/"
    redeem_url = "/api/tally/connector/device-pairing/"

    def setUp(self):
        cache.clear()
        self.brand = Brand.objects.create(name="Setup tenant")
        self.actor = user(self.brand, "company-setup-admin", "ADMIN")
        customer = Customer.objects.create(company=self.brand, name="Existing customer")
        self.order = Order.objects.create(customer=customer, status="PENDING")
        self.admin = APIClient()
        self.admin.force_authenticate(self.actor)
        self.device = str(uuid4())
        self.headers = {"HTTP_X_STOCKFLOW_COMMERCIAL_PROTOCOL": "2", "HTTP_X_STOCKFLOW_WORKSPACE": f"{self.brand.pk}:legacy"}

    def issue(self):
        response = self.admin.post(self.issue_url, {"device": self.device}, format="json", **self.headers)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["code"].startswith("sfp2."))
        return response.data["code"]

    def test_selected_company_is_verified_and_linked_without_changing_legacy_workspace(self):
        other = Brand.objects.create(name="Other tenant")
        self.assertEqual(self.admin.post(f"{self.issue_url}?company={other.pk}", {"device": self.device},
                                         format="json", **self.headers).status_code, 403)
        stale = self.issue()
        code = self.issue()
        company = str(uuid4())
        data = {"code": code, "device": self.device, "observed_guid": company,
                "observed_company": "Selected Tally Company", "payload_sha256": "a" * 64}
        connector = APIClient()
        for rejected in ({**data, "code": stale}, {**data, "device": str(uuid4())}):
            self.assertEqual(connector.post(self.redeem_url, rejected, format="json").status_code, 403)
        self.assertEqual(connector.post(self.redeem_url, {**data, "observed_guid": "invalid"}, format="json").status_code, 400)
        self.assertFalse(TallyCompanyConnection.objects.exists())

        paired = connector.post(self.redeem_url, data, format="json")
        self.assertEqual(paired.status_code, 201, paired.data)
        self.assertEqual(paired.data["company_guid"], company)
        self.assertTrue(paired.data["preparation_only"])
        self.assertEqual(connector.post(self.redeem_url, data, format="json").status_code, 403)
        technical = TallyCompanyConnection.objects.get(company=self.brand)
        self.assertEqual(str(technical.dataset_observed_guid), company)
        self.assertEqual(technical.dataset.status, CommercialDataset.Status.PREPARING)
        self.assertEqual(CompanyIdentityEvidence.objects.get().decision, CompanyIdentityEvidence.Decision.VERIFIED)
        self.assertTrue(TallyAgent.objects.get(connection=technical).is_preparation_only)
        connector.credentials(HTTP_AUTHORIZATION=f"Bearer {paired.data['token']}")
        self.assertEqual(connector.post("/api/tally/connector/fleet/", {"action": "status"}, format="json").status_code, 401)
        self.assertFalse(operational_connections(self.brand.pk).exists())
        overview = self.admin.get("/api/tally/overview/")
        self.assertEqual(overview.status_code, 200, overview.data)
        self.assertEqual(overview.data["prepared_connections"], [{"id": technical.pk, "name": technical.name}])
        self.assertEqual(overview.data["connections"], [])
        self.admin.force_authenticate(user(other, "other-company-setup-admin", "ADMIN"))
        self.assertEqual(self.admin.get("/api/tally/overview/").data["prepared_connections"], [])
        self.assertFalse(TallyFleetState.objects.exists())
        self.assertTrue(operating_context(self.brand.pk).legacy)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "PENDING")
        self.assertIsNone(self.order.dataset_id)

    def test_prepared_ledger_sync_shares_queue_and_preserves_operational_workspace(self):
        company, group, ledger = (str(uuid4()) for _ in range(3))
        connector = APIClient()
        verified = connector.post(self.redeem_url, {"code": self.issue(), "device": self.device,
            "observed_guid": company, "observed_company": "Selected Tally Company", "payload_sha256": "a" * 64}, format="json")
        self.assertEqual(verified.status_code, 201, verified.data)
        connector.credentials(HTTP_AUTHORIZATION=f"Bearer {verified.data['token']}")
        technical = TallyCompanyConnection.objects.get(company=self.brand)
        run_url = "/api/tally/connector/prepared-masters/"
        request_url = "/api/tally/sync-requests/"

        def master(identity, name, **data):
            return {"identity": identity, "operation": "UPSERT", "marker": 0,
                    "data": {"name": name, "external_id": identity, **data}}

        rows = {"ledger_groups": [master(group, "Sundry Debtors")],
                "ledgers": [master(ledger, "Verified buyer", group_external_id=group)]}
        scope = {"brand": self.brand.pk, "dataset": technical.dataset_id, "connection": technical.pk,
                 "agent": technical.agent.pk, "company_guid": company, "workspace": "legacy",
                 "database": connection.settings_dict["NAME"], "database_host": connection.settings_dict["HOST"],
                 "epoch": str(uuid4()), "endpoint": "http://127.0.0.1:9000", "data_directory": "fixture",
                 "provider_version": "fixture", "components": {key: {"count": len(records), "digest": _hash(records)}
                                                               for key, records in rows.items()}}
        with override_settings(TALLY_PREPARED_LEDGER_BASELINE=scope):
            queue = self.admin.post(request_url, {"connection": technical.pk}, format="json", **self.headers)
            self.assertEqual(queue.status_code, 201, queue.data)
            claim = connector.post(run_url, {"action": "claim", "manual": False}, format="json")
            self.assertEqual(claim.status_code, 200, claim.data)
            self.assertEqual(claim.data["request"], queue.data["id"])
            proof = {"request": claim.data["request"], "claim": claim.data["claim"]}
            self.assertIsNone(connector.post(run_url, {"action": "claim", "manual": True}, format="json").data["request"])
            self.assertEqual(connector.post(run_url, {**proof, "action": "finish"}, format="json").status_code, 400)
            window = str(uuid4())
            for component, entries in rows.items():
                page = {"window": window, "component": component, "page": 0, "lower": 0, "upper": 0,
                        "terminal": True, "records": entries}
                response = connector.post(run_url, {**proof, "action": "page", "page": page}, format="json")
                self.assertEqual(response.status_code, 200, response.data)
            finished = connector.post(run_url, {**proof, "action": "finish"}, format="json")
            self.assertEqual(finished.status_code, 200, finished.data)
            self.assertEqual(finished.data, {"status": "COMPLETED", "ledgers": 1})
            self.assertEqual(connector.post(run_url, {**proof, "action": "finish"}, format="json").data, finished.data)
            active = self.admin.get(f"/api/tally/ledgers/?connection={technical.pk}").data
            prepared = self.admin.get(f"/api/tally/ledgers/?connection={technical.pk}&prepared=true").data
            self.assertEqual(active["count"], 0)
            self.assertEqual([row["name"] for row in prepared["results"]], ["Verified buyer"])
            self.assertEqual(self.admin.get(f"{request_url}?connection={technical.pk}").data["results"][0]["status"], "COMPLETED")
        self.assertEqual(Customer.objects.count(), 1)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "PENDING")
        self.assertTrue(operating_context(self.brand.pk).legacy)

        url = f"/api/tally/workspaces/{technical.dataset_id}/"
        with override_settings(TALLY_PREPARED_LEDGER_BASELINE=scope, TALLY_READ_ONLY_WORKSPACE_SWITCH_ENABLED=True):
            blocked = self.admin.get(url)
            self.assertEqual(blocked.status_code, 200, blocked.data)
            self.assertEqual(blocked.data["archive"]["orders"], 1)
            self.assertEqual(blocked.data["blockers"], [{"code": "LEGACY_ARCHIVE_REQUIRED", "count": 1}])
            self.assertNotIn("confirmation", blocked.data)
            self.order.delete()
            Customer.objects.get(company=self.brand).delete()
            standalone = CommercialDataset.objects.create(
                brand=self.brand, name="Previous workspace", mode="STANDALONE", status="ACTIVE",
            )
            Brand.objects.filter(pk=self.brand.pk).update(first_managed_at=timezone.now(), workspace_revision=1)
            customer = Customer.objects.create(company=self.brand, dataset=standalone, name="Existing customer")
            order = Order.objects.create(customer=customer, dataset=standalone, status="PENDING")

            def switch_headers():
                return {**self.headers, "HTTP_X_STOCKFLOW_WORKSPACE":
                        f"{self.brand.pk}:{operating_context(self.brand.pk).event_scope}"}

            def switch(target):
                preview = self.admin.get(target)
                self.assertEqual(preview.status_code, 200, preview.data)
                self.assertEqual(preview.data["blockers"], [], preview.data)
                body = {"confirmation": preview.data["confirmation"], "archive_current": True}
                result = self.admin.post(target, body, format="json", **switch_headers())
                self.assertEqual(result.status_code, 200, result.data)
                self.assertEqual(self.admin.post(target, body, format="json", **switch_headers()).status_code, 400)
                return result.data["active"]["id"]

            self.assertEqual(switch(url), technical.dataset_id)
            imported = Customer.objects.get(dataset=technical.dataset, source="TALLY")
            self.assertEqual(imported.tally_ledger.customer_id, imported.pk)
            technical.agent.refresh_from_db()
            self.assertTrue(technical.agent.is_preparation_only)
            self.assertEqual(connector.post(run_url, {"action": "status"}, format="json").status_code, 200)
            self.assertEqual(connector.post("/api/tally/connector/fleet/", {"action": "status"}, format="json").status_code, 401)
            self.assertEqual(switch(f"/api/tally/workspaces/{standalone.pk}/"), standalone.pk)
            order.refresh_from_db()
            self.assertEqual((order.dataset_id, order.status), (standalone.pk, "PENDING"))
            self.assertEqual(switch(url), technical.dataset_id)
            self.assertEqual(Customer.objects.get(dataset=technical.dataset, source="TALLY").pk, imported.pk)
            item = Item.objects.create(brand=self.brand, name="Shared item", price=100, type="gents")
            variant = ItemVariant.objects.create(item=item)
            stock = ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=24)
            agent = Agent.objects.create(user=user(self.brand, "multi-company-agent", "AGENT"))
            AgentItem.objects.create(agent=agent, variant=variant)
            agent_api = APIClient()
            agent_api.force_authenticate(agent.user)

            def assign(group, technical):
                assignment = self.admin.post("/api/tally/assignments/", {
                    "agent": agent.pk, "group": TallyLedgerGroup.objects.get(connection=technical, external_id=group).pk,
                }, format="json", **switch_headers())
                self.assertEqual(assignment.status_code, 201, assignment.data)
                return assignment.data["id"]

            def agent_customers(expected):
                found = agent_api.get("/api/customers/")
                self.assertEqual(found.status_code, 200, found.data)
                self.assertEqual([row["id"] for row in found.data["results"]], expected)

            first_assignment = assign(group, technical)
            agent_customers([imported.pk])
            previous_headers = switch_headers()
            other_guid = str(uuid4())
            admin_login = APIClient()
            self.actor.set_password("fixture-company-sign-in")
            self.actor.save(update_fields=["password"])
            signed_in = admin_login.post("/api/auth/login/", {
                "email": self.actor.email, "password": "fixture-company-sign-in",
            }, format="json")
            self.assertEqual(signed_in.status_code, 200)
            admin_login.credentials(HTTP_AUTHORIZATION=f"Bearer {signed_in.data['access']}")
            configured = admin_login.post(self.issue_url, {
                "action": "prepare_company", "company_guid": other_guid, "device": self.device,
            }, format="json", **switch_headers())
            self.assertEqual(configured.status_code, 201, configured.data)
            redeem = {"code": configured.data["code"], "device": self.device, "observed_guid": other_guid,
                      "observed_company": "Second Tally Company", "payload_sha256": "b" * 64}
            other_connector = APIClient()
            self.assertEqual(other_connector.post(self.redeem_url, {
                **redeem, "observed_guid": company,
            }, format="json").status_code, 403)
            enrollment = other_connector.post(self.redeem_url, redeem, format="json")
            self.assertEqual(enrollment.status_code, 201, enrollment.data)
            self.assertTrue(enrollment.data["preparation_only"])
            other_connector.credentials(HTTP_AUTHORIZATION=f"Bearer {enrollment.data['token']}")
            other = TallyCompanyConnection.objects.get(company=self.brand, external_id=other_guid)
            self.assertEqual(operating_context(self.brand.pk).dataset_id, technical.dataset_id)
            self.assertEqual(other_connector.post("/api/tally/connector/fleet/", {"action": "status"}, format="json").status_code, 401)
            group_b, ledger_b = str(uuid4()), str(uuid4())
            other_rows = {"ledger_groups": [master(group_b, "Sundry Debtors")],
                          "ledgers": [master(ledger_b, "Second company buyer", group_external_id=group_b)]}
            other_scope = {
                **scope, "dataset": other.dataset_id, "connection": other.pk, "agent": other.agent.pk,
                "company_guid": other_guid, "workspace": operating_context(self.brand.pk).event_scope,
                "epoch": str(uuid4()),
                "components": {key: {"count": 1, "digest": _hash(value)} for key, value in other_rows.items()},
            }
            with override_settings(TALLY_PREPARED_LEDGER_BASELINES=[other_scope]):
                job = other_connector.post(run_url, {"action": "claim", "manual": True}, format="json")
                self.assertEqual(job.status_code, 200, job.data)
                claim = {key: job.data[key] for key in ("request", "claim")}
                window = str(uuid4())
                for component, records in other_rows.items():
                    page = {"window": window, "component": component, "page": 0, "lower": 0, "upper": 0,
                            "terminal": True, "records": records}
                    staged = other_connector.post(run_url, {"action": "page", "page": page, **claim}, format="json")
                    self.assertEqual(staged.status_code, 200, staged.data)
                finished = other_connector.post(run_url, {"action": "finish", **claim}, format="json")
                self.assertEqual(finished.status_code, 200, finished.data)
                listing = self.admin.get("/api/tally/workspaces/").data
                self.assertEqual({row["id"] for row in listing["datasets"]}, {technical.dataset_id, standalone.pk, other.dataset_id})
                self.assertEqual(switch(f"/api/tally/workspaces/{other.dataset_id}/"), other.dataset_id)
                self.assertEqual(operational_connections(self.brand.pk).get().pk, other.pk)
                other_buyer = Customer.objects.get(dataset=other.dataset, name="Second company buyer")
                agent_customers([])
                second_assignment = assign(group_b, other)
                self.assertNotEqual(first_assignment, second_assignment)
                agent_customers([other_buyer.pk])
                draft = {"customer": other_buyer.pk, "dataset": technical.dataset_id}
                self.assertEqual(agent_api.post("/api/orders/", draft, format="json", **previous_headers).status_code, 409)
                created = agent_api.post("/api/orders/", draft, format="json", **switch_headers())
                self.assertEqual(created.status_code, 201, created.data)
                new_order = Order.objects.get(pk=created.data["id"])
                self.assertEqual((new_order.dataset_id, new_order.agent_id), (other.dataset_id, agent.pk))
                reserved = agent_api.post(f"/api/orders/{new_order.pk}/add-item/", {
                    "qr_code": str(variant.qr_code), "size_group": "M,L,XL", "quantity": 1,
                }, format="json", **switch_headers())
                self.assertEqual(reserved.status_code, 201, reserved.data)
                placed = agent_api.post(f"/api/orders/{new_order.pk}/place-order/", {},
                                       format="json", **switch_headers())
                self.assertEqual(placed.status_code, 200, placed.data)
                self.assertEqual(self.admin.get(f"/api/orders/{new_order.pk}/").status_code, 200)
                stock.refresh_from_db()
                self.assertEqual(stock.stock, 23)
                self.assertEqual(switch(url), technical.dataset_id)
                self.assertEqual(Customer.objects.get(dataset=technical.dataset, source="TALLY").pk, imported.pk)
                self.assertEqual(self.admin.get(f"/api/orders/{new_order.pk}/").status_code, 404)
                agent_customers([imported.pk])
                stock.refresh_from_db()
                self.assertEqual(stock.stock, 23)
                self.assertTrue(new_order.items.get().stock_reserved)
                created = agent_api.post("/api/orders/", {"customer": imported.pk}, format="json", **switch_headers())
                self.assertEqual(created.status_code, 201, created.data)
                first_order = Order.objects.get(pk=created.data["id"])
                line = {"qr_code": str(variant.qr_code), "size_group": "M,L,XL", "quantity": 24}
                add_item = f"/api/orders/{first_order.pk}/add-item/"
                rejected = agent_api.post(add_item, line, format="json", **switch_headers())
                self.assertEqual(rejected.status_code, 400, rejected.data)
                self.assertFalse(first_order.items.exists())
                successful = agent_api.post(add_item, {**line, "quantity": 23}, format="json", **switch_headers())
                self.assertEqual(successful.status_code, 201, successful.data)
                stock.refresh_from_db()
                self.assertEqual(stock.stock, 0)
                self.assertEqual(first_order.dataset_id, technical.dataset_id)
                self.assertEqual(new_order.dataset_id, other.dataset_id)
                self.assertTrue(first_order.items.get().stock_reserved)
                self.assertTrue(new_order.items.get().stock_reserved)
                self.assertEqual(Item.objects.get(pk=item.pk).brand_id, self.brand.pk)
                self.assertTrue(Agent.objects.filter(pk=agent.pk, is_active=True).exists())
                order.refresh_from_db()
                self.assertEqual(order.dataset_id, standalone.pk)
