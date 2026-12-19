import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from apps.orders.models import DispatchInvoice
i = DispatchInvoice.objects.get(pk=10)
print('dispatched_at:', i.dispatched_at)
print('review_status:', i.review_status)
items = i.item_snapshot or []
print('item_snapshot count:', len(items))
for idx, it in enumerate(items):
    print(f'line {idx}: item_id={it.get("item_id")} qty={it.get("quantity")} price={it.get("item_price")} mapping_status={it.get("stock_mapping_status") if "stock_mapping_status" in it else "N/A"} hsn={it.get("hsn")}')
s = (items[0] if items else {}).copy(); s.setdefault('stock_mapping_status','MAPPING_REQUIRED').setdefault('hsn','').setdefault('unit','')
print('sample item keys:', sorted(s.keys()))