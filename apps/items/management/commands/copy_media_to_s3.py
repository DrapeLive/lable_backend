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

                exists = destination.exists(key)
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
                    if not destination.exists(key):
                        raise OSError("uploaded object is not readable")
                except Exception as error:
                    failed += 1
                    self.stderr.write(f"  [FAILED] {key}: {error}")
                    continue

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
