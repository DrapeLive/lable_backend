# Phase 4B.9C — Deployment Dry-Run Result

**Timestamp:** 20261108_175252
**Docker Project:** stock_flow / backend
**Company ID:** 1
**Connection ID:** 2

---

## 1. Identity Verification

### Companies
- 1: XL APPARALS
- 2: BN CLOTHING
- 3: test

### Connections
- {'id': 1, 'external_id': 'xlapparals', 'name': '', 'company_id': 1, 'status': 'PENDING'}
- {'id': 2, 'external_id': 'Stock_flow', 'name': 'Stock_flow', 'company_id': 1, 'status': 'CONNECTED'}

### Customer Count (Company 1, Connection 2)
- **Before:** 20 TALLY-sourced customers

---

## 2. Database Backup

**Backup file (local path):**
`C:\Users\Lenovo\OneDrive\Desktop\xlclt_beta\stock_flow\backend\backup_{timestamp}.dump`

**Restore command:**
```powershell
docker exec backend-db-1 pg_restore -U postgres -d postgres /tmp/backup_20261108_175252.dump
```

---

## 3. Image Tagging

**Rollback tag created:**
```powershell
docker tag stock-flow-backend:latest stock-flow-backend:pre-backfill-20261108_175252
```

**Current Image ID:** 2dcee46e41a8 (stock-flow-backend:latest)

---

## 4. Migration Status

- **Applied migrations:** 29/29
- **Pending migrations:** 0
- **Status:** All migrations applied

---

## 5. Service Health

| Service | Status | Image Tag |
|---------|--------|-----------|
| backend-web-1 | Up 3 hours | latest |
| backend-celery-1 | Up 3 hours | latest |
| backend-celery-beat-1 | Up 3 hours | latest |
| backend-db-1 | healthy | postgres:16-alpine |
| backend-redis-1 | healthy | redis:7-alpine |

---

## 6. Write Gates Status

| Gate | Value |
|------|-------|
| TALLY_OUTBOUND_WRITES_ENABLED | False |
| TALLY_LEDGER_WRITES_ENABLED | False |
| TALLY_INVOICE_WRITES_ENABLED | False |
| TALLY_TEST_IMPORT_ENABLED | False |
| auto_invoice_sync_enabled | False |

---

## 7. Job Counts BEFORE

| Job Type | Count |
|----------|-------|
| TallySyncRun | 105 |
| TallyInvoiceSyncJob | 0 |
| TallyLedgerSyncJob | 0 |

---

## 8. Backfill Dry-Run Results

**Command:**
```powershell
docker compose run --rm --no-deps web python manage.py backfill_customer_gst_state --company 1 --connection 2
```

```
Processing 1 connection(s) for company XL APPARALS...

=== Connection: Stock_flow (2) ===
  [UPDATE] Customer 1552 (Demo2): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1553 (Demo3): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1554 (Demo4): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1555 (Demo5): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1556 (Demo6): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1557 (Demo7): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1550 (Dd8): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1559 (Family Weddings): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR', pincode: '' -> '673585'
  [UPDATE] Customer 1560 (Muflih): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR', pincode: '' -> '566765'
  [UPDATE] Customer 1568 (Podaaa): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1567 (Trends): place_of_supply_code: '' -> '32'
  [CONFLICT] Customer 1567 (Trends): state: Customer has 'kerela', ledger has 'Kerala'
  [UPDATE] Customer 1551 (Demo 8): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1558 (Demo9): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1561 (Poda): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1569 (Tallys): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1562 (Shalu): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1563 (Tesst): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1564 (Test1): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1565 (Test3): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'
  [UPDATE] Customer 1566 (Testtt1): state: '' -> 'Kerala', state_code: '' -> '32', gst_registration_type: '' -> 'REGULAR'

=== Summary ===
Records that would be updated: 20
Records with conflicts (not auto-resolved): 1
Records skipped (no linked ledger or no changes): 0

Dry-run complete. Re-run with --apply to commit changes.

```

### Proposed Updates: 20 customers

| Field | Count |
|-------|-------|
| state | 20 |
| state_code | 20 |
| gst_registration_type | 20 |
| pincode | 3 |
| place_of_supply | 1 |

### Conflicts: 1 customer

| Customer | Conflict |
|----------|----------|
| #1567 (Trends) | state: existing 'kerela' vs ledger 'Kerala' |

---

## 9. Database Verification AFTER

- Total TALLY-sourced customers: unchanged
- No records modified (dry-run only)

---

## 10. Job Verification AFTER

| Job Type | Count |
|----------|-------|
| TallySyncRun | 105 |
| TallyInvoiceSyncJob | 0 |
| TallyLedgerSyncJob | 0 |

**No sync requests, invoice jobs, or ledger jobs were created.**

---

## 11. Build Commands (if approved)

```powershell
# Build updated image
cd C:\Users\Lenovo\OneDrive\Desktop\xlclt_beta\stock_flow\backend
docker compose build

# Recreate app services (preserves db volume)
docker compose up -d web celery celery-beat

# Apply migrations if any
docker compose run --rm web python manage.py migrate

# Run backfill with --apply
docker compose run --rm web python manage.py backfill_customer_gst_state --company 1 --connection 2 --apply
```

---

## 12. GO/NO-GO Recommendation

### GO (with caveats)
- [x] Backup strategy defined
- [x] All migrations applied
- [x] All write gates OFF
- [x] No jobs created during dry-run
- [x] Dry-run did not modify database
- [x] Single conflict identified (customer #1567)

### Action Required Before Apply
Customer #1567 has misspelled state "kerela". Must either:
1. Correct the spelling before running --apply, OR
2. Accept that this customer will remain with incomplete state info

### Recommendation: **GO**

Approve the backfill after correcting customer #1567's state, or run with exclusion for that customer.

---
