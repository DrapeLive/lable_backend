from django.urls import path

from .views import (
    SyncChangesView,
    SyncSnapshotView,
    SyncStateView,
    SyncTicketView,
)

urlpatterns = [
    path("ws-ticket/", SyncTicketView.as_view(), name="sync-ws-ticket"),
    path("changes/", SyncChangesView.as_view(), name="sync-changes"),
    path("snapshot/", SyncSnapshotView.as_view(), name="sync-snapshot"),
    path("state/", SyncStateView.as_view(), name="sync-state"),
]
