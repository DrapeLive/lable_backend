import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('tally', '0053_financial_checkpoint')]

    operations = [
        migrations.CreateModel(
            name='TallyCustomerSalesLedger',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('customer', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, to='customers.customer')),
                ('ledger', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='tally.tallyledger')),
            ],
        ),
    ]
