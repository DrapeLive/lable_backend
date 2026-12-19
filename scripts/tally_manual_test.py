"""Prepare or serve the Phase 13B.0 manual test fixture."""

import argparse
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sys
from tempfile import gettempdir

import psycopg2
from psycopg2 import sql


DATABASE = "test_stockflow_phase3d_9b_manual13b0"
MARKER = "StockFlow Phase 13B.0 disposable manual testing fixture"
BRAND = "StockFlow 13B.0 Synthetic Business"
COMPANY = "StockFlow 13B.0 Synthetic Company"
URL = "http://127.0.0.1:8013"


def verify_database(directory, create):
    if (directory.parent.parent != Path(gettempdir()).resolve()
            or not directory.parent.name.startswith("stockflow-phase3d-") or directory.name != "db"):
        raise SystemExit("Expected a Phase 3D disposable cluster below the current user's temp folder.")
    pid = (directory / "postmaster.pid").read_text().splitlines()
    if len(pid) < 6 or Path(pid[1]).resolve() != directory or pid[3] != "64332" or pid[5] != "127.0.0.1":
        raise SystemExit("Disposable PostgreSQL must listen at 127.0.0.1:64332.")

    connection = psycopg2.connect(host="127.0.0.1", port=64332, dbname="postgres",
                                  user="phase0_runner", password="", connect_timeout=3)
    try:
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('data_directory'), host(inet_server_addr()), inet_server_port()")
            actual, address, port = cursor.fetchone()
            if Path(actual).resolve() != directory or (address, port) != ("127.0.0.1", 64332):
                raise SystemExit("The running server does not match the disposable cluster.")
            cursor.execute("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname=%s", [DATABASE])
            record = cursor.fetchone()
            if record is None and create:
                cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(DATABASE)))
                cursor.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(DATABASE), sql.Literal(MARKER)))
            elif record != (MARKER,):
                raise SystemExit("Run prepare for the marked disposable database.")
    finally:
        connection.close()


def seed(credentials_path):
    from django.contrib.auth import get_user_model
    from django.db import transaction
    from django.utils import timezone

    from apps.business.datasets import advance_workspace_revision
    from apps.business.models import Brand, CommercialDataset
    from apps.business.test_commercial_relationships import accounting_fixture, bind
    from apps.customers.models import Customer
    from apps.items.models import Item
    from apps.tally import fleet
    from apps.tally.models import TallyConnectorApiKey, TallyFleetState

    if credentials_path.exists():
        return
    with transaction.atomic():
        if Brand.objects.exists():
            raise SystemExit("This database already has records. Preserve them and recover the existing fixture credentials.")
        brand = Brand.objects.create(name=BRAND, email="manual@example.test")
        admin = get_user_model().objects.create_user(username="phase13b0_admin", brand=brand, role="ADMIN")
        dataset, technical, observation = accounting_fixture(brand)
        technical.name = COMPANY
        technical.save(update_fields=["name"])
        connector = technical.agent
        token = connector.issue_token()
        connector.registered_at = timezone.now()
        connector.save()
        bind(brand, dataset, technical, observation)
        technical.refresh_from_db()
        CommercialDataset.objects.filter(pk=dataset.pk).update(status="ACTIVE")
        advance_workspace_revision(tenant=brand, expected_revision=0)
        Customer.objects.create(name="Synthetic Buyer", company=brand, dataset=dataset)
        Item.objects.create(name="Synthetic Stock", brand=brand, type="gents", price=25)
        key = TallyConnectorApiKey(company=brand, name="Phase 13B.0 manual test", created_by=admin)
        api_key = key.issue_key()
        key.save()
        fleet.require_synthetic()
        scope = fleet.scope_for(technical, connector)
        state = TallyFleetState.objects.create(connection=technical, workspace_revision=scope["revision"], scope=scope)
        fleet.audit(state, "FLEET_INITIALIZED", admin, isolated_fixture=True)
        credentials = {
            "backend_url": URL, "business": BRAND, "company": COMPANY, "company_guid": technical.external_id,
            "connector_identifier": str(connector.identifier), "api_key": api_key, "test_connector_token": token,
        }
    with credentials_path.open("x", encoding="utf-8") as stream:
        json.dump(credentials, stream, indent=2)


def invite(credentials_path, output):
    from django.contrib.auth import get_user_model

    from apps.business.datasets import commercial_operation
    from apps.tally import fleet
    from apps.tally.models import TallyCompanyConnection

    credentials = json.loads(credentials_path.read_text(encoding="utf-8"))
    admin = get_user_model().objects.get(username="phase13b0_admin", brand__name=BRAND, role="ADMIN", is_active=True)
    technical = TallyCompanyConnection.objects.get(company_id=admin.brand_id, external_id=credentials["company_guid"])
    fleet.require_synthetic()
    with commercial_operation(admin.brand_id):
        invitation = fleet.enrollment(fleet.state_for(technical), admin)
    output.write_text(f'{invitation["enrollment"]}:{invitation["invitation"]}\n', encoding="ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "serve", "invite"))
    parser.add_argument("--cluster", type=Path, required=True)
    args = parser.parse_args()
    directory = args.cluster.resolve()
    verify_database(directory, create=args.action == "prepare")
    root = directory.parent / "manual13b0"
    root.mkdir(exist_ok=True)
    if not root.resolve().is_relative_to(directory.parent):
        raise SystemExit("Manual fixture files must remain inside the disposable cluster folder.")
    key = root / "django-key.txt"
    if not key.exists():
        with key.open("x", encoding="ascii") as stream:
            stream.write(token_urlsafe(48))
    os.environ.update(
        DJANGO_SETTINGS_MODULE="config.settings_tally_manual",
        STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY=str(directory),
        STOCKFLOW_MANUAL_ROOT=str(root),
    )
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import django
    from django.core.management import call_command
    from django.db import connection

    django.setup()
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database(), host(inet_server_addr()), current_setting('data_directory')")
        name, address, actual = cursor.fetchone()
        if (name, address, Path(actual).resolve()) != (DATABASE, "127.0.0.1", directory):
            raise SystemExit("Django is not connected to the marked manual fixture database.")

    credentials = root / "manual-credentials.json"
    if args.action == "prepare":
        call_command("migrate", interactive=False)
        call_command("makemigrations", interactive=False, check=True, dry_run=True)
        seed(credentials)
        print(f"Fixture credentials: {credentials}")
    elif args.action == "invite":
        output = root / "manual-invitation.txt"
        invite(credentials, output)
        print(f"One-time invitation (15 minutes): {output}")
    else:
        if not credentials.is_file():
            raise SystemExit("Run prepare before starting the manual test server.")
        call_command("migrate", check=True, interactive=False, verbosity=0)
        call_command("runserver", "127.0.0.1:8013", use_reloader=False)


if __name__ == "__main__":
    main()
