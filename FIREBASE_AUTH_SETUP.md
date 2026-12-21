# StockFlow account recovery and Firebase Auth

## Architecture

Django owns the StockFlow user ID, roles, company membership, and business data. Legacy accounts still use their Django password. An account enrolled in Firebase keeps its existing Django user ID, stores a unique Firebase UID, and loses its usable Django password. Firebase becomes the password and recovery authority for that account.

The Android Admin app, the Android and iOS Agent app, and the Next.js Super Admin console use the existing Django login and session APIs. Tally setup also uses the Django login API for pairing; its installed connector keys are separate machine credentials. Firebase credentials never become StockFlow cookies or client bearer tokens. For an enrolled account, Django submits the password to Identity Toolkit, verifies the Firebase ID token with the Admin SDK, and issues the existing StockFlow session. Authorization continues to check the live Django user and company. Protected Firebase-backed sessions also check the provider's current account and revocation state. Firebase outages cause those sessions to fail closed.

All three recovery forms use the same Django endpoint. A background worker sends Django recovery mail through SMTP for legacy accounts. It uses Firebase-managed email and Firebase's hosted reset page for enrolled accounts. Django hosts the legacy reset form, Firebase activation and confirmed email-change forms, and clean return pages. There is no new Firebase client dependency, Next.js API route, Firestore, or Realtime Database. The existing Firebase Cloud Messaging SDKs and service credentials remain separate from password authentication. Django's Firebase Admin and HTTP libraries are already present.

## Configuration

Use a separate Firebase Authentication project and a separate Django database, Redis instance or namespace, SMTP setup, and HTTPS recovery origin for each environment. Use the same Firebase Auth project for every StockFlow login surface in a given environment.

| Setting | Use |
| --- | --- |
| `AUTH_PUBLIC_ORIGIN` | Public Django origin used for mail links and app return links. Example `https://accounts.example.com`. Use loopback HTTP only for local development. This value is not taken from a request Host header. |
| `AUTH_PLATFORM_LOGIN_URL` | Exact approved console login URL. Example `https://console.example.com/login`. |
| `AUTH_RECOVERY_REDIS_URL` | Shared Redis URL used for recovery limits. Defaults to the Celery broker URL. Use a Redis URL even if Celery uses a different broker. |
| `AUTH_RECOVERY_PROXY_NETWORKS` | Comma-separated CIDRs for proxies you control. Configure the ingress to overwrite or safely append the client address. An empty setting uses the socket peer address. |
| `AUTH_RECOVERY_RESEND_SECONDS` | Per-address spacing, 60 seconds by default. |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `DEFAULT_FROM_EMAIL` | Existing SMTP settings for Django reset, activation, and verified email-change messages. Use a verified sender and configure SPF, DKIM, and DMARC. |
| `FIREBASE_AUTH_ENABLED` | Enables Firebase sign-in, Firebase recovery, and reconciliation. Defaults to false. Do not turn this off for an environment with enrolled accounts. |
| `FIREBASE_ENROLLMENT_ENABLED` | Permits newly approved Firebase enrollments. Defaults to false. Turn this off to pause enrollment independently of sign-in. |
| `FIREBASE_PROJECT_ID`, `FIREBASE_AUTH_API_KEY` | Target project ID and API key authorized for the Identity Toolkit API in that project. Keep the backend key server-side and apply appropriate service and caller restrictions. |
| `FIREBASE_AUTH_CREDENTIALS` or `GOOGLE_APPLICATION_CREDENTIALS` | Prefer Application Default Credentials through a runtime identity. If necessary, mount a restricted service-account file outside source control and set its path. The dedicated auth SDK app validates the credential project. |
| `FIREBASE_AUTH_EMULATOR_HOST` | Export a loopback host and port as a **process environment variable** for local emulator use only. Django rejects this setting unless its allowed hosts are loopback-only. Use a demo Firebase project and a disposable database. |
| `AUTH_ANDROID_APP_LINKS` | JSON object mapping each Android application ID to SHA-256 signing-certificate fingerprints. Use the certificate for each distributed build, including Play App Signing where applicable. |
| `AUTH_IOS_AGENT_APP_ID` | Verified Apple application identifier, in `TEAM_ID.bundle-id` form. |

Keep actual environment files and service-account files out of Git. Disable request-body logging on login, recovery, and enrollment endpoints. Do not log upstream Identity Toolkit request URLs, authorization headers, or raw exceptions.

### Firebase Console setup

