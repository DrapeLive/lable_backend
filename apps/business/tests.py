from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.tally.dataset_identity import identity_from_verified_connection
from apps.tally.models import TallyCompanyConnection

from .datasets import (
    VerifiedTallyCompanyIdentity,
    get_active_dataset,
    get_dataset,
    get_dataset_by_verified_identity,
    prepare_standalone_dataset,
    prepare_tally_dataset,
)
from .models import Brand, CommercialDataset


class CommercialDatasetTests(TestCase):
    def setUp(self):
        self.tenant = Brand.objects.create(name="Synthetic A")
        self.other = Brand.objects.create(name="Synthetic B")
        self.guid = uuid4()
        self.verified_at = timezone.now()
        self.identity = VerifiedTallyCompanyIdentity(self.tenant.pk, self.guid, self.verified_at)

    def test_standalone_does_not_require_connection_or_identity(self):
        self.assertIsNone(get_active_dataset(tenant=self.tenant))
        first = prepare_standalone_dataset(tenant=self.tenant, name="  Local books  ")
        second = prepare_standalone_dataset(tenant=self.tenant, name="Local draft")
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(first.name, "Local books")
        self.assertEqual(first.mode, CommercialDataset.Mode.STANDALONE)
        self.assertEqual(first.status, CommercialDataset.Status.PREPARING)
        self.assertIsNone(first.verified_tally_company_guid)
        self.assertIsNone(first.tally_identity_verified_at)
        self.assertFalse(TallyCompanyConnection.objects.filter(company=self.tenant).exists())
        self.assertIsNone(get_active_dataset(tenant=self.tenant))

    def test_tally_identity_ignores_display_name_and_preserves_historical_rows(self):
        dataset, created = prepare_tally_dataset(tenant=self.tenant, identity=self.identity, name="Old display")
        self.assertTrue(created)
        self.assertEqual(dataset.status, CommercialDataset.Status.PREPARING)
        self.assertEqual(dataset.tally_identity_verified_at, self.verified_at)
        # Lifecycle is set directly for the fixture. There is no transition service.
        CommercialDataset.objects.filter(pk=dataset.pk).update(
            status=CommercialDataset.Status.ARCHIVED, archived_at=self.verified_at,
        )
        reused, created = prepare_tally_dataset(tenant=self.tenant, identity=self.identity, name="New display")
        self.assertFalse(created)
        self.assertEqual(reused.pk, dataset.pk)
        self.assertEqual(reused.name, "Old display")
        self.assertEqual(reused.status, CommercialDataset.Status.ARCHIVED)
        self.assertEqual(reused.archived_at, self.verified_at)
        other_identity = VerifiedTallyCompanyIdentity(self.tenant.pk, uuid4(), self.verified_at)
        different, created = prepare_tally_dataset(
            tenant=self.tenant, identity=other_identity, name="Old display",
        )
        self.assertTrue(created)
        self.assertNotEqual(different.pk, reused.pk)
        self.assertEqual(get_dataset_by_verified_identity(tenant=self.tenant, identity=self.identity), reused)
        self.assertIsNone(get_active_dataset(tenant=self.tenant))

    def test_same_company_guid_is_independent_between_tenants(self):
        first, _ = prepare_tally_dataset(tenant=self.tenant, identity=self.identity, name="Own books")
        second_identity = VerifiedTallyCompanyIdentity(self.other.pk, self.guid, self.verified_at)
        with self.assertRaises(CommercialDataset.DoesNotExist):
            get_dataset(tenant=self.other, dataset_id=first.pk)
        with self.assertRaises(CommercialDataset.DoesNotExist):
            get_dataset_by_verified_identity(tenant=self.other, identity=second_identity)
        with self.assertRaises(ValidationError):
            prepare_tally_dataset(tenant=self.other, identity=self.identity, name="Foreign evidence")
        with self.assertRaises(ValidationError):
            get_dataset(tenant=Brand(pk=self.tenant.pk), dataset_id=first.pk)
        second, _ = prepare_tally_dataset(tenant=self.other, identity=second_identity, name="Other books")
        self.assertNotEqual(second.pk, first.pk)
        self.assertEqual(get_dataset_by_verified_identity(tenant=self.other, identity=second_identity), second)

    def test_connection_bridge_requires_a_matching_observed_guid_and_scope(self):
        technical = TallyCompanyConnection.objects.create(
            company=self.tenant, external_id=str(self.guid), name="Initial display",
        )
        foreign = TallyCompanyConnection.objects.create(
            company=self.other, external_id=str(self.guid), name="Initial display",
        )
        legacy = TallyCompanyConnection.objects.create(
            company=self.tenant, external_id="Legacy alias", verified_company_identifier=str(self.guid),
        )
        evidence = identity_from_verified_connection(
            tenant=self.tenant, connection_id=technical.pk, observed_guid=self.guid.hex,
            verified_at=self.verified_at,
        )
        self.assertEqual(evidence, self.identity)
        for connection_id, guid in ((legacy.pk, self.guid), (technical.pk, uuid4()), (technical.pk, "")):
            with self.subTest(connection_id=connection_id), self.assertRaises(ValidationError):
                identity_from_verified_connection(
                    tenant=self.tenant, connection_id=connection_id, observed_guid=guid,
                    verified_at=self.verified_at,
                )
        with self.assertRaises(TallyCompanyConnection.DoesNotExist):
            identity_from_verified_connection(
                tenant=self.tenant, connection_id=foreign.pk, observed_guid=self.guid,
                verified_at=self.verified_at,
            )
        self.assertFalse(CommercialDataset.objects.exists())
        legacy.refresh_from_db()
        self.assertEqual(legacy.external_id, "Legacy alias")

    def test_unverified_values_do_not_create_tally_datasets(self):
        for invalid in (None, self.guid, str(self.guid), {"guid": str(self.guid)}):
            with self.subTest(invalid=type(invalid)), self.assertRaises(ValidationError):
                prepare_tally_dataset(tenant=self.tenant, identity=invalid, name="Unknown")
        with self.assertRaises(ValidationError):
            VerifiedTallyCompanyIdentity(self.tenant.pk, UUID(int=0), self.verified_at)
        with self.assertRaises(ValidationError):
            VerifiedTallyCompanyIdentity(self.tenant.pk, self.guid, self.verified_at.replace(tzinfo=None))
        self.assertFalse(CommercialDataset.objects.exists())

    def assert_db_rejects(self, name, **fields):
        with self.assertRaises(IntegrityError) as caught, transaction.atomic():
            CommercialDataset.objects.create(brand=self.tenant, name="Rejected", **fields)
        if connection.vendor == "postgresql":
            self.assertEqual(caught.exception.__cause__.diag.constraint_name, name)

    def test_database_enforces_valid_mode_status_and_company_evidence(self):
        good_guid = {
            "verified_tally_company_guid": self.guid,
            "tally_identity_verified_at": self.verified_at,
        }
        cases = (
            ("dataset_valid_status", {"mode": "STANDALONE", "status": "UNKNOWN"}),
            ("dataset_valid_mode_identity", {"mode": "UNKNOWN"}),
            ("dataset_valid_mode_identity", {"mode": "STANDALONE", **good_guid}),
            ("dataset_valid_mode_identity", {"mode": "TALLY", "status": "ACTIVE"}),
            ("dataset_valid_mode_identity", {"mode": "TALLY", "verified_tally_company_guid": self.guid}),
            ("dataset_valid_mode_identity", {
                "mode": "TALLY", "verified_tally_company_guid": UUID(int=0),
                "tally_identity_verified_at": self.verified_at,
            }),
        )
        for constraint, fields in cases:
            with self.subTest(fields=fields):
                self.assert_db_rejects(constraint, **fields)

    def test_database_allows_history_but_rejects_duplicate_active_or_guid(self):
        active = CommercialDataset.objects.create(
            brand=self.tenant, name="Active A", mode="STANDALONE", status="ACTIVE",
            activated_at=self.verified_at,
        )
        other_active = CommercialDataset.objects.create(
            brand=self.other, name="Active B", mode="STANDALONE", status="ACTIVE",
            activated_at=self.verified_at,
        )
        self.assertEqual(get_active_dataset(tenant=self.tenant), active)
        self.assertEqual(get_active_dataset(tenant=self.other), other_active)
        self.assert_db_rejects(
            "dataset_one_active_per_brand", mode="TALLY", status="ACTIVE",
            verified_tally_company_guid=self.guid, tally_identity_verified_at=self.verified_at,
        )
        first, _ = prepare_tally_dataset(tenant=self.tenant, identity=self.identity, name="Historical A")
        second, _ = prepare_tally_dataset(
            tenant=self.tenant,
            identity=VerifiedTallyCompanyIdentity(self.tenant.pk, uuid4(), self.verified_at),
            name="Historical B",
        )
        CommercialDataset.objects.filter(pk__in=[first.pk, second.pk]).update(
            status="ARCHIVED", archived_at=self.verified_at,
        )
        self.assertEqual(CommercialDataset.objects.filter(brand=self.tenant, status="ARCHIVED").count(), 2)
        self.assert_db_rejects(
            "dataset_unique_guid_per_brand", mode="TALLY",
            verified_tally_company_guid=self.guid, tally_identity_verified_at=self.verified_at,
        )


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL concurrent transactions")
class DatasetConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.tenant = Brand.objects.create(name="Synthetic concurrency")

    def run_competing(self, operation):
        start = Barrier(2)

        def execute():
            close_old_connections()
            try:
                tenant = Brand.objects.get(pk=self.tenant.pk)
                start.wait(timeout=10)
                return operation(tenant)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(execute) for _ in range(2)]
            return [future.result(timeout=15) for future in futures]

    def test_concurrent_preparation_returns_one_identity(self):
        identity = VerifiedTallyCompanyIdentity(self.tenant.pk, uuid4(), timezone.now())

        def prepare(tenant):
            dataset, created = prepare_tally_dataset(tenant=tenant, identity=identity, name="Concurrent books")
            return dataset.pk, created

        results = self.run_competing(prepare)
        self.assertEqual(len({pk for pk, _ in results}), 1)
        self.assertEqual(sum(created for _, created in results), 1)
        self.assertEqual(CommercialDataset.objects.filter(brand=self.tenant).count(), 1)

    def test_database_resolves_competing_active_inserts(self):
        def insert(tenant):
            try:
                with transaction.atomic():
                    CommercialDataset.objects.create(
                        brand=tenant, name="Competing books", mode="STANDALONE",
                        status="ACTIVE", activated_at=timezone.now(),
                    )
            except IntegrityError as exc:
                self.assertEqual(exc.__cause__.diag.constraint_name, "dataset_one_active_per_brand")
                return False
            return True

        self.assertEqual(sorted(self.run_competing(insert)), [False, True])
        self.assertEqual(CommercialDataset.objects.filter(brand=self.tenant, status="ACTIVE").count(), 1)
