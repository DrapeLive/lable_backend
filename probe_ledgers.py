import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from apps.tally.models import TallyLedger,TallyCompanyConnection
conn=TallyCompanyConnection.objects.get(pk=2)
sales = [l.name for l in TallyLedger.objects.filter(connection=conn).exclude(is_customer=True)]
cust = [l.name for l in TallyLedger.objects.filter(connection=conn,is_customer=True)]
print('ALL_NON_CUST:', sales)
print('CUSTOMERS:', cust)