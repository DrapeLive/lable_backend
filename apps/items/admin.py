from django.contrib import admin
from .models import Item

from apps.business.admin import TenantReferenceAdmin


@admin.register(Item)
class ItemAdmin(TenantReferenceAdmin):
    owner_lookup = "brand_id"
