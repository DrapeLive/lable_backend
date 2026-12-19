import os, django
from django.db.models import Q
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from apps.orders.models import DispatchInvoice
from apps.tally.services import invoice_readiness
from apps.tally.models import TallyLedger, TallyCompanyConnection

conn = TallyCompanyConnection.objects.get(pk=2)
inv = DispatchInvoice.objects.select_related('customer').get(pk=10)
ledger = TallyLedger.objects.filter(connection=conn).filter(
    Q(pk=inv.customer.tally_ledger_id) | Q(customer=inv.customer)
).first()
print(f"Invoice {inv.pk}, Customer {inv.customer.name}, Ledger {ledger.name if ledger else None}")
r = invoice_readiness(inv, conn, ledger)
print("ready:", r["ready"])
for x in r["blocking"] + r["warnings"]:
    print(f"  [{x['severity']}] {x['code']}: {x['message']} -> {x['action']}")