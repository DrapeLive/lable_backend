import logging
import mimetypes
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.core import signing
from django.core.files.storage import FileSystemStorage, default_storage
from django.http import FileResponse, Http404
from django.utils.cache import patch_cache_control
from django.views.static import serve

from .models import Item


logger = logging.getLogger(__name__)

SIGNING_SALT = "stockflow.variant-media.v1"
MEDIA_LINK_MAX_AGE = 7 * 24 * 60 * 60


def _protected(path):
    parts = path.split("/", 2)
    if len(parts) != 3 or parts[0] != "items" or not parts[1].isascii() or not parts[1].isdecimal():
        return False
    if len(parts[1]) > 18:
        return False
    return Item.objects.filter(pk=parts[1], brand__range_protocol_required=True).exists()


def _hostname(value):
    if not value:
        return None
    try:
        return urlsplit(value if "://" in value else f"//{value}").hostname
    except ValueError:
        return None


def _is_storage_host(host):
    if not host:
        return False
    endpoint_host = _hostname(getattr(settings, "TIGRIS_ENDPOINT_URL", ""))
    if not endpoint_host:
        return False
    return host == endpoint_host or host.endswith(f".{endpoint_host}")


def media_key(value, request=None):
    """Resolve a stored media value to a storage key.

    Accepts an object key, a legacy ``/media/...`` path, or a full storage URL
    (including presigned S3/Tigris URLs). Returns ``None`` for absolute URLs
    that do not belong to this application or its configured object storage,
    so external URLs can be passed through untouched.
    """
    if not value:
        return ""
    if hasattr(value, "name"):
        value = value.name or ""
    raw = str(value)
    if not raw:
        return ""

    if raw.startswith("//"):
        raw = f"https:{raw}"
    is_absolute = raw.startswith(("http://", "https://"))
    parts = urlsplit(raw)
    if is_absolute:
        host = parts.hostname
        request_host = _hostname(request.get_host()) if request is not None else None
        if host != request_host and not _is_storage_host(host):
            return None
    path = unquote(parts.path if is_absolute else raw.split("?", 1)[0])

    media_prefix = settings.MEDIA_URL or "/media/"
    if path.startswith(media_prefix):
        return path[len(media_prefix):].lstrip("/")

    if is_absolute:
        bucket = getattr(settings, "TIGRIS_BUCKET_NAME", "")
        if bucket:
            bucket_prefix = f"/{bucket}/"
            if path.startswith(bucket_prefix):
                return path[len(bucket_prefix):]
        return path.lstrip("/")

    return path.lstrip("/")


def media_url_for_key(request, key):
    """Return an absolute URL for a storage key using the active storage."""
    if not key:
        return key
    if _protected(key):
        path = f"{settings.MEDIA_URL}{quote(key, safe='/')}"
        absolute = request.build_absolute_uri(path) if request is not None else path
        parts = urlsplit(absolute)
        query = dict(parse_qsl(parts.query))
        query["access"] = signing.dumps(key, salt=SIGNING_SALT)
        return urlunsplit(parts._replace(query=urlencode(query)))
    url = default_storage.url(key)
    if request is not None:
        return request.build_absolute_uri(url)
    return url


def variant_media_url(request, value):
    if not value:
        return value
    if request is None:
        if hasattr(value, "url"):
            return value.url
        raw = str(value)
        if raw.startswith(("http://", "https://", "//", "/")):
            return raw
        return default_storage.url(raw)

    key = media_key(value, request)
    if key is None:
        return value.url if hasattr(value, "url") else str(value)
    if not key:
        return value.url if hasattr(value, "url") else str(value)
    return media_url_for_key(request, key)


def delete_storage_file(storage, name):
    """Delete a stored object without relying on local filesystem paths."""
    if not name:
        return
    try:
        storage.delete(name)
    except Exception:
        logger.warning("Failed to delete media object %r", name, exc_info=True)


def _valid_media_path(path):
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _open_remote_media(storage, path):
    try:
        return storage.open(path, "rb")
    except FileNotFoundError as exc:
        raise Http404 from exc
    except OSError as exc:
        raise Http404 from exc
    except Exception as exc:
        response = getattr(exc, "response", None) or {}
        code = str(response.get("Error", {}).get("Code", ""))
        if code in {"NoSuchKey", "NotFound", "404"}:
            raise Http404 from exc
        logger.exception("Failed to read media object %r from storage", path)
        raise


def serve_variant_media(request, path):
    if not _valid_media_path(path):
        raise Http404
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

    storage = default_storage
    if isinstance(storage, FileSystemStorage):
        response = serve(request, path, document_root=settings.MEDIA_ROOT)
    else:
        file_obj = _open_remote_media(storage, path)
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        try:
            response = FileResponse(
                file_obj,
                content_type=content_type,
                filename=path.rsplit("/", 1)[-1],
            )
        except Exception:
            file_obj.close()
            raise

    if protected:
        patch_cache_control(response, private=True, max_age=3600)
    else:
        patch_cache_control(response, public=True, max_age=31536000, immutable=True)
    return response
