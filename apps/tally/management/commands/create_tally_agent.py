import secrets

from django.core.management.base import BaseCommand, CommandError
from rest_framework.exceptions import APIException

from apps.business.datasets import commercial_operation
from apps.business.models import Brand
from apps.tally.connection_lifecycle import pairing_connection
from apps.tally.models import TallyAgent


class Command(BaseCommand):
    help = "Provision a Tally connection and print its one-time agent registration key."

    def add_arguments(self, parser):
        parser.add_argument("--company", required=True, help="StockFlow Brand id")
        parser.add_argument(
            "--external-id",
            required=True,
            help="Tally company identifier (GUID when available, otherwise exact company name)",
        )
        parser.add_argument("--name", default="", help="Tally company display name")
        parser.add_argument("--agent-name", default="", help="Windows agent name")
        parser.add_argument("--machine-name", default="", help="Windows machine name")
        parser.add_argument(
            "--rotate",
            action="store_true",
            help="Issue a new token and registration key for an existing agent",
        )

    def handle(self, *args, **options):
        try:
            company = Brand.objects.get(pk=options["company"])
        except Brand.DoesNotExist:
            raise CommandError("Company not found.")

        try:
            with commercial_operation(company.pk):
                connection = pairing_connection(company, options["external_id"])
                if options["name"]:
                    connection.name = options["name"]
                    connection.save(update_fields=["name", "updated_at"])
                agent, created = TallyAgent.objects.get_or_create(connection=connection)
                if not agent.is_active or agent.revoked_at is not None or agent.is_preparation_only:
                    raise CommandError("Revoked connector registration requires an approved replacement.")
                if not created and options["rotate"]:
                    agent.token_hash = ""
                    agent.token_prefix = ""
                if options["agent_name"]:
                    agent.name = options["agent_name"]
                if options["machine_name"]:
                    agent.machine_name = options["machine_name"]
                raw_key = secrets.token_urlsafe(32)
                agent.set_registration_key(raw_key)
                agent.save()
        except APIException as exc:
            raise CommandError(str(exc.detail)) from exc

        self.stdout.write(self.style.SUCCESS("Tally agent provisioned"))
        self.stdout.write(f"Company: {company.name} ({company.id})")
        self.stdout.write(f"Tally company identifier: {connection.external_id}")
        self.stdout.write(f"Agent identifier: {agent.identifier}")
        self.stdout.write(f"Registration key (shown once): {raw_key}")
