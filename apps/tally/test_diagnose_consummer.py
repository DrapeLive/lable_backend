"""Diagnostic test for CONSUMER customer invoice approval."""
from decimal import Decimal
from django.test import TestCase, override_settings
from django.utils import timezone
from django.conf import settings

from apps.customers.models import Customer
from apps.orders.models import Order, DispatchInvoice
from apps.tally.models import (
    TallyCompanyConnection, TallyLedger, TallyAgent, TallyLedgerGroup, TallyVoucherType
)
from apps.tally.services import (
    enqueue_dispatch_invoice, invoice_validation_errors, _outbound_invoice_snapshot
)
from rest_framework.test import APIClient
from rest_framework import status
from apps.tally.tests import auth_header
from apps.agents.models import Agent
from apps.business.models import Brand
from django.contrib.auth import get_user_model

User = get_user_model()


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"], SECURE_SSL_REDIRECT=False)
class ConsumerInvoiceDiagnosisTests(TestCase):
    def setUp(self):
        self.company = Brand.objects.create(
            name='TestCo', phone='1', email='test@example.com', address_line1='A'
        )
        self.admin = User.objects.create_user(
            username='admin', email='admin@example.com',
            password='pass', role='ADMIN', brand=self.company
        )
        self.agent_user = User.objects.create_user(
            username='agent', email='agent@example.com',
            password='pass', role='AGENT', brand=self.company
        )
        self.agent = Agent.objects.create(user=self.agent_user, contact='111')

        self.connection = TallyCompanyConnection.objects.create(
            company=self.company,
            external_id='Tally-1',
            name='Tally A',
            status='CONNECTED',
            accounting_config={
                'voucher_type': 'Sales',
                'sales_ledger': 'Sales',
                'voucher_mode': 'INVENTORY',
                'unit': 'pcs',
                'supplier_state': 'Maharashtra',
                'supplier_state_code': '27',
                'supplier_gstin': '27ABCDE1234F1Z5',
                'tax_ledgers': [
                    {'ledger': 'Output CGST', 'rate': '2.5', 'kind': 'CGST'},
                    {'ledger': 'Output SGST', 'rate': '2.5', 'kind': 'SGST'},
                ],
            },
        )
        TallyAgent.objects.create(connection=self.connection, name='Test Agent')
        TallyVoucherType.objects.create(
            company=self.company, connection=self.connection,
            external_id='vt-sales', name='Sales', is_inventory_voucher=True,
            numbering_method='Automatic'
        )
        self.root_group = TallyLedgerGroup.objects.create(
            company=self.company, connection=self.connection,
            external_id='g-root', name='Sundry Debtors', path='g-root', depth=0
        )
        TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id='sales-1', name='Sales', group_path='Primary -> Sales Accounts'
        )

    def test_consumer_customer_invoice_validation(self):
        """Diagnose why invoice approval fails for CONSUMER customer without GSTIN."""
        # Customer without GSTIN, CONSUMER type
        customer = Customer.objects.create(
            name='Imported Customer',
            contact='555',
            agent=self.agent,
            company=self.company,
            source='TALLY',
            gst='',
            state='Maharashtra',
            state_code='27',
            gst_registration_type='CONSUMER',
        )

        ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id='party-1',
            name='Imported Customer',
            parent_group=self.root_group,
            party_type='CUSTOMER',
            is_customer=True,
            customer=customer,
            gstin='',
            gst_registration_type='Consumer',
        )
        customer.tally_ledger = ledger
        customer.save()

        order = Order.objects.create(
            customer=customer, agent=self.agent, status='DISPATCHED'
        )
        invoice = DispatchInvoice.objects.create(
            original_order=order,
            dispatch_order=order,
            customer=customer,
            invoice_number='INV-CONS-01',
            sequence=1,
            subtotal=Decimal('10000'),
            tax=Decimal('500'),
            total=Decimal('10500'),
            review_status='APPROVED',
            dispatched_at=timezone.now(),
            item_snapshot=[{
                'order_item_id': None,
                'item_name': 'Test Item',
                'item_price': '200',
                'quantity': 50,
                'piece_count': 1,
                'tax': '0',
                'stock_mapping_status': 'VERIFIED',
                'verified_tally_stock_identity': 'Test Item',
                'stock_item_description': 'Test Item',
                'hsn': '62052000',
                'unit': 'pcs',
            }],
        )

        # Check snapshot
        snapshot = _outbound_invoice_snapshot(invoice, self.connection, ledger)
        print('Snapshot keys:', list(snapshot.keys()))
        print('customer_gst_registration_type:', snapshot.get('customer_gst_registration_type'))
        print('gst_treatment:', repr(snapshot.get('gst_treatment')))
        print('customer_state_code:', snapshot.get('customer_state_code'))
        print('place_of_supply_code:', snapshot.get('place_of_supply_code'))
        print('customer_gstin:', repr(snapshot.get('customer_gstin')))
        
        # gst_treatment should be derived from gst_registration_type during approval
        # When it's CONSUMER, gst_treatment should map to 'Unregistered' (for tax purposes)
        # But in the snapshot, it takes invoice.gst_treatment OR customer.gst_treatment
        # Neither is set yet, so it's ''
        
        self.assertEqual(snapshot.get('customer_state_code'), '27')
        self.assertEqual(snapshot.get('place_of_supply_code'), '27')
        
        # Check validation errors
        errors = invoice_validation_errors(snapshot)
        print(f'Validation errors for CONSUMER customer: {errors}')

        # Enqueue job and check
        job = enqueue_dispatch_invoice(invoice, self.admin, 'MANUAL')
        if job:
            print(f'Job status: {job.status}')
            if job.error_message:
                print(f'Job error: {job.error_message}')
            self.assertEqual(job.status, 'QUEUED', f'Expected QUEUED, got {job.status}: {job.error_message}')
        else:
            print('Job is None - validation failed')
            # Get errors from snapshot
            self.assertEqual(errors, [], f'Validation should pass but got: {errors}')

    def test_regular_customer_invoice_validation(self):
        """For comparison - test REGULAR customer with GSTIN."""
        customer = Customer.objects.create(
            name='Regular Customer',
            contact='555',
            agent=self.agent,
            company=self.company,
            source='LEGACY',
            gst='27ABCDE1234F1Z5',
            state='Maharashtra',
            state_code='27',
            gst_registration_type='REGULAR',
        )

        ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id='party-2',
            name='Regular Customer',
            parent_group=self.root_group,
            party_type='CUSTOMER',
            is_customer=True,
            customer=customer,
            gstin='27ABCDE1234F1Z5',
            gst_registration_type='Regular',
        )
        customer.tally_ledger = ledger
        customer.save()

        order = Order.objects.create(
            customer=customer, agent=self.agent, status='DISPATCHED'
        )
        invoice = DispatchInvoice.objects.create(
            original_order=order,
            dispatch_order=order,
            customer=customer,
            invoice_number='INV-REG-01',
            sequence=1,
            subtotal=Decimal('10000'),
            tax=Decimal('500'),
            total=Decimal('10500'),
            review_status='APPROVED',
            dispatched_at=timezone.now(),
            item_snapshot=[{
                'order_item_id': None,
                'item_name': 'Test Item',
                'item_price': '200',
                'quantity': 50,
                'piece_count': 1,
                'tax': '0',
                'stock_mapping_status': 'VERIFIED',
                'verified_tally_stock_identity': 'Test Item',
                'stock_item_description': 'Test Item',
                'hsn': '62052000',
                'unit': 'pcs',
            }],
        )

        snapshot = _outbound_invoice_snapshot(invoice, self.connection, ledger)
        errors = invoice_validation_errors(snapshot)
        print(f'Validation errors for REGULAR customer: {errors}')

        job = enqueue_dispatch_invoice(invoice, self.admin, 'MANUAL')
        self.assertIsNotNone(job)
        self.assertEqual(job.status, 'QUEUED')

    def test_ledger_mapping_query(self):
        """Test that TallyLedger.objects.filter() correctly finds ledger for imported customer."""
        from django.db.models import Q
        
        # Create customer without pre-set tally_ledger (simulating import)
        customer = Customer.objects.create(
            name='Imported Customer 2',
            contact='555',
            agent=self.agent,
            company=self.company,
            source='TALLY',
            gst='27ABCDE1234F1Z5',
            state='Maharashtra',
            state_code='27',
            gst_registration_type='REGULAR',
        )
        
        # Create ledger with customer foreign key
        ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id='party-3',
            name='Imported Customer 2',
            parent_group=self.root_group,
            party_type='CUSTOMER',
            is_customer=True,
            customer=customer,
            gstin='27ABCDE1234F1Z5',
            gst_registration_type='Regular',
        )
        
        # Simulate the query from DispatchInvoiceView.post
        mapping = TallyLedger.objects.filter(
            company=customer.company or customer.agent.user.brand,
            connection__is_enabled=True,
        ).filter(
            Q(pk=customer.tally_ledger_id) | Q(customer=customer)
        ).select_related("connection").first()
        
        print(f'Customer tally_ledger_id: {customer.tally_ledger_id}')
        print(f'Lookup result: {mapping}')
        self.assertEqual(mapping.pk, ledger.pk)
        
    def test_ledger_mapping_query_without_foreign_key(self):
        """Test ledger lookup when ledger has customer but customer doesn't have tally_ledger set."""
        from django.db.models import Q
        
        # Create a legacy customer
        customer = Customer.objects.create(
            name='Legacy Customer',
            contact='777',
            agent=self.agent,
            company=self.company,
            source='LEGACY',
            gst='',
            state='Delhi',
            state_code='07',
            gst_registration_type='CONSUMER',
        )
        
        # Create a TallyLedger for this customer
        ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id='legacy-party',
            name='Legacy Customer',
            parent_group=self.root_group,
            party_type='CUSTOMER',
            is_customer=True,
            customer=customer,
            gstin='',
            gst_registration_type='Consumer',
        )
        
        # Now the customer.tally_ledger_id is None or doesn't match
        # But the filter Q(customer=customer) should find it
        mapping = TallyLedger.objects.filter(
            company=customer.company or customer.agent.user.brand,
            connection__is_enabled=True,
        ).filter(
            Q(pk=customer.tally_ledger_id) | Q(customer=customer)
        ).select_related("connection").first()
        
        print(f'Customer tally_ledger_id: {customer.tally_ledger_id}')
        print(f'Ledger customer id: {ledger.customer_id}')
        print(f'Lookup result: {mapping}')
        self.assertEqual(mapping.pk, ledger.pk)

    def test_invoice_approval_api_call(self):
        """Test the actual POST /api/orders/invoices/<id>/ approval call."""
        from rest_framework.test import APIClient
        from rest_framework import status
        
        # Create customer with CONSUMER type, no GSTIN
        customer = Customer.objects.create(
            name='Imported Consumer',
            contact='555',
            agent=self.agent,
            company=self.company,
            source='TALLY',
            gst='',
            state='Maharashtra',
            state_code='27',
            gst_registration_type='CONSUMER',
        )
        
        ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id='consumer-party',
            name='Imported Consumer',
            parent_group=self.root_group,
            party_type='CUSTOMER',
            is_customer=True,
            customer=customer,
            gstin='',
            gst_registration_type='Consumer',
        )
        customer.tally_ledger = ledger
        customer.save()
        
        order = Order.objects.create(
            customer=customer, agent=self.agent, status='DISPATCHED'
        )
        invoice = DispatchInvoice.objects.create(
            original_order=order,
            dispatch_order=order,
            customer=customer,
            invoice_number='INV-CONS-01',
            sequence=1,
            subtotal=Decimal('10000'),
            tax=Decimal('500'),
            total=Decimal('10500'),
            review_status='AWAITING_REVIEW',  # Must be AWAITING_REVIEW before approval
            dispatched_at=timezone.now(),
            item_snapshot=[{
                'order_item_id': None,
                'item_name': 'Test Item',
                'item_price': '200',
                'quantity': 50,
                'piece_count': 1,
                'tax': '0',
                'stock_mapping_status': 'VERIFIED',
                'verified_tally_stock_identity': 'Test Item',
                'stock_item_description': 'Test Item',
                'hsn': '62052000',
                'unit': 'pcs',
            }],
        )
        
        client = APIClient()
        client.credentials(**auth_header(self.admin))
        
        response = client.post(f'/api/orders/invoices/{invoice.pk}/')
        print(f'Approval response status: {response.status_code}')
        print(f'Approval response data: {response.data}')
        
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("stock_mapping_incomplete", response.data["invoice"])
