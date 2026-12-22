from .settings import *  # noqa

# Tests always use local media storage, even if the developer's .env enables S3.
STORAGES = {
    **STORAGES,
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
}

SECURE_SSL_REDIRECT = False

CHANNEL_LAYERS = {
    "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}
}
CACHES["realtime"] = {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
SYNC_REALTIME_ENABLED = True
TALLY_RULE_ENGINE_ENABLED = False

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}

MIGRATION_MODULES = {
    app: None
    for app in (
        "accounts",
        "agents",
        "customers",
        "items",
        "orders",
        "dashboard",
        "admins",
        "business",
        "notification",
        "tally",
        "transports",
        "sync",
    )
}
