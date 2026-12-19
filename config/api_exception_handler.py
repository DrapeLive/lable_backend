"""API-wide DRF exception handler that guarantees JSON error responses.

DRF delegates unexpected (non-DRF) exceptions back to Django, which renders
an HTML error page -- a full debug page when DEBUG is enabled.  API clients
such as the Tally connector must always receive JSON: an HTML debug page in
an error body is unusable to them and used to be stored verbatim in the
connector's activity history.
"""

import logging

from rest_framework.response import Response
from rest_framework.views import exception_handler

logger = logging.getLogger("config.api")


def api_exception_handler(exc, context):
    response = exception_handler(exc, context)
    if response is not None:
        # DRF-known errors (APIException subclasses, Http404, PermissionDenied)
        # are already formatted as JSON with the right status code.
        return response

    request = (context or {}).get("request")
    view = (context or {}).get("view")
    logger.error("Unhandled API exception method=%s view=%s error_type=%s",
                 getattr(request, "method", "UNKNOWN"), type(view).__name__, type(exc).__name__)
    return Response(
        {"detail": "A server error occurred. Check the server logs for details."},
        status=500,
    )
