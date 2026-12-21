# StockFlow agent order notifications

An agent's order becomes eligible for notification when placement commits. Saving a draft, a failed placement, and replaying a successful submission do not create another alert. Django uses the selected company notification admin for both its existing web push and Firebase Cloud Messaging senders. The Admin app opens the order details page from the push data.

- **Title** `New Order Received`
- **Body** `Agent {agentName} has taken a new order. Order ID: {orderId}`

## Backend rollout

1. Apply Django migration `business.0015_order_notification_admin` with `python manage.py migrate`. The migration selects an admin only when the company has exactly one active admin with access to all company orders. Newly provisioned company admins are selected during setup.
2. In Firebase Console, open the project used by the Admin Android app. Enable the Firebase Cloud Messaging API and provision a server-side service account with permission to send messages in that project. Firebase Admin uses the FCM HTTP v1 API. [Firebase server setup](https://firebase.google.com/docs/cloud-messaging/server)
3. Mount the service-account JSON as a restricted secret and set `FIREBASE_CREDENTIALS` to its absolute path on the Django/Celery deployment. For example, set `FIREBASE_CREDENTIALS=/run/secrets/firebase-service-account.json` in the worker environment. Keep the JSON out of Git, mobile assets, and client configuration. The push credential is separate from the optional Firebase Authentication configuration.
4. Run the existing Redis/Celery services and restart the backend and workers with the updated code. Broker or Firebase failures leave committed orders available. Delivery uses the existing best-effort queue. Logs identify configuration and delivery failures by task and database ID without including registration tokens.

## Android Admin app

1. Register an Android app with package `com.lable.admin` in the same Firebase project as the worker credential. Download its client `google-services.json` to `lable_admin_app/android/app/google-services.json`. The existing Gradle integration applies this file in regular builds. Isolated fixture builds intentionally omit Firebase. [Firebase Flutter setup](https://firebase.google.com/docs/cloud-messaging/flutter/get-started)
2. Build the Admin app against the same Django backend the Agent app uses. Set the normal `API_BASE_URL` Dart define as appropriate for the environment.
3. Sign in as a company admin and allow notifications when prompted. On Android 13 or later, check the system permission and the **Stock Flow** notification channel under the app's system settings. Open the app once to initialize Firebase and register the device. [Receive FCM messages in Flutter](https://firebase.google.com/docs/cloud-messaging/flutter/receive)
4. In **Settings → Order Notifications**, select the company admin who should receive agent orders and save. Use **No recipient** to turn off this alert. Only active company admins with unrestricted company order access are selectable. The Agent app requires no changes to send these alerts.

## API behavior

| Endpoint | Behavior |
| --- | --- |
| `GET /api/notification/order-notifications/` | Returns the selected `admin_id` or `null`, plus eligible `admins` for the authenticated company admin. |
| `PUT /api/notification/order-notifications/` | Accepts `{"admin_id": 34}` or `{"admin_id": null}`. The server checks company membership, role, activity, and order scope. |
| `POST /api/notification/register-token/` | Accepts `token`, `platform`, and optional `previous_token`. The authenticated account owns the device registration. Rotation removes the previous token only when it belongs to that account. |
| `POST /api/notification/unregister-token/` | Removes the supplied token only from the authenticated account. |

A queued notification is discarded if the recipient changes, becomes ineligible, or loses access to the order before delivery. Firebase-confirmed invalid registration tokens are removed. A provider outage or sender-project mismatch does not remove otherwise usable tokens. [Firebase token management](https://firebase.google.com/docs/cloud-messaging/manage-tokens)

## Device verification

1. Sign in on two Admin devices with different accounts from the same company. Select one account under **Order Notifications**.
2. From the Agent app, save a draft. Neither Admin device should receive a new-order alert. Place that draft and confirm the selected account receives the stated title and message. The other account should not receive it.
3. Repeat with the selected Admin app in the foreground, in the background, and normally terminated. Tap the notification each time and check that it opens the same order. Android may withhold delivery while the app is force-stopped in system settings, until it is reopened.
4. Deny and then re-enable notifications in Android settings. Reopen the app and verify registration resumes. Reinstall with a test account to exercise a fresh token, and verify stale registration cleanup in the worker logs.
5. Sign out or switch accounts, then verify the old account's targeted push cannot open an order in the new session. Change the company recipient and confirm that the next order reaches only the new recipient.
