from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.core import signing
from django.http import Http404
from django.utils.cache import patch_cache_control
from django.views.static import serve

from .models import Item


SIGNING_SALT = "stockflow.variant-media.v1"
MEDIA_LINK_MAX_AGE = 7 * 24 * 60 * 60


def _protected(path):
    parts = path.split("/", 2)
    if len(parts) != 3 or parts[0] != "items" or not parts[1].isascii() or not parts[1].isdecimal():
        return False
    if len(parts[1]) > 18:
        return False
    return Item.objects.filter(pk=parts[1], brand__range_protocol_required=True).exists()


def variant_media_url(request, url):
    if request is None or not url:
        return url
    absolute = request.build_absolute_uri(url)
    parts = urlsplit(absolute)
    media_root = settings.MEDIA_URL
    if parts.netloc != request.get_host() or not parts.path.startswith(media_root):
        return absolute
    filename = parts.path.removeprefix(media_root)
    if not _protected(filename):
        return absolute
    query = dict(parse_qsl(parts.query))
    query["access"] = signing.dumps(filename, salt=SIGNING_SALT)
    return urlunsplit(parts._replace(query=urlencode(query)))


def serve_variant_media(request, path):
    protected = _protected(path)
    if protected:
        try:
            authorized_path = signing.loads(
                request.GET.get("access", ""), salt=SIGNING_SALT, max_age=MEDIA_LINK_MAX_AGE,
            )
        except signing.BadSignature as exc:
            raise Http404 from exc
        if authorized_path != path:
            raise Http404
    response = serve(request, path, document_root=settings.MEDIA_ROOT)
    if protected:
        patch_cache_control(response, private=True, max_age=3600)
    else:
        patch_cache_control(response, public=True, max_age=31536000, immutable=True)
    return response
