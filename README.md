
## SaaS rollout

Run the Django migrations before starting updated web and Celery processes.
Deploy the standalone console in `../lable_superadmin` alongside this release.
Sign in with a Django superuser account. The console calls the Django API
directly. For local Django, use `ALLOWED_HOSTS=localhost,127.0.0.1` and start the
API on port `8000`. The local backend allows `http://localhost:3000` and
`https://lable-superadmin.vercel.app` to call its platform API. For a public
backend deployment, set `PLATFORM_CONSOLE_ORIGIN` to the console's HTTPS origin
and set the console's `NEXT_PUBLIC_DJANGO_API_URL` when building it.
The retired Django `/super-admin/` URLs return 404. After creating a company,
set up its main admin from the console using their email and password.
Django's `/invite/` pages still accept previously issued links until they expire.

The manual INR ledger starts empty. Record payments already received outside
Stock Flow, with an optional dated renewal. Refund and correction entries leave
subscription access unchanged. Keep the previous backend release available
for rollback and apply database migrations before starting the Next.js release.

The subscription migration assigns existing companies to Diamond. Companies
created in the console start on Free. Plan quotas take effect server-side.

Deploy the compatible backend before releasing the matching Flutter builds.
Point both builds at the intended API environment. Update both apps before
migrating a company to the range protocol.

## Product category cutover

Size Charts now group products and supply stock ranges. A new product requires
an active tenant chart. Existing products without a configured chart retain
their original stock and order behavior and appear under **No size chart**.

Before removing the category data in production, restore a recent backup to
staging and apply `python manage.py migrate items 0014`. Run
`python manage.py check_size_chart_cutover` to check Tally dependencies. Resolve
reported rules and stock mappings by choosing a Size Chart in the Admin App.
The check compares the products covered by both groups and reports any mapping
that cannot be converted without changing what it matches.

Verify the updated clients against staging and retire versions that call the
category API. Pause writes, take a verified database backup, then run
`python manage.py migrate` to remove the obsolete catalogue fields and table.
Verify item grouping, stock totals, order reservations, and Tally mapping
results before reopening writes. Restore the backup if a rollback requires
the removed category data.

## Legacy stock conversion

1. Restore a recent production backup into staging.
2. Run `python manage.py migrate_size_charts --company COMPANY_ID` to check
   the company's inventory and order reservations. Reconcile any reported
   conflicts in staging before attempting a production migration.
3. Pause writes and take a verified backup for the cutover. Run the same
   command with `--apply`. The command converts the company's catalogue and
   enables its new size protocol. Clients send `X-StockFlow-Size-Protocol: 1`.
4. Verify item stock, QR order placement, cancellation, and shipment totals
   against the pre-cutover records, then resume operations.
5. Preserve the backup and rehearse restoration before removing tracked
   legacy database exports from the repository.

To enable WhatsApp, provision the company's sender in `WHATSAPP_SENDERS`,
set the verification and app credentials, and configure the sender and
approved order templates in the Admin App. Select templates with one body
parameter for the order reference. The webhook is
`/api/notification/whatsapp/webhook/`. Start Celery worker and beat for
delivery. Customer consent and an international phone number are required.

A real PostgreSQL instance is required for testing production migrations
and concurrent reservation and subscription writes.
