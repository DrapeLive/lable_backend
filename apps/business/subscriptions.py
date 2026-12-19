from datetime import UTC

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException

from .models import CompanySubscription, SubscriptionOrderUsage, SubscriptionPlan

LIMITS = ("agents", "customers", "sub_admins", "items", "orders")


class PlanRestriction(APIException):
    status_code = 409

    def __init__(self, code, **details):
        self.detail = {
            "code": code,
            "detail": "The company's subscription does not allow this operation.",
            **details,
        }


def current_month():
    return timezone.now().astimezone(UTC).date().replace(day=1)


def effective_plan(brand_id, *, lock=False):
    subscriptions = CompanySubscription.objects
    now = timezone.now()
    if lock:
        subscriptions = subscriptions.select_for_update()
    subscription = subscriptions.filter(brand_id=brand_id).first()
    if lock and subscription is None and brand_id and SubscriptionPlan.objects.filter(pk="free").exists():
        subscription, _ = subscriptions.get_or_create(
            brand_id=brand_id, defaults={"plan_id": "free", "starts_at": now},
        )
    if subscription and subscription.starts_at <= now and (
        subscription.ends_at is None or now < subscription.ends_at
    ):
        return SubscriptionPlan.objects.get(pk=subscription.plan_id), subscription
    return SubscriptionPlan.objects.filter(pk=SubscriptionPlan.Code.FREE).first(), subscription


def feature_enabled(brand_id, feature):
    if not brand_id:
        return False
    plan, _ = effective_plan(brand_id)
    # The fixed plans are created by the data migration. Migration-disabled
    # test databases and the legacy schema before seeding have no plan rows.
    return plan is None or getattr(plan, feature)


def require_feature(brand_id, feature):
    if not feature_enabled(brand_id, feature):
        raise PlanRestriction("plan_feature_disabled", feature=feature)


def resource_usage(brand_id, resource, *, dataset_id=None):
    from apps.accounts.models import User
    from apps.agents.models import Agent
    from apps.items.models import Item
    from apps.tally.customer_workflow import company_customers

    from .datasets import operating_context

    if resource == "agents":
        return Agent.objects.filter(
            user__brand_id=brand_id, user__is_active=True, is_active=True,
        ).count()
    if resource == "sub_admins":
        return User.objects.filter(brand_id=brand_id, role="SUB_ADMIN", is_active=True).count()
    if resource == "customers":
        if dataset_id is None:
            dataset_id = operating_context(brand_id).dataset_id
        return company_customers(brand_id).filter(is_active=True, dataset_id=dataset_id).count()
    if resource == "items":
        return Item.objects.filter(brand_id=brand_id, is_deleted=False).count()
    if resource == "orders":
        return SubscriptionOrderUsage.objects.filter(brand_id=brand_id, month=current_month()).count()
    raise ValueError(f"Unknown subscription resource: {resource}")


def require_capacity(brand_id, resource, increase=1, *, dataset_id=None):
    if not brand_id or increase <= 0:
        return
    plan, _ = effective_plan(brand_id, lock=True)
    if plan is None:
        return
    limit = getattr(plan, resource)
    if limit is None:
        return
    used = resource_usage(brand_id, resource, dataset_id=dataset_id)
    if used + increase > limit:
        raise PlanRestriction("plan_limit_reached", resource=resource, limit=limit, used=used)


@transaction.atomic
def record_order_placement(brand_id, order):
    if not brand_id or order.split_from_id:
        return
    if SubscriptionOrderUsage.objects.filter(order_id=order.pk).exists():
        return
    require_capacity(brand_id, "orders")
    SubscriptionOrderUsage.objects.get_or_create(
        order_id=order.pk, defaults={"brand_id": brand_id, "month": current_month()},
    )


def subscription_details(brand_id):
    plan, subscription = effective_plan(brand_id)
    return {
        "plan": plan.code if plan else "free",
        "assigned_plan": subscription.plan_id if subscription else None,
        "starts_at": subscription.starts_at if subscription else None,
        "ends_at": subscription.ends_at if subscription else None,
        "limits": {resource: getattr(plan, resource) if plan else None for resource in LIMITS},
        "usage": {resource: resource_usage(brand_id, resource) for resource in LIMITS},
        "features": {feature: bool(plan and getattr(plan, feature)) for feature in ("tally", "whatsapp")},
    }
