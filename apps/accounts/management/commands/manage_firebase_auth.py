from collections import Counter

from django.contrib.auth.hashers import identify_hasher
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db.models import Count
from django.db.models.functions import Lower

from apps.accounts.enrollment import issue_enrollment, sync_firebase_account
from apps.accounts.firebase_identity import FirebaseRejected, FirebaseUnavailable
from apps.accounts.models import User


class Command(BaseCommand):
    help = "Audit account readiness or enroll an explicitly approved set of Django account IDs. Dry run by default."

    def add_arguments(self, parser):
        parser.add_argument("--user-id", type=int, action="append", default=[])
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--reconcile", action="store_true")

    def handle(self, *args, **options):
        ids = sorted(set(options["user_id"]))
        accounts = User.objects.filter(pk__in=ids) if ids else User.objects.all()
        if ids and accounts.count() != len(ids):
            raise CommandError("An approved account ID does not exist.")
        if options["apply"] and not ids:
            raise CommandError("An explicit list of approved account IDs is required for --apply.")
        if not options["apply"]:
            self.audit(accounts)
            return
        failed = 0
        for index, user in enumerate(accounts.order_by("pk"), start=1):
            try:
                if options["reconcile"]:
                    sync_firebase_account(user.pk)
                    result = "reconciled or already current"
                else:
                    result = "activation sent" if issue_enrollment(user) else "activation already pending"
            except (ValidationError, FirebaseRejected, FirebaseUnavailable):
                failed += 1
                result = "needs review"
            self.stdout.write(f"[{index}/{len(ids)}] Account {user.pk}: {result}")
        if failed:
            raise CommandError(f"{failed} account(s) require review. Successful accounts were retained.")

    def audit(self, accounts):
        counts = Counter()
        hash_formats = Counter()
        conflicts = User.objects.annotate(normalized=Lower("email")).values("normalized").annotate(
            total=Count("pk"),
        ).filter(total__gt=1).count()
        for user in accounts.only("email", "password", "is_active", "firebase_uid", "firebase_sync_pending").iterator():
            counts["total"] += 1
            counts["inactive"] += not user.is_active
            counts["firebase_mapped"] += bool(user.firebase_uid)
            counts["firebase_pending"] += user.firebase_sync_pending
            try:
                validate_email(user.email)
            except ValidationError:
                counts["missing_or_invalid_email"] += 1
            if not user.has_usable_password():
                counts["unusable_local_password"] += 1
                continue
            try:
                hasher = identify_hasher(user.password)
                hash_formats[hasher.algorithm] += 1
                if hasher.algorithm == "pbkdf2_sha256":
                    counts["pbkdf2_over_firebase_import_limit"] += hasher.decode(user.password)["iterations"] > 120_000
            except (ValueError, AssertionError):
                counts["unrecognized_local_hash"] += 1
        self.stdout.write(f"Dry run accounts: {dict(counts)}")
        self.stdout.write(f"Password algorithms: {dict(hash_formats)}")
        self.stdout.write(f"Normalized email conflict groups across StockFlow: {conflicts}")
        self.stdout.write("Email possession is established by account activation. This audit sends no emails and imports no hashes.")
