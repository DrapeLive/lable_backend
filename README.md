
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

## Product Categories and Size Charts

Product Categories group products. Size Charts define inventory and order
ranges and remain the basis for Tally stock mappings. A new product requires
a Size Chart and can be created without a Category.

Rehearse the upgrade on a staging copy before deploying. If the original
`0015_size_charts_replace_categories` has yet to run, the replacement keeps
existing category data and still converts eligible Tally mappings. At migration
`0014`, run `python manage.py check_size_chart_cutover` and resolve any reported
Tally rules that would change what they match before running the full migration.

If the original `0015` already ran, the forward migration recreates the
category schema. To recover labels, restore a pre-removal backup to an isolated
database with the original company IDs and export the company's catalogue data.
Use the current command against the backup database before migrating that copy.

```sh
python manage.py restore_item_categories --company COMPANY_ID --export > categories.json
```

With Django configured for the destination, take a backup, run `python manage.py
migrate`, and dry-run the import. Confirm the company and review missing products
before applying the same file.

```sh
python manage.py restore_item_categories --company COMPANY_ID --input categories.json
python manage.py restore_item_categories --company COMPANY_ID --input categories.json --apply
```

The import preserves existing non-empty assignments. Products whose historical
assignment cannot be recovered stay uncategorized. Deploy Django before the
updated Admin App and verify category filtering, range quantities, and Tally
mapping results in staging.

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

## Object media storage (S3/Tigris)

Set `USE_S3=True` together with `TIGRIS_BUCKET_NAME`,
`TIGRIS_ACCESS_KEY_ID`, and `TIGRIS_SECRET_ACCESS_KEY` to store media in a
private S3-compatible bucket. `TIGRIS_ENDPOINT_URL` defaults to
`https://t3.storage.dev` and `TIGRIS_REGION` defaults to `auto`. Keep the
bucket private; the API returns short-lived presigned URLs for normal media
and signed backend links for range-protocol brands.

Before cutover, copy existing local files into the bucket and verify them:

```sh
python manage.py copy_media_to_s3 --dry-run
python manage.py copy_media_to_s3
```

The command is safe to rerun; existing objects are skipped unless
`--overwrite` is passed. It lists the bucket before copying to validate access.
If it reports `AccessDenied`/`Forbidden`, check that the access key has a
`ReadWrite` or `Editor` bucket role for `TIGRIS_BUCKET_NAME` and that
`TIGRIS_ENDPOINT_URL` and `TIGRIS_REGION` match the key's dashboard details.
Orphan cleanup works with both local and object storage, but the scheduled task
is disabled by default when `USE_S3=True` until you set
`MEDIA_ORPHAN_CLEANUP_ENABLED=True`.

A real PostgreSQL instance is required for testing production migrations
and concurrent reservation and subscription writes.
