from time import time

from celery import shared_task
from django.conf import settings
from django.db import transaction

from apps.accounts.models import SessionMarker

from .events import flush_publication_changes
from .models import PendingPublicationChanges, SyncChange, SyncSequence


@shared_task
def prune_sync_changes_task():
    SessionMarker.objects.filter(expires_at__lt=int(time())).delete()
    companies = PendingPublicationChanges.objects.order_by("company_id").values_list("company_id", flat=True).distinct()
    for company_id in companies:
        flush_publication_changes(company_id)
    retention = settings.SYNC_RETENTION_EVENTS
    if retention <= 0:
        return 0
    deleted_total = 0
    for row in SyncSequence.objects.all().iterator():
        cutoff = row.next_seq - retention - 1
        if cutoff <= row.pruned_through_seq:
            continue
        with transaction.atomic():
            deleted, _ = SyncChange.objects.filter(
                company_id=row.company_id, seq__lte=cutoff
            ).delete()
            SyncSequence.objects.filter(pk=row.pk).update(
                pruned_through_seq=cutoff
            )
        deleted_total += deleted
    return deleted_total
