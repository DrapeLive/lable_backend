from django.contrib import admin
from apps.tally.customer_workflow import authorized_customers
from .models import Customer


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    def get_queryset(self, request):
        return authorized_customers(request.user, include_inactive=True)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