1. Enable Email/Password Authentication and email enumeration protection for the target project. Use Identity Platform's client permissions to disable public sign-up and deletion. StockFlow does not authorize a Firebase UID unless it is mapped to an existing Django user.
2. Keep the Firebase-hosted handler for password reset in Authentication templates. Set StockFlow's sender name and recovery branding. Add the public Django recovery host to Authorized Domains. The backend sends a fixed continuation URL and opens the web handler first.
3. Configure a minimum password length of 12 in enforce mode. Test the provider's actual password policy and align any additional rules with the support documentation.
4. Provision a least-privilege runtime identity that can read, create, update, disable, and revoke project users. Validate the Identity Toolkit API key and provider settings in a development project before enabling the pilot. Review per-project email and API quotas. Alert on provider delivery errors, throttling, spikes in failed logins, and reconciliation failures.
5. Run the complete hosted reset and new-password sign-in journey with an internal test mailbox. If provider protection challenges or quotas prevent the server-mediated request from sending, keep Firebase enrollment paused and resolve the configuration. The Django service does not retry a provider request with an uncertain delivery result.

Firebase deployment references

- [User import formats and supported iteration counts](https://firebase.google.com/docs/auth/admin/import-users)
- [Email enumeration protection](https://docs.cloud.google.com/identity-platform/docs/admin/email-enumeration-protection)
- [Project account permissions](https://docs.cloud.google.com/identity-platform/docs/reference/rest/v2/Config)
- [Hosted email actions and continuation URLs](https://firebase.google.com/docs/auth/web/passing-state-in-email-actions)
- [Session revocation](https://firebase.google.com/docs/auth/admin/manage-sessions)
- [Authentication and email delivery quotas](https://firebase.google.com/docs/auth/limits)

### Flutter

Both apps send recovery to the configured Django API. Keep the existing build-time `API_BASE_URL` conventions: the Agent app expects the `/api` suffix, and the Admin app expects the origin. Build both apps with `AUTH_RECOVERY_RESEND_SECONDS` set via Dart define if the default of 60 is changed. A throttled response can extend this timer.

The shipping Android package IDs in the repositories are `com.lable.admin` and `com.lable.agent`. Supply `stockflowRecoveryHost` as a Gradle property for each signed build. For example, use `ORG_GRADLE_PROJECT_stockflowRecoveryHost=accounts.example.com` in the release shell. Check the app-specific Android paths `/account/app/admin/` and `/account/app/agent/` with a signed build. The Django `/.well-known/assetlinks.json` response must list the corresponding package and release fingerprint.

For Agent iOS, verify the signed bundle ID and team in Apple Developer. The checkout uses `com.example.xlapparalsApp`, which may differ from your distribution build. Enable Associated Domains, regenerate the provisioning profile, then create the ignored `ios/Flutter/Recovery.local.xcconfig` with:

```xcconfig
STOCKFLOW_RECOVERY_HOST = accounts.example.com
STOCKFLOW_RECOVERY_ENTITLEMENTS = Runner/Recovery.entitlements
```

Set the full team and bundle identifier on Django for `/.well-known/apple-app-site-association`. The signed app claims only the clean return URL, which contains no reset code. Users can open either mobile app manually if the app link is unavailable. Firebase Auth requires no generated Flutter options or additional client credentials for this flow. Keep each app's existing app-specific FCM configuration.

### Next.js

Set `NEXT_PUBLIC_DJANGO_API_URL` to the public HTTPS Django origin before building a production console. The repository's localhost default is for development. Add the exact console origin to Django's `CORS_ALLOWED_ORIGINS` and existing platform console origin configuration. Set `NEXT_PUBLIC_AUTH_RECOVERY_RESEND_SECONDS` if changing the default. Recovery makes a direct browser-to-Django request. No `NEXT_PUBLIC_FIREBASE_*` values or browser Firebase Auth SDK are needed.

## API and account operations

| Endpoint | Purpose |
| --- | --- |
| `POST /api/auth/forgot-password/` | Accepts `{"email":"person@example.test","client":"agent"}`. The optional client is one of `agent`, `admin`, or `console`. Valid requests return `202` with `success` and a generic `message`. Nonexistent, inactive, suspended, and suppressed addresses have that same response. Invalid input returns `400`. IP throttling returns `429` with `Retry-After`. A disabled or unavailable recovery service returns `503`. |
| `POST /api/auth/reset-password/` | Legacy Django code confirmation with `token` and `password`. Success returns `200`. Invalid, expired, reused, or wrong-authority links and weak passwords return `400`. Codes come only from the user's mail. Firebase action codes are handled by Firebase. |
| `POST /api/auth/users/<id>/password-reset/` | Authorized staff can queue a reset for staff or agents in their tenant according to their existing privileges. The Super Admin console uses this for company administrator accounts. It never shows a password or code. |
| `POST /api/auth/change-firebase-email/` | The signed-in Firebase-backed account requests a change with `{"email":"new-address@example.test"}`. The new address must be confirmed from its mailbox and the account must prove its current password before the server changes the mapping. |
| `POST /api/auth/users/<id>/change-firebase-email/` | Authorized managers can send the same proof request for a managed account. The Admin app uses this when editing a Firebase-backed agent. The agent must still prove the current password and possession of the new email. |
| `/api/password/`, `/api/password/confirm/`, `/api/password/validate_token/` | Compatibility entry points routed through StockFlow's recovery service. Old keys from the retired third-party flow require requesting a new link. Its tables and package are retained for migration compatibility. |

The recovery worker rechecks status and eligibility at delivery time. IP limits default to ten requests per fifteen minutes. The broker silently suppresses per-address repeats during the cooldown and after five accepted requests in a 24-hour window. Delivery records have short retention and drop addresses and IPs after processing.

Django reset codes expire after 30 minutes and are stored as digests. Redemption locks the user and consumes outstanding codes in the same transaction as the password write. An account-generation change invalidates prior access tokens, refresh families, platform sessions, Django browser sessions, and realtime tickets. Websocket heartbeat and delivery check the generation and Firebase session authority. Firebase password reset invalidates provider credentials; the backend checks provider revocation before honoring StockFlow sessions for those accounts.

## Deployment and account migration

1. Back up the environment and verify snapshot restore. Plan a coordinated deployment for the backend and workers. Stop recovery traffic during the migration so old and new code cannot write different token formats concurrently. Apply Django migration `accounts.0010_account_recovery` as part of `python manage.py migrate`, then run `python manage.py collectstatic --noinput`. The migration digests still-live legacy StockFlow codes and binds them to the existing account email. It does not enroll users or send mail.
2. Start the backend, Celery workers, and Celery beat. Confirm the recovery queue drains, SMTP delivers to a test mailbox, the public recovery pages and static assets load over HTTPS, and the console origin can call the API. Deploy the three clients and verify the entry points, neutral messages, return routes, and rate limits.
3. Run `python manage.py manage_firebase_auth` against the approved environment to audit aggregate account status and password formats without mailing or writing account data. Resolve case-insensitive email conflicts, shared addresses, invalid addresses, and unexpected provider UID conflicts manually. No password hashes are imported. A previously unverified address is verified through actual mailbox possession, with the current Django password required to complete migration.
4. After development verification and explicit rollout approval, enable Firebase sign-in and enrollment for the environment. Use `python manage.py manage_firebase_auth --user-id 42 --apply` only for an owner-approved test account or cohort. Repeat `--user-id` for multiple accounts. The operator command sends an activation message. An existing unexpired activation prevents duplicate delivery. The user follows the proof link, supplies the current Django password, and chooses a new password. Django reserves an immutable UID, provisions the Firebase account disabled, switches the authority in a database transaction, and then enables the account. A failed transaction leaves the original Django credential usable and the reserved Firebase account disabled.
5. Check progress and retry pending provider state changes with `python manage.py manage_firebase_auth --user-id 42 --reconcile --apply`. On a provider conflict, compare the approved account, stored reservation, and environment configuration. Never link a Firebase record based on email alone. If a password was lost before activation, complete legacy recovery, then approve and issue a fresh activation.
6. Advance the pilot only after confirming the new password works in each authorized client, the old password fails, previous sessions fail, and Tally pairing with the new admin password succeeds. Inspect company suspension, agent deactivation, provider revocation, and authorized admin email edits and recovery actions.

### Rollback

Disable enrollment to pause expansion. Existing enrolled users must continue to use Firebase for sign-in and recovery. Roll back to a backend release that understands the identity mapping and session generation. Do not reverse the digest migration, recreate old raw codes, or restore a mapped user's unusable Django password from a backup as routine rollback. A pre-cutover failed enrollment can be left disabled and reconciled later. If Firebase is unavailable after cutover, show a temporary failure and restore the provider configuration before resuming. Recovery links issued in an outage are subject to the normal expiry and cooldown.

## Verification checklist and owner actions

- The local SQLite run passed 55 backend tests and skipped four PostgreSQL-dependent cases. It covered account recovery, session revocation, platform authorization, sync ticket APIs, and item creation. The migration was rehearsed against an in-memory database, and Django collected the hashed recovery assets successfully.
- Both Flutter widget suites passed, including signed-out recovery, login, and the Admin agent and PIN screens. Next.js unit tests, type checks, and production build passed. The browser smoke test is included for a host that can run the Next.js development server.
- The broader WebSocket harness timed out on the unchanged backend as well as this checkout. The recovery suite separately exercises the consumer's revoked-session delivery checks. This workspace blocked the sockets required by local Redis, PostgreSQL, and the Firebase Auth Emulator. Those services and real Firebase email were not exercised here.
- Verify the Django account, platform, and realtime regression suites against PostgreSQL with production-compatible guards. Run Redis limits against a shared test instance and test concurrent reset redemption.
- Run both Flutter widget suites and the Next.js unit, type, production build, and browser checks.
- Exercise Firebase Auth Emulator where available and verify actual mail delivery and the hosted action page against a separate development Firebase project. Use controlled internal addresses only.
- Verify expired, reused, weak-password, tampered return, disabled account, network failure, and duplicate request cases. Confirm previously issued credentials are rejected on HTTP and realtime paths.
- Provision approved HTTPS origins, signing fingerprints and profiles, Firebase IAM and project settings, SMTP, and Redis. Production email delivery, Firebase quotas, and signed mobile link associations require project-owner access. No production migration, enrollment, credential provisioning, or deployment is performed by the repository implementation.

## Implementation inventory

Paths below are relative to each project. Existing edits to unrelated product features are outside this inventory.

### Django backend

Created

- `FIREBASE_AUTH_SETUP.md`
- `apps/accounts/enrollment.py`
- `apps/accounts/firebase_identity.py`
- `apps/accounts/identity.py`
- `apps/accounts/management/commands/manage_firebase_auth.py`
- `apps/accounts/migrations/0010_account_recovery.py`
- `apps/accounts/recovery.py`
- `apps/accounts/recovery_views.py`
- `apps/accounts/static/accounts/recovery.css`
- `apps/accounts/static/accounts/recovery.js`
- `apps/accounts/tasks.py`
- `apps/accounts/templates/accounts/credential_form.html`
- `apps/accounts/templates/accounts/credential_result.html`
- `apps/accounts/templates/accounts/recovery_base.html`
- `apps/accounts/test_recovery.py`

Modified

- `.env.example`, `.gitignore`
- `apps/accounts/admin.py`, `apps/accounts/authentication.py`, `apps/accounts/models.py`, `apps/accounts/serializers.py`, `apps/accounts/urls.py`, `apps/accounts/views.py`
- `apps/agents/serializers.py`
- `apps/business/platform.py`, `apps/business/platform_sessions.py`, `apps/business/platform_urls.py`, `apps/business/views.py`
- `apps/sync/consumers.py`, `apps/sync/tickets.py`
- `config/settings.py`, `config/urls.py`

### Flutter Admin

Created `test/password_recovery_test.dart`.

Modified

- `android/app/build.gradle.kts`, `android/app/src/main/AndroidManifest.xml`
- `lib/core/api/api_client.dart`, `lib/core/router/app_router.dart`, `lib/data/repositories.dart`, `lib/models/models.dart`
- `lib/features/auth/forgot_screen.dart`, `lib/features/auth/reset_screen.dart`, `lib/features/profile/company_settings_screen.dart`, `lib/features/users/agent_detail_screen.dart`

### Flutter Agent

Created `ios/Runner/Recovery.entitlements`, `lib/features/auth/presentation/pages/forgot_password_page.dart`, and `test/password_recovery_test.dart`.

Modified

- `.gitignore`, `android/app/build.gradle.kts`, `android/app/src/main/AndroidManifest.xml`
- `ios/Flutter/Debug.xcconfig`, `ios/Flutter/Release.xcconfig`, `ios/Runner.xcodeproj/project.pbxproj`
- `lib/core/constants/api_constants.dart`, `lib/core/network/dio_interceptor.dart`, `lib/core/routes/app_router.dart`, `lib/core/routes/route_name.dart`
- `lib/features/auth/presentation/bloc/auth_bloc.dart`, `lib/features/auth/presentation/pages/login_page.dart`

### Next.js Super Admin

Created `app/forgot-password/page.tsx` and `tests/browser/recovery.spec.ts`.

Modified `.env.example`, `app/login/page.tsx`, `app/(console)/companies/[id]/page.tsx`, `components/ui.tsx`, `lib/api.ts`, and `tests/platform-api.test.ts`.
