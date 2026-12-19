from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("business", "0001_initial"),
        ("items", "0011_item_category_and_fabric"),
        ("tally", "0016_test_import_configuration"),
    ]

    operations = [
        migrations.CreateModel(
            name="TallyStockMaster",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("external_id", models.CharField(max_length=255)),
                ("name", models.CharField(max_length=255)),
                ("hsn", models.CharField(blank=True, default="", max_length=32)),
                ("unit", models.CharField(blank=True, default="", max_length=50)),
                ("gst_classification", models.CharField(blank=True, default="", max_length=100)),
                ("parent_group", models.CharField(blank=True, default="", max_length=255)),
                ("verified_at", models.DateTimeField(blank=True, null=True)),
                ("last_seen_at", models.DateTimeField()),
                ("raw_xml", models.TextField(blank=True, default="")),
                ("raw_json", models.JSONField(blank=True, null=True)),
                ("company", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="tally_stock_masters", to="business.brand")),
                ("connection", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="stock_masters", to="tally.tallycompanyconnection")),
            ],
            options={
                "ordering": ["name"],
            },
        ),
        migrations.CreateModel(
            name="TallyStockMasterConfiguration",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("category", models.CharField(blank=True, default="", max_length=100)),
                ("description", models.CharField(max_length=255)),
                ("hsn", models.CharField(max_length=32)),
                ("unit", models.CharField(max_length=50)),
                ("verified_tally_identity", models.CharField(blank=True, default="", max_length=255)),
                ("mapping_status", models.CharField(choices=[("MAPPING_REQUIRED", "Mapping required"), ("UNVERIFIED", "Unverified"), ("VERIFIED", "Verified"), ("DISABLED", "Disabled")], default="MAPPING_REQUIRED", max_length=24)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("company", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="tally_stock_configurations", to="business.brand")),
                ("connection", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="stock_configurations", to="tally.tallycompanyconnection")),
                ("item", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="tally_stock_configurations", to="items.item")),
                ("verified_stock_master", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="configurations", to="tally.tallystockmaster")),
            ],
            options={
                "ordering": ["connection_id", "category", "description"],
            },
        ),
        migrations.AddConstraint(
            model_name="tallystockmaster",
            constraint=models.UniqueConstraint(fields=("connection", "external_id"), name="uniq_tally_stock_master_connection_external"),
        ),
        migrations.AddIndex(
            model_name="tallystockmaster",
            index=models.Index(fields=["company", "name"], name="tally_stock_company_name_idx"),
        ),
        migrations.AddIndex(
            model_name="tallystockmaster",
            index=models.Index(fields=["connection", "name"], name="tally_stock_conn_name_idx"),
        ),
        migrations.AddConstraint(
            model_name="tallystockmasterconfiguration",
            constraint=models.UniqueConstraint(condition=models.Q(("item__isnull", False), ("is_active", True)), fields=("connection", "item"), name="uniq_active_stock_config_connection_item"),
        ),
        migrations.AddConstraint(
            model_name="tallystockmasterconfiguration",
            constraint=models.UniqueConstraint(condition=models.Q(("category__gt", ""), ("is_active", True), ("item__isnull", True)), fields=("connection", "category"), name="uniq_active_stock_config_connection_category"),
        ),
        migrations.AddConstraint(
            model_name="tallystockmasterconfiguration",
            constraint=models.UniqueConstraint(condition=models.Q(("category", ""), ("is_active", True), ("item__isnull", True)), fields=("connection",), name="uniq_active_stock_config_connection_default"),
        ),
        migrations.AddIndex(
            model_name="tallystockmasterconfiguration",
            index=models.Index(fields=["company", "connection", "mapping_status"], name="tally_stock_company_conn_status_idx"),
        ),
        migrations.AddIndex(
            model_name="tallystockmasterconfiguration",
            index=models.Index(fields=["connection", "category", "is_active"], name="tally_stock_conn_cat_active_idx"),
        ),
    ]
