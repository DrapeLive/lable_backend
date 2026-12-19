import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()
from apps.tally.models import TallyLedger,TallyCompanyConnection,TallyLedgerGroup
conn=TallyCompanyConnection.objects.get(pk=2)
# Show all ledgers with group path
for l in TallyLedger.objects.filter(connection=conn).select_related('parent_group'):
    print(f"{l.name:20} is_cust={l.is_customer} grp_path={l.group_path}")