from django.contrib import admin
from .models import Agent

from apps.business.admin import TenantReferenceAdmin


@admin.register(Agent)
class AgentAdmin(TenantReferenceAdmin):
    owner_lookup = "user__brand_id"
