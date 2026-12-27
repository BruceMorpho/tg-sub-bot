# Telegram channel subscription bot (first channel)

Existing production environment variables, channel, webhook, database and
daily cron schedule stay unchanged. This upgrade is intended to preserve each
existing subscription's user ID, name and expiry, including lifetime records.

- Admin-only dashboard, paginated subscriber list, pending approvals, find,
  add/renew, expiring soon, backup/export, settings and private slash commands.
- New or returning members trigger admin plan buttons. Existing members are not
  renewed or removed merely by joining. Double taps cannot extend a plan twice.
- A receipt action prepares English channel name, plan, activation, effective
  start and expiry times for the admin to send from their own account. Users
  with public usernames have a prefilled chat link; others can copy the receipt.
- Expiring subscription reminders are in English and include the channel and
  expiry time. The existing optional admin-selected Send via bot remains.
- One-tap removal is an explicit administrator action. The existing scheduled
  expiry cleanup rechecks the record under a lock and never removes lifetime
  subscribers. It retains its original daily cron schedule.
- Daily snapshots are stored in this database, with 14 daily dates retained;
  keep an independent exported backup for disaster recovery. Error alerts and
  sanitized timing diagnostics are included.
- Database initialization adds nullable plan metadata and namespaced tgsub1_
  auxiliary tables only. It never replaces the subscriptions table, updates
  existing subscription dates, or connects to the second bot database.
- Preview deployments cannot process Telegram webhooks or execute cron.
  There is no webhook re-registration route. No payment integration.

## Verification
Tests use disposable local PostgreSQL and mocked Telegram, including a
migration regression with 470 synthetic legacy subscriber records. The
production database must be backed up and the specific Vercel project and
database connection verified before merging. Do not manually run the cron
during the release because it can remove expired channel members.
