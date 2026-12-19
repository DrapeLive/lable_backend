from django.db.models import BigIntegerField, Case, Exists, OuterRef, Q, When
from django.db.models.functions import Cast

from apps.accounts.permissions import OPERATOR_ROLES, admin_business
from apps.business.datasets import actor_context

from .events import COMMERCIAL_ENTITIES


def visible_changes(queryset, user, agent_id, context=None):
    context = context if context is not None else actor_context(user)
    user_scope = f"user:{user.pk}"
    queryset = queryset.exclude(Q(entity="order_read") & ~Q(scope=user_scope))
    admin = user.role in OPERATOR_ROLES
    scopes = ["company", f"agent:{agent_id}"] if agent_id else ["company"]
    permanent = ~Q(entity__in=COMMERCIAL_ENTITIES)
    if not admin:
        permanent &= Q(scope__in=scopes)
    if not context.available or (not admin and not agent_id):
        return queryset.filter(permanent)

    commercial = Q(entity__in=COMMERCIAL_ENTITIES, commercial_scope=context.event_scope)
    own_read_status = commercial & Q(entity="order_read", scope=user_scope)
    financial = Q(entity="financial", scope="company") & commercial
    financial_invalidation = financial & Q(entity_id="0")
    master_topics = ("ledger_group", "ledger_master")
    master_invalidation = Q(entity__in=master_topics, scope="company", entity_id="0") & commercial
    business = admin_business(user)
    if admin and not business:
        return queryset.filter(permanent | commercial)

    from apps.orders.views import readable_orders, tenant_orders
    from apps.tally.customer_workflow import authorized_customers

    object_id = Case(
        When(entity_id__regex=r"^[0-9]{1,18}$", then=Cast("entity_id", BigIntegerField())),
        output_field=BigIntegerField(),
    )
    queryset = queryset.alias(commercial_object_id=object_id)
    renamed_customer_orders = readable_orders(user, tenant_orders(user)).filter(customer_id=OuterRef("commercial_object_id"))
    queryset = queryset.alias(commercial_order_customer_visible=Exists(renamed_customer_orders))
    order_label = commercial & Q(entity="order_customer_label", commercial_order_customer_visible=True)
    orders = tenant_orders(user).filter(pk=OuterRef("commercial_object_id"))
    if admin:
        orders = orders.filter(Q(status="DRAFT", created_by=user) | (~Q(status="DRAFT") & Q(items__item_type=business)))
        eligible = (Q(entity="customer") | Q(entity="order", commercial_order_visible=True)
                    | Q(entity__in=("invoice", "tally_status", "tally_configuration", "supplier", "voucher_summary", *master_topics),
                        scope="administrators"))
        financial_invalidation = financial
    else:
        orders = orders.filter(agent_id=agent_id)
        customers = authorized_customers(user).filter(pk=OuterRef("commercial_object_id"))
        queryset = queryset.alias(commercial_customer_visible=Exists(customers))
        financial_invalidation |= financial & Q(commercial_customer_visible=True)
        eligible = (Q(entity="customer", commercial_customer_visible=True) | Q(entity="order", commercial_order_visible=True)
                    | Q(action__in=("deleted", "invalidated")))
        commercial &= Q(scope=f"agent:{agent_id}")
    queryset = queryset.alias(commercial_order_visible=Exists(orders))
    return queryset.filter(permanent | financial_invalidation | master_invalidation | own_read_status | order_label | (commercial & eligible))
