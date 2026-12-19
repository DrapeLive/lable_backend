import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings_local_test')
import django
django.setup()

from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken
from apps.business.models import Brand
from apps.tally.models import TallyCompanyConnection, TallyVoucherType, TallyLedger, TallyLedgerGroup, TallyUnitOfMeasure
from apps.customers.models import Customer
from apps.agents.models import Agent
from django.contrib.auth import get_user_model
User = get_user_model()

client = APIClient()
company = Brand.objects.create(name="TestZ6", phone="1", email="tz6@t.com", address_line1="A")
admin = User.objects.create_user(username="az6", email="az6@t.com", password="p", role="ADMIN", brand=company)
agent = Agent.objects.create(user=admin, contact="1")
customer = Customer.objects.create(name="C", contact="1", agent=agent)
conn = TallyCompanyConnection.objects.create(company=company, external_id="TZ6", name="T1", status="CONNECTED")
conn.verified_company_identifier = conn.external_id
conn.save()
vt = TallyVoucherType.objects.create(company=company, connection=conn, name="Sales", external_id="vt-sales", numbering_method="Automatic", is_inventory_voucher=True)
group = TallyLedgerGroup.objects.create(company=company, connection=conn, name="SG", external_id="g-sales", path="Primary -> Sales Accounts")
sales_ledger = TallyLedger.objects.create(company=company, connection=conn, name="Sales A/c", external_id="l-sales", parent_group=group, group_path=group.path)
tax_group = TallyLedgerGroup.objects.create(company=company, connection=conn, name="TG", external_id="g-tax", path="Current Liabilities/Duties & Taxes")
tax_ledger = TallyLedger.objects.create(company=company, connection=conn, name="CGST", external_id="l-cgst", parent_group=tax_group, group_path=tax_group.path)
unit = TallyUnitOfMeasure.objects.create(company=company, connection=conn, external_id="u-pcs", name="pcs")

refresh = RefreshToken.for_user(admin)
client.credentials(HTTP_AUTHORIZATION="Bearer " + str(refresh.access_token))
response = client.patch("/api/tally/connections/" + str(conn.pk) + "/", {
    "accounting_config": {
        "voucher_type": "Sales", "voucher_type_id": vt.pk,
        "sales_ledger": "Sales A/c", "sales_ledger_id": sales_ledger.pk,
        "invoice_representation": "INVENTORY", "tally_stock_deduction_allowed": True,
        "unit_id": unit.pk, "supplier_state": "Maharashtra",
        "supplier_state_code": "27", "supplier_gstin": "27ABCDE1234F1Z5",
        "tax_ledgers": [{"ledger_id": tax_ledger.pk, "rate": "2.50", "kind": "CGST"}],
    }
}, format="json")
f=open("/tmp/debug_resp.txt","w")
f.write("STATUS: " + str(response.status_code) + "\n")
if isinstance(response.data, dict):
    f.write("accounting_configured: " + str(response.data.get("accounting_configured")) + "\n")
    f.write("configuration_present: " + str(response.data.get("configuration_present")) + "\n")
    f.write("issues: " + str(response.data.get("accounting_issues", [])) + "\n")
f.close()
