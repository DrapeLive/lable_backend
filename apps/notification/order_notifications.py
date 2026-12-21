from apps.accounts.models import User
from apps.accounts.permissions import SCOPED_BUSINESSES


AGENT_ORDER_PLACED = "agent_order_placed"
AGENT_ORDER_TITLE = "New Order Received"


def eligible_order_admins(company_id):
    return User.objects.filter(
        brand_id=company_id, role="ADMIN", is_active=True, is_superuser=False,
    ).exclude(business__in=SCOPED_BUSINESSES)


def designated_order_admin_id(company_id):
    return (
        eligible_order_admins(company_id)
        .filter(order_notification_companies__pk=company_id, order_notification_companies__is_active=True)
        .values_list("id", flat=True)
        .first()
    )
