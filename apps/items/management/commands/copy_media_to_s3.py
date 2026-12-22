import os
import posixpath

from django.conf import settings
from django.core.files import File
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Copy existing local media files to the configured object storage bucket."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report files that would be copied without uploading them",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Replace objects that already exist in the bucket",
        )

    @staticmethod
    def _error_details(error):
        response = getattr(error, "response", None)
        parts = []
        if isinstance(response, dict):
            error_info = response.get("Error") or {}
            code = error_info.get("Code")
            message = error_info.get("Message")
            status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
            if code:
                parts.append(str(code))
            if message and message != code:
                parts.append(str(message))
            if status:
                parts.append(f"HTTP {status}")
        if not parts:
            parts.append(str(error) or error.__class__.__name__)
        return " - ".join(parts)

    def _existing_keys(self, destination):
        keys = set()
        try:
            stack = [""]
            while stack:
                prefix = stack.pop()
                dirs, files = destination.listdir(prefix)
                for filename in files:
                    keys.add(posixpath.join(prefix, filename) if prefix else filename)
                for dirname in dirs:
                    stack.append(posixpath.join(prefix, dirname) if prefix else dirname)
        except Exception as error:
            details = self._error_details(error)
            raise CommandError(
                f"Could not list bucket {settings.TIGRIS_BUCKET_NAME!r} at "
                f"{settings.TIGRIS_ENDPOINT_URL}: {details}. Check that the bucket "
                "exists, TIGRIS_ENDPOINT_URL/TIGRIS_REGION are correct, and the "
                "access key is active with ReadWrite (or Editor) access to the bucket."
            ) from error
        return keys

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        overwrite = options["overwrite"]
        destination = default_storage
        if isinstance(destination, FileSystemStorage):
            raise CommandError("Object storage is not enabled (USE_S3=False).")

        media_root = os.fspath(settings.MEDIA_ROOT)
        if not os.path.isdir(media_root):
            self.stdout.write("Local media directory not found; nothing to copy.")
            return

        # List once up front: this verifies bucket access and avoids per-file
        # HeadObject calls, which can return a misleading 403 for missing keys.
        existing_keys = self._existing_keys(destination)

        copied = 0
        skipped = 0
        failed = 0
        for dirpath, _dirnames, filenames in os.walk(media_root):
            for filename in sorted(filenames):
                if filename.startswith(".") or filename.endswith(".pyc"):
                    continue
                source = os.path.join(dirpath, filename)
                relative = os.path.relpath(source, media_root).replace(os.sep, "/")
                key = posixpath.normpath(relative)
                if key.startswith("../") or key == "..":
                    continue

                exists = key in existing_keys
                if exists and not overwrite:
                    skipped += 1
                    self.stdout.write(f"  [SKIP] {key} (already exists)")
                    continue
                if dry_run:
                    copied += 1
                    self.stdout.write(f"  [WOULD COPY] {key}")
                    continue

                try:
                    if exists:
                        destination.delete(key)
                    with open(source, "rb") as src:
                        saved = destination.save(key, File(src, name=posixpath.basename(key)))
                    if saved != key:
                        destination.delete(saved)
                        raise OSError(f"object saved under unexpected key {saved!r}")
                    # Verify by reading, which works with ListBucket/GetObject
                    # permissions even when HeadObject is not allowed.
                    with destination.open(key, "rb") as stored:
                        stored.read(1)
                except Exception as error:
                    failed += 1
                    self.stderr.write(
                        f"  [FAILED] {key}: {self._error_details(error)}"
                    )
                    continue

                existing_keys.add(key)
                copied += 1
                self.stdout.write(f"  [COPIED] {key}")

        summary = (
            f"Summary: {copied} copied, {skipped} skipped, {failed} failed"
        )
        if dry_run:
            summary = summary.replace("copied", "would copy")
        self.stdout.write(summary)
        if failed:
            raise CommandError(f"{failed} media file(s) failed to copy.")
