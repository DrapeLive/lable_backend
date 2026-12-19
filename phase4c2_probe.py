import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from django.db.models import Count
from apps.tally.models import TallyLedger, TallyLedgerGroup, TallyStockMaster, TallyVoucherType

print('== ledger groups conn2 ==')
for g in TallyLedgerGroup.objects.filter(connection_id=2):
    print(f'{g.pk} {g.name!r} parent={g.parent.name if g.parent else None!r} is_customer_group={getattr(g,"is_customer_group",None)}')

print('\n== non-customer ledgers conn2 ==')
for l in TallyLedger.objects.filter(connection_id=2, is_customer=False).select_related('parent_group'):
    print(f'{l.pk} {l.name!r} parent={l.parent_group.name if l.parent_group else None!r} path={l.group_path!r} gstin={l.gstin!r}')

print('\n== customer ledgers (first 5) ==')
for l in TallyLedger.objects.filter(connection_id=2, is_customer=True).select_related('parent_group')[:5]:
    print(f'{l.pk} {l.name!r} parent={l.parent_group.name if l.parent_group else None!r} path={l.group_path!r}')

print('\n== stock masters conn2 ==')
for m in TallyStockMaster.objects.filter(connection_id=2):
    print(f'{m.pk} {m.name!r} hsn={m.hsn!r} unit={m.unit!r} gst={m.gst_classification!r} parent={m.parent_group!r} closing={m.closing_balance}')

print('\n== voucher numbering distribution ==')
print(list(TallyVoucherType.objects.filter(connection_id=2).values('numbering_method').annotate(c=Count('pk'))))
print(list(TallyVoucherType.objects.filter(connection_id=2).values('is_inventory_voucher').annotate(c=Count('pk'))))
s = TallyVoucherType.objects.filter(connection_id=2, name='Sales').first()
print('Sales vt:', s.pk, repr(s.numbering_method), s.is_inventory_voucher, 'prefix=', repr(s.prefix))

print('\n== units conn2 ==')
from apps.tally.models import TallyUnitOfMeasure
for u in TallyUnitOfMeasure.objects.filter(connection_id=2):
    print(f'{u.pk} {u.name!r} formal={u.formal_name!r}')

print('\n== stock configs ==')
from apps.tally.models import TallyStockMasterConfiguration
print('count:', TallyStockMasterConfiguration.objects.filter(connection_id=2).count())

print('\n== dispatch invoices ==')
from apps.orders.models import DispatchInvoice
print('total:', DispatchInvoice.objects.count())
for i in DispatchInvoice.objects.all()[:10]:
    print(f'inv#{i.pk} order={i.original_order_id} review={i.review_status} inv_no={i.invoice_number!r} approved={bool(i.approved_tally_snapshot)} tally={getattr(i,"tally_sync_status",None)}')

print('\n== items brand 1 ==')
from apps.items.models import Item
print('item count brand1:', Item.objects.filter(brand_id=1).count())
print('sample:', list(Item.objects.filter(brand_id=1).values_list('pk','name','category','unit')[:8]))