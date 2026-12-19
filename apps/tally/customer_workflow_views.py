from django.core import signing
from django.shortcuts import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.exceptions import ValidationError
from .models import TallyCompanyConnection, TallyLedgerGroup, TallyAgentGroupAssignment, TallyManagementAudit, TallyLedger
from .permissions import IsTallyAdmin, admin_company
from .operating_scope import AccountingAdminWriteMixin, accounting
from .customer_workflow import assigned_agents, company_customers, preview_migration, execute_migration, rollback_migration


class CustomerGroupsView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        context = self.read_context(request, company)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company, context=context),
                                       pk=request.query_params.get("connection"), company=company)
        groups = {g.pk: g for g in accounting(TallyLedgerGroup.objects.all(), company).filter(company=company, connection=connection)}
        customers = list(company_customers(company.pk).filter(source="TALLY",
            tally_ledger__connection=connection).select_related("tally_ledger"))
        assignments = list(accounting(TallyAgentGroupAssignment.objects.all(), company).filter(company=company,
            group__connection=connection, group__company=company,
            agent__user__brand=company).select_related("agent__user"))
        query = request.query_params.get("search", "").casefold()
        rows = []
        for group in groups.values():
            descendants = [c for c in customers if group.pk in c.tally_ancestry]
            if not descendants or query not in group.name.casefold():
                continue
            assignment = next((a for a in assignments if a.group_id == group.pk), None)
            inherited = sorted(set().union(*(assigned_agents(c.tally_ancestry, assignments) for c in descendants)))
            if request.query_params.get("unassigned") == "true" and inherited:
                continue
            rows.append({"id": group.pk, "name": group.name,
                "parent": groups[group.parent_id].name if group.parent_id in groups else None,
                "connection": connection.pk, "customer_count": len(descendants),
                "assigned_agent": assignment.agent_id if assignment else None,
                "assignment_id": assignment.pk if assignment else None,
                "inherited_agents": inherited,
                "last_sync": connection.last_successful_sync_at,
                "mapping_status": "CONFLICT" if any(len(assigned_agents(c.tally_ancestry, assignments)) > 1 for c in descendants)
                    else "ASSIGNED" if inherited else "UNASSIGNED",
                "customers": [{"id": c.pk, "name": c.name, "gst": c.gst,
                    "import_status": c.import_status, "is_active": c.is_active, "ledger": c.tally_ledger_id,
                    "group": c.tally_ledger.parent_group_id} for c in descendants]})
        return Response({"results": rows})


class CustomerMigrationView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=request.query_params.get("connection"), company=company)
        preview = preview_migration(company.pk, connection)
        preview["migrations"] = [{"id": a.pk, "rolled_back": a.details.get("rolled_back", False)}
            for a in accounting(TallyManagementAudit.objects.all(), company).filter(company=company, connection=connection,
                action="CUSTOMER_MIGRATED").order_by("-pk")[:20]]
        import uuid
        preview["preview_token"] = signing.dumps({"company": company.pk, "connection": connection.pk,
            "operation": str(uuid.uuid4()), "fingerprint": preview["fingerprint"]}, salt="tally-customer-migration")
        return Response(preview)

    def post(self, request):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=request.data.get("connection"), company=company)
        if request.data.get("confirm") is not True:
            raise ValidationError("Explicit confirmation is required.")
        if connection.status == "SYNCING":
            raise ValidationError("Wait for synchronization to finish.")
        audit = execute_migration(company.pk, connection, request.user, request.data.get("preview_token", ""))
        return Response({"audit": audit.pk, **audit.details})


class CustomerMigrationRollbackView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, pk):
        company = admin_company(request)
        if request.data.get("confirm") is not True:
            raise ValidationError("Explicit rollback confirmation is required.")
        audit = get_object_or_404(
            accounting(TallyManagementAudit.objects.all(), company), pk=pk, company=company, connection__company=company, action="CUSTOMER_MIGRATED",
        )
        audit = rollback_migration(company.pk, audit, request.user)
        return Response({"audit": audit.pk, **audit.details})
