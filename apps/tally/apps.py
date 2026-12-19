from django.apps import AppConfig


class TallyConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.tally"
    verbose_name = "Tally Integration"

    def ready(self):
        from . import incident_signals  # noqa: F401
