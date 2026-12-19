from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0006_user_pin")]

    operations = [
        migrations.CreateModel(
            name="SessionMarker",
            fields=[
                ("key", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("expires_at", models.PositiveBigIntegerField(db_index=True)),
            ],
        ),
    ]
