import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from apps.orders.models import DispatchInvoice, Order
from apps.tally.services import invoice_readiness, _outbound_invoice_snapshot
from apps.tally.models import TallyCompanyConnection

# Test order/invoice
inv = DispatchInvoice.objects.get(pk=10)
print(f"Invoice {inv.pk} status={inv.review_status} dispatched_at={inv.dispatched_at}")
order = inv.original_order
print(f"Order {order.pk} customer={order.customer.name}")
items = order.items.all().select_related('item')
for oi in items:
    print(f"  OI {oi.pk} item={oi.item.name if oi.item else None} qty={oi.quantity} price={oi.item_price}")

conn = TallyCompanyConnection.objects.get(pk=2)
print("\n=== Invoice readiness ===")
try:
    r = invoice_readiness(inv, conn)
    print("ready:", r["ready"])
    for issue in r["blocking"] + r["warnings"]:
        print(f"  [{issue['severity']}] {issue['code']}: {issue['message']} -> {issue['action']}")
except Exception as e:
    import traceback; print(f"ERROR: {e}\n{traceback.format_exc()}")