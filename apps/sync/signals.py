from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from .events import defer_publication_changes, record_change


def _emit(company_id, entity, entity_id, action, scope="company", *, dataset_id=None):
    if entity_id is None:
        return
    record_change(company_id, entity, entity_id, action, scope=scope, dataset_id=dataset_id)


def _customer_scope(customer):
    return f"agent:{customer.agent_id}" if customer.agent_id else "company"


def _customer_company(customer):
    if customer.company_id:
        return customer.company_id
    if customer.agent_id and customer.agent.user.brand_id:
        return customer.agent.user.brand_id
    return 0


def _order_scope(order):
    return f"agent:{order.agent_id}" if order.agent_id else "company"


def _order_company(order):
    if order.customer.company_id:
        return order.customer.company_id
    if order.customer.agent_id and order.customer.agent.user.brand_id:
        return order.customer.agent.user.brand_id
    if order.agent_id and order.agent.user.brand_id:
        return order.agent.user.brand_id
    return 0


def _item_company(item):
    return item.brand_id or 0


@receiver(post_save, sender="items.ItemCategory")
@receiver(post_delete, sender="items.ItemCategory")
def item_category_changed(sender, instance, raw=False, **kwargs):
    if not raw and instance.brand_id:
        _emit(instance.brand_id, "item_category", instance.pk, "invalidated")


@receiver(post_save, sender="transports.Transport")
@receiver(post_delete, sender="transports.Transport")
def shared_reference_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    from apps.business.models import Brand

    entity = "transport"
    # These two reference tables are already shared by the read APIs. Publish only
    # the invalidation, with one cursor in each Brand's existing feed.
    for brand_id in Brand.objects.filter(is_active=True).values_list("pk", flat=True).order_by("pk").iterator():
        _emit(brand_id, entity, 0, "invalidated")
    _emit(0, entity, 0, "invalidated")


@receiver(post_save, sender="tally.TallyFleetState")
def fleet_pause_changed(sender, instance, created, raw=False, update_fields=None, **kwargs):
    # Installation entries also track frequent provider windows. Pause changes
    # cover lifecycle transitions without publishing a message for every read.
    if not raw and (created or update_fields and "pause" in update_fields):
        connection = instance.connection
        with transaction.atomic(), defer_publication_changes(connection.company_id):
            _emit(connection.company_id, "tally_status", connection.pk, "updated", "administrators",
                  dataset_id=connection.dataset_id)


@receiver(post_save, sender="tally.TallyCompanyConnection")
def accounting_preferences_changed(sender, instance, created, raw=False, update_fields=None, **kwargs):
    fields = {"sales_rules", "accounting_config", "accounting_config_state", "auto_invoice_sync_enabled"}
    if not raw and not created and update_fields and fields.intersection(update_fields):
        _accounting_configuration(instance)


@receiver(post_save, sender="tally.TallyMappingRule")
@receiver(post_delete, sender="tally.TallyMappingRule")
@receiver(post_save, sender="tally.TallyTaxLedgerRule")
@receiver(post_delete, sender="tally.TallyTaxLedgerRule")
@receiver(post_save, sender="tally.TallyStockMasterConfiguration")
@receiver(post_delete, sender="tally.TallyStockMasterConfiguration")
def accounting_mapping_changed(sender, instance, raw=False, **kwargs):
    if not raw:
        _accounting_configuration(instance.connection)


def _accounting_configuration(connection):
    with transaction.atomic(), defer_publication_changes(connection.company_id):
        _emit(connection.company_id, "tally_configuration", connection.pk, "updated", "administrators",
              dataset_id=connection.dataset_id)


@receiver(pre_save, sender="customers.Customer")
def customer_pre_save(sender, instance, raw=False, **kwargs):
    if raw or not instance.pk:
        return
    locked = instance.__dict__.pop("_sync_before_publication", None)
    if locked is not None:
        instance._sync_old_agent_id, instance._sync_old_company_id, instance._sync_old_name = locked
        return
    old = sender.objects.filter(pk=instance.pk).values("agent_id", "company_id", "name").first()
    if old:
        instance._sync_old_agent_id = old["agent_id"]
        instance._sync_old_company_id = old["company_id"]
        instance._sync_old_name = old["name"]


