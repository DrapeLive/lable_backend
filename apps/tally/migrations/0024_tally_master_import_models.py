from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("business", "0003_brand_deactivated_at_brand_is_active"),
        ("tally", "0023_alter_tallyledgersyncjob_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="tallystockmaster",
            name="guid",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="tallystockmaster",
            name="alter_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.CreateModel(
            name="TallyStockGroup",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("external_id", models.CharField(max_length=255)),
                ("name", models.CharField(max_length=255)),
                ("parent_external_id", models.CharField(blank=True, default="", max_length=255)),
                ("path", models.CharField(blank=True, default="", max_length=1000)),
                ("depth", models.PositiveIntegerField(default=0)),
                ("guid", models.CharField(blank=True, default="", max_length=255)),
                ("last_seen_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "company",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="tally_stock_groups",
                        to="business.brand",
                    ),
                ),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="stock_groups",
                        to="tally.tallycompanyconnection",
                    ),
                ),
            ],
            options={"ordering": ["path", "name"]},
        ),
        migrations.CreateModel(
            name="TallyUnitOfMeasure",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("external_id", models.CharField(max_length=255)),
                ("name", models.CharField(max_length=255)),
                ("formal_name", models.CharField(blank=True, default="", max_length=255)),
                ("decimal_places", models.PositiveIntegerField(default=0)),
                ("guid", models.CharField(blank=True, default="", max_length=255)),
                ("last_seen_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "company",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="tally_units_of_measure",
                        to="business.brand",
                    ),
                ),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="units_of_measure",
                        to="tally.tallycompanyconnection",
                    ),
                ),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.CreateModel(
            name="TallyVoucherType",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("external_id", models.CharField(max_length=255)),
                ("name", models.CharField(max_length=255)),
                ("numbering_method", models.CharField(blank=True, default="", max_length=100)),
                ("prefix", models.CharField(blank=True, default="", max_length=100)),
                ("suffix", models.CharField(blank=True, default="", max_length=100)),
                ("starting_number", models.IntegerField(default=0)),
                ("width_of_number", models.IntegerField(default=0)),
                ("prevent_duplicates", models.BooleanField(default=False)),
                ("is_inventory_voucher", models.BooleanField(default=False)),
                ("guid", models.CharField(blank=True, default="", max_length=255)),
                ("last_seen_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "company",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="tally_voucher_types",
                        to="business.brand",
                    ),
                ),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="voucher_types",
                        to="tally.tallycompanyconnection",
                    ),
                ),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.AddConstraint(
            model_name="tallystockgroup",
            constraint=models.UniqueConstraint(
                fields=("connection", "external_id"),
                name="uniq_tally_stock_group_connection_external",
            ),
        ),
        migrations.AddConstraint(
            model_name="tallyunitofmeasure",
            constraint=models.UniqueConstraint(
                fields=("connection", "external_id"),
                name="uniq_tally_unit_connection_external",
            ),
        ),
        migrations.AddConstraint(
            model_name="tallyvouchertype",
            constraint=models.UniqueConstraint(
                fields=("connection", "external_id"),
                name="uniq_tally_voucher_type_connection_external",
            ),
        ),
        migrations.AddIndex(
            model_name="tallystockgroup",
            index=models.Index(fields=["company", "name"], name="tally_stock_company_name_idx"),
        ),
        migrations.AddIndex(
            model_name="tallystockgroup",
            index=models.Index(fields=["connection", "name"], name="tally_stock_conn_name_idx"),
        ),
        migrations.AddIndex(
            model_name="tallyunitofmeasure",
            index=models.Index(fields=["company", "name"], name="tally_unit_company_name_idx"),
        ),
        migrations.AddIndex(
            model_name="tallyunitofmeasure",
            index=models.Index(fields=["connection", "name"], name="tally_unit_conn_name_idx"),
        ),
        migrations.AddIndex(
            model_name="tallyvouchertype",
            index=models.Index(fields=["company", "name"], name="tally_vch_company_name_idx"),
        ),
        migrations.AddIndex(
            model_name="tallyvouchertype",
            index=models.Index(fields=["connection", "name"], name="tally_vch_conn_name_idx"),
        ),
    ]
