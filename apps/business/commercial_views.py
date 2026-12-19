from contextlib import ExitStack

from django.db import transaction
from rest_framework.exceptions import APIException

from .datasets import COMMERCIAL_PROTOCOL, commercial_operation


class WorkspaceChanged(APIException):
    status_code = 409
    default_detail = "Commercial workspace changed. Refresh before retrying."

    def __init__(self, detail):
        super().__init__(detail)
        self.detail["current_workspace"] = detail["current_workspace"]


def check_workspace(request, context):
    expected = request.headers.get("X-StockFlow-Workspace")
    if context.managed and request.headers.get("X-StockFlow-Commercial-Protocol") != str(COMMERCIAL_PROTOCOL):
        raise WorkspaceChanged({
            "code": "commercial_protocol_required", "detail": "Update to the supported commercial protocol.",
            "current_workspace": context.metadata(),
        })
    if (context.managed or expected is not None) and expected != f"{context.brand_id}:{context.event_scope or 'closed'}":
        raise WorkspaceChanged({
            "code": "workspace_revision_mismatch", "detail": "Refresh the workspace before retrying.",
            "current_workspace": context.metadata(),
        })


class CommercialWriteMixin:
    """Start the commercial transaction after DRF authenticates the caller."""

    commercial_lane = None

    def commercial_scope(self, request):
        return commercial_operation(self.commercial_brand(request), lane=self.commercial_lane)

    def commercial_brand(self, request):
        return request.user.brand_id

    def commercial_write(self, request):
        return request.method not in ("GET", "HEAD", "OPTIONS")

    def workspace_precondition(self, request):
        return request.method not in ("GET", "HEAD", "OPTIONS")

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if self.commercial_write(request):
            self._commercial_locked = self._commercial_stack.enter_context(
                self.commercial_scope(request)
            )
            if self.workspace_precondition(request):
                check_workspace(request, self._commercial_locked)

    def dispatch(self, request, *args, **kwargs):
        with ExitStack() as stack:
            self._commercial_stack = stack
            response = super().dispatch(request, *args, **kwargs)
            if hasattr(self, "_commercial_locked") and response.status_code >= 400:
                transaction.set_rollback(True)
            return response