@receiver(post_save, sender="customers.Customer")
def customer_post_save(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw:
        return
    scope = _customer_scope(instance)
    company = _customer_company(instance)
    action = "created" if created else "updated"
    if not created and (not instance.is_active or (
        instance.source == "TALLY" and instance.import_status not in ("ACTIVE", "MISSING")
    )):
        # Reach the previous agent even when the current row is no longer visible.
        # MISSING imported customers remain eligible under the existing access rule.
        action = "invalidated"
    _emit(company, "customer", instance.pk, action, scope, dataset_id=instance.dataset_id)
    if (not created and (update_fields is None or "name" in update_fields)
            and getattr(instance, "_sync_old_name", instance.name) != instance.name):
        _emit(company, "order_customer_label", instance.pk, "updated", dataset_id=instance.dataset_id)
    old_agent = getattr(instance, "_sync_old_agent_id", instance.agent_id)
    old_company = getattr(instance, "_sync_old_company_id", instance.company_id)
    old_scope = f"agent:{old_agent}" if old_agent else "company"
    old_company = old_company or company
    if old_scope != scope or old_company != company:
        _emit(old_company, "customer", instance.pk, "invalidated", old_scope, dataset_id=instance.dataset_id)


@receiver(post_delete, sender="customers.Customer")
def customer_post_delete(sender, instance, **kwargs):
    _emit(_customer_company(instance), "customer", instance.pk, "deleted", _customer_scope(instance),
          dataset_id=instance.dataset_id)


@receiver(post_save, sender="tally.TallyAgentGroupAssignment")
@receiver(post_delete, sender="tally.TallyAgentGroupAssignment")
def group_assignment_changed(sender, instance, raw=False, **kwargs):
    if raw:
        return
    from apps.tally.models import TallyLedgerGroup

    group = TallyLedgerGroup.objects.filter(pk=instance.group_id, company_id=instance.company_id).values(
        "connection__dataset_id").first()
    if group is not None:
        _emit(instance.company_id, "ledger_group", instance.group_id, "updated", "administrators",
              dataset_id=group["connection__dataset_id"])


@receiver(pre_save, sender="orders.Order")
def order_pre_save(sender, instance, raw=False, **kwargs):
    if raw or not instance.pk:
        return
    old = sender.objects.select_related("customer__agent__user", "agent__user").filter(pk=instance.pk).first()
    if old:
        instance._sync_old_company_id = _order_company(old)
        instance._sync_old_agent_id = old.agent_id


@receiver(post_save, sender="orders.Order")
def order_post_save(sender, instance, created, raw=False, **kwargs):
    if raw:
        return
    scope = _order_scope(instance)
    company = _order_company(instance)
    _emit(company, "order", instance.pk, "created" if created else "updated", scope, dataset_id=instance.dataset_id)
    old_agent = getattr(instance, "_sync_old_agent_id", instance.agent_id)
    old_company = getattr(instance, "_sync_old_company_id", company)
    old_scope = f"agent:{old_agent}" if old_agent else "company"
    if old_scope != scope or old_company != company:
        _emit(old_company, "order", instance.pk, "invalidated", old_scope, dataset_id=instance.dataset_id)


@receiver(post_delete, sender="orders.Order")
def order_post_delete(sender, instance, **kwargs):
    _emit(_order_company(instance), "order", instance.pk, "deleted", _order_scope(instance),
          dataset_id=instance.dataset_id)


@receiver(post_save, sender="orders.OrderItem")
def order_item_post_save(sender, instance, created, raw=False, **kwargs):
    if raw:
        return
    order = instance.order
    _emit(
        _order_company(order),
        "order",
        order.pk,
        "created" if created else "updated",
        _order_scope(order),
        dataset_id=order.dataset_id,
    )


@receiver(post_delete, sender="orders.OrderItem")
def order_item_post_delete(sender, instance, **kwargs):
    order = instance.order
    _emit(_order_company(order), "order", order.pk, "updated", _order_scope(order), dataset_id=order.dataset_id)


@receiver(post_save, sender="orders.DispatchInvoice")
def dispatch_post_save(sender, instance, created, raw=False, **kwargs):
    if raw:
        return
    order = instance.original_order
    _emit(
        _order_company(order),
        "order",
        order.pk,
        "created" if created else "updated",
        _order_scope(order),
        dataset_id=instance.dataset_id,
    )


@receiver(post_delete, sender="orders.DispatchInvoice")
def dispatch_post_delete(sender, instance, **kwargs):
    order = instance.original_order
    _emit(_order_company(order), "order", order.pk, "updated", _order_scope(order), dataset_id=instance.dataset_id)


@receiver(post_save, sender="tally.TallySyncRequest")
@receiver(post_save, sender="tally.TallySyncRun")
def tally_status_saved(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if not raw and (created or (update_fields and "status" in update_fields)):
        _emit(instance.company_id, "tally_status", instance.connection_id, "updated", "administrators",
              dataset_id=instance.connection.dataset_id)


@receiver(post_save, sender="tally.TallyInvoiceSyncJob")
def invoice_execution_changed(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if not raw and (created or update_fields and {"status", "voucher_state"}.intersection(update_fields)):
        with transaction.atomic(), defer_publication_changes(instance.company_id):
            _emit(instance.company_id, "invoice", instance.connection_id, "updated", "administrators",
                  dataset_id=instance.connection.dataset_id)


@receiver(pre_save, sender="items.Item")
def item_pre_save(sender, instance, raw=False, update_fields=None, **kwargs):
    if not raw and instance.pk and (update_fields is None or {"brand", "brand_id"} & update_fields):
        original = sender.objects.filter(pk=instance.pk).values("brand_id").first()
        if original:
            instance._sync_old_brand_id = original["brand_id"] or 0


@receiver(post_save, sender="items.Item")
def item_post_save(sender, instance, created, raw=False, **kwargs):
    if raw:
        return
    company = _item_company(instance)
    _emit(
        company,
        "item",
        instance.pk,
        "created" if created else "updated",
    )
    previous = instance.__dict__.pop("_sync_old_brand_id", company)
    if previous != company:
        _emit(previous, "item", instance.pk, "invalidated")


@receiver(post_delete, sender="items.Item")
def item_post_delete(sender, instance, **kwargs):
    _emit(_item_company(instance), "item", instance.pk, "deleted")


@receiver(post_save, sender="items.ItemVariant")
def variant_post_save(sender, instance, created, raw=False, **kwargs):
    if raw:
        return
    _emit(
        _item_company(instance.item),
        "item_variant",
        instance.pk,
        "created" if created else "updated",
    )


@receiver(post_delete, sender="items.ItemVariant")
def variant_post_delete(sender, instance, **kwargs):
    _emit(_item_company(instance.item), "item_variant", instance.pk, "deleted")
    _emit(_item_company(instance.item), "item", instance.item_id, "updated")


@receiver(post_save, sender="items.ItemVariantSize")
def size_post_save(sender, instance, created, raw=False, **kwargs):
    if raw:
        return
    _emit(
        _item_company(instance.item_variant.item),
        "inventory",
        instance.pk,
        "created" if created else "updated",
    )


@receiver(post_delete, sender="items.ItemVariantSize")
def size_post_delete(sender, instance, **kwargs):
    _emit(_item_company(instance.item_variant.item), "inventory", instance.pk, "deleted")
    _emit(_item_company(instance.item_variant.item), "item", instance.item_variant.item_id, "updated")


@receiver(post_save, sender="agents.Agent")
def agent_post_save(sender, instance, created, raw=False, **kwargs):
    if raw:
        return
    _emit(
        instance.user.brand_id or 0,
        "agent",
        instance.pk,
        "created" if created else "updated",
        "administrators",
    )


@receiver(post_delete, sender="agents.Agent")
def agent_post_delete(sender, instance, **kwargs):
    _emit(instance.user.brand_id or 0, "agent", instance.pk, "deleted", "administrators")


@receiver(pre_save, sender="accounts.User")
def agent_account_before_save(sender, instance, update_fields=None, raw=False, **kwargs):
    if raw or not instance.pk or instance.role != "AGENT":
        return
    if update_fields is None or {"is_active", "username", "display_name"}.intersection(update_fields):
        instance._sync_old_agent_account = sender.objects.filter(pk=instance.pk).values_list(
            "username", "display_name", "is_active",
        ).first()


@receiver(post_save, sender="accounts.User")
def agent_account_updated(sender, instance, created, update_fields=None, raw=False, **kwargs):
    previous = instance.__dict__.pop("_sync_old_agent_account", None)
    if raw or created or previous is None:
        return
    username_changed = (update_fields is None or "username" in update_fields) and previous[0] != instance.username
    if not (username_changed
            or ((update_fields is None or "display_name" in update_fields) and previous[1] != instance.display_name)
            or ((update_fields is None or "is_active" in update_fields) and previous[2] != instance.is_active)):
        return
    from apps.agents.models import Agent

    agent_id = Agent.objects.filter(user=instance).values_list("pk", flat=True).first()
    _emit(instance.brand_id or 0, "agent", agent_id, "updated", "administrators")
    if username_changed and agent_id:
        _emit(instance.brand_id or 0, "agent_label", agent_id, "updated", f"agent:{agent_id}")


@receiver(post_save, sender="agents.AgentItem")
def agent_item_post_save(sender, instance, created, raw=False, **kwargs):
    if raw:
        return
    _emit(
        instance.agent.user.brand_id or 0,
        "agent_item",
        instance.pk,
        "created" if created else "updated",
        f"agent:{instance.agent_id}",
    )
    _emit(instance.agent.user.brand_id or 0, "catalogue_access", instance.variant.item_id, "updated",
          f"agent:{instance.agent_id}")


@receiver(post_delete, sender="agents.AgentItem")
def agent_item_post_delete(sender, instance, **kwargs):
    _emit(
        instance.agent.user.brand_id or 0,
        "agent_item",
        instance.pk,
        "deleted",
        f"agent:{instance.agent_id}",
    )
    _emit(instance.agent.user.brand_id or 0, "catalogue_access", instance.variant.item_id, "invalidated",
          f"agent:{instance.agent_id}")
