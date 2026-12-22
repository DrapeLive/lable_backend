import os
import posixpath
from datetime import timedelta

from django.conf import settings
from django.core.files.storage import FileSystemStorage, default_storage
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.items.models import ItemVariant


class Command(BaseCommand):
    help = "Delete media files not referenced by any ItemVariant"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report files that would be deleted without deleting them",
        )
        parser.add_argument(
            "--days-old",
            type=int,
            default=0,
            help="Only delete files modified more than N days ago (default: 0 = any age)",
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Print every file checked",
        )

    def _walk(self, storage, path):
        try:
            dirs, files = storage.listdir(path)
        except (FileNotFoundError, NotADirectoryError, OSError):
            return
        for filename in sorted(files):
            yield posixpath.join(path, filename)
        for dirname in sorted(dirs):
            yield from self._walk(storage, posixpath.join(path, dirname))

    @staticmethod
    def _object_size(storage, name):
        try:
            return storage.size(name)
        except Exception:
            return 0

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        days_old = options["days_old"]
        verbose = options["verbose"]
        storage = default_storage

        if not storage.exists("items"):
            self.stdout.write("Directory not found: items")
            return

        referenced = set(
            v.image.name
            for v in ItemVariant.objects.exclude(image="").filter(item__is_deleted=False)
            if v.image
        )

        # Also keep images referenced by order history
        order_referenced = set(
            ItemVariant.objects.filter(
                orderitem__isnull=False
            ).exclude(image="").values_list("image", flat=True)
        )

        referenced = referenced | order_referenced

        cutoff = None
        if days_old > 0:
            cutoff = timezone.now() - timedelta(days=days_old)

        deleted_count = 0
        skipped_count = 0
        total_size = 0

        for relative in self._walk(storage, "items"):
            if relative in referenced:
                if verbose:
                    self.stdout.write(f"  [KEEP] {relative}")
                continue

            if cutoff is not None:
                modified = storage.get_modified_time(relative)
                if modified > cutoff:
                    skipped_count += 1
                    if verbose:
                        self.stdout.write(f"  [SKIP] {relative} (too recent)")
                    continue

            size = self._object_size(storage, relative)
            total_size += size

            if dry_run:
                self.stdout.write(
                    f"  [WOULD DELETE] {relative} ({self._format_size(size)})"
                )
            else:
                storage.delete(relative)
                self.stdout.write(
                    f"  [DELETED] {relative} ({self._format_size(size)})"
                )

            deleted_count += 1

        summary = (
            f"\nSummary: {deleted_count} file(s) deleted"
            f" ({self._format_size(total_size)})"
        )
        if skipped_count:
            summary += f", {skipped_count} skipped (too recent)"
        if dry_run:
            summary = summary.replace("deleted", "would delete")

        if isinstance(storage, FileSystemStorage):
            self._prune_local_folders()

        self.stdout.write(summary)

    def _prune_local_folders(self):
        items_dir = os.path.join(settings.MEDIA_ROOT, "items")
        if not os.path.isdir(items_dir):
            return
        for dirpath, _dirnames, filenames in os.walk(items_dir, topdown=False):
            if dirpath == items_dir:
                continue
            if not os.listdir(dirpath):
                os.rmdir(dirpath)

    @staticmethod
    def _format_size(bytes_val):
        for unit in ("B", "KB", "MB"):
            if bytes_val < 1024:
                return f"{bytes_val:.1f} {unit}"
            bytes_val /= 1024
        return f"{bytes_val:.1f} GB"
