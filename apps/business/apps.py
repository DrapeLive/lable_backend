from django.apps import AppConfig
from django.conf import settings
from corsheaders.signals import check_request_enabled


def allow_platform_console(sender, request, **kwargs):
    return (
        request.path_info.startswith("/api/platform/")
        and request.headers.get("Origin") in settings.PLATFORM_CONSOLE_ORIGINS
    )


class BusinessConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.business'

    def ready(self):
        check_request_enabled.connect(allow_platform_console, dispatch_uid="business.platform_console_cors")
