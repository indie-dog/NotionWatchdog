# Notion Task and Sprint Watchdog

A Python Worker that runs hourly, checks tasks linked to the single active sprint, and stores notification deduplication and sentiment cursors in Cloudflare KV. It needs no added Notion properties, checkboxes, or external database. VADER is the sole direct runtime dependency for sentiment analysis.

## What it does

- Finds the sprint whose date range includes the current UTC date. If overlapping sprints are found, the run fails instead of choosing one arbitrarily.
- Queries tasks with a Notion relation filter for that sprint only, then ignores archived, trashed, and configured done-status tasks.
- Counts human comments with at least `MIN_COMMENT_CHARS` characters that are not recognizable questions as updates. Questions, including common question phrasing without a trailing `?`, do not reset the inactivity clock or appear as updates; short questions are also excluded from short-comment nudges.
- Sends short-comment nudges only to assigned task owners who wrote the short comment; other commenters are not nudged.
- Posts a 48-hour owner reminder and, if no later valid update arrives, escalates to the owner and team leader 48 hours after the reminder.
- Sends the team leader a next-sprint planning email one calendar day before the sprint end date.
- Scores new human comments with VADER plus a small robotics/engineering blocker lexicon; negative flags go only to the team leader's email, with no public mention.
- Sends a daily progress digest at `DAILY_DIGEST_HOUR_UTC` (UTC), listing completed tasks, valid updates, attention events, stalled tasks, and the sprint snapshot.
- Includes a task or sprint link in every email. Resend idempotency keys and KV-backed event state prevent repeat alerts during normal hourly operation.

## Owner update comments

Only the Notion user configured as `MY_NOTION_USER_ID` can use update commands. The watchdog accepts full names and short shorthand forms:

- `/update done` or `/update d` resets the task inactivity clock at the comment time.
- `/update required` or `/update r` flags that an update is required without sending a notification.
- `/update notify` or `/update n` sends the standard "Update required" notification to the task owner and leaves the task flagged as update required.
- `/update notify {contents}` or `/update n {contents}` sends a custom notification. For example, `/update notify Please add test results by Friday` posts and emails:

  ```text
  Ari sent the message below:
  > Please add test results by Friday
  ```

  The Notion comment includes an `Open task` link, and the email includes a task link after the quoted message.
- `/update rn` is shorthand for required plus notify.
- The watchdog replies on the task with command confirmation:
  - `Update clock reset.` for `/update done`
  - `Update required flag set.` for `/update required`
  - `Notification sent to email@emailservice.com.` for `/update notify`
- If an update command cannot be applied or its notification cannot be sent, the task receives `Command failed: ...` with a safe, concise failure reason.
- Commands are checked even when the task is already marked Done. If a different user posts an `/update` command, it is not applied and the task receives a rejection comment. Set `MY_NOTION_USER_ID` to your exact Notion user ID.

## Configure Notion

1. Create a Notion internal integration and share both the task and sprint databases with it.
2. Enable **Read content**, **Read comments**, and **Insert comments** capabilities.
3. Use a task database with a People owner property, a Status property, and a relation to the sprint database. The sprint database needs a Date property containing both the start and end dates.
4. Configure the exact property names in `wrangler.toml`. `DONE_STATUSES` is a comma-separated list; `MIN_COMMENT_CHARS` must be a positive integer. `SENTIMENT_THRESHOLD` must be between -1 and 1, and `DAILY_DIGEST_HOUR_UTC` must be an hour from 0 to 23.
5. Each database must expose exactly one readable data source. The integration must also be able to read the related sprint database.
6. Notion's comments-list API returns unresolved comments only. Keep human update comments unresolved; resolving them hides them from the API and can make an old task look inactive. Existing watchdog marker comments should remain unresolved through the first run after migration so their delivery history can be imported into KV.
7. Notion must expose each task owner/commenter's email to the integration (the Worker also tries the Notion user lookup endpoint). A notification fails explicitly if an email is unavailable.

The sprint date property is treated as a date range. The Worker compares dates in UTC, matching the UTC cron trigger. A sprint without both a start and end date is not considered active. The daily digest runs at or after the configured UTC hour, retrying on a later hourly run if the send or its confirmation log failed.

## Configure secrets

Install `uv` and Node.js, then run `uv sync --group dev`. The deploy script securely prompts for and sets the seven required application secrets after its initial deployment. The webhook verification secret is created later during webhook setup. Never put secret values in `wrangler.toml` or commit them. To set or rotate a single secret manually after the Worker has been deployed:

```powershell
uv run pywrangler secret put NOTION_TOKEN
uv run pywrangler secret put NOTION_DATABASE_ID
uv run pywrangler secret put SPRINTS_DATABASE_ID
uv run pywrangler secret put RESEND_API_KEY
uv run pywrangler secret put MY_NOTION_USER_ID
uv run pywrangler secret put MY_EMAIL
uv run pywrangler secret put FROM_EMAIL
```

`FROM_EMAIL` must be a sender identity verified with Resend. `MY_NOTION_USER_ID` is the team leader's Notion user ID. These seven credentials are Cloudflare Worker secrets; the property names and thresholds are non-secret `[vars]`. Set `NOTION_WEBHOOK_VERIFICATION_TOKEN` as described in the webhook setup below, after retrieving it from the Worker.

For local development, create an untracked `.dev.vars` file with the seven required application secrets. Add `NOTION_WEBHOOK_VERIFICATION_TOKEN` after completing webhook verification. The file is ignored by `.gitignore`.

## Run and deploy

```powershell
uv sync --locked --group dev
uv run pywrangler dev
.\deploy.ps1
```

`deploy.ps1` checks for `uv` and Node.js, syncs the locked dependencies, prompts for all eight `[vars]` values (press Enter to keep each current value), runs the test suite and Wrangler config checks, and performs a deployment dry run. On a real deploy, it temporarily disables the cron trigger, deploys the Worker, securely prompts for the seven required application secrets, then restores the cron trigger and deploys the final version. Wrangler deploys a new version after each secret is set, but the cron remains disabled until all prompts finish. Pass `-DryRun` to run the checks without deploying or changing secrets:

```powershell
.\deploy.ps1 -DryRun
```

The `0 * * * *` cron trigger runs at minute zero every hour. To manually run a check against a local or deployed Worker, make an authenticated POST using the Notion token as the bearer credential:

```powershell
Invoke-WebRequest -Method POST `
  -Uri http://localhost:8787/run `
  -Headers @{ Authorization = "Bearer <NOTION_TOKEN>" }
```

To test Resend without running the watchdog, send an authenticated request to `/test-email`. It sends exactly one example to the configured `MY_EMAIL` and does not access or modify Notion tasks or comments:

```powershell
Invoke-WebRequest -Method POST `
  -Uri http://localhost:8787/test-email `
  -Headers @{ Authorization = "Bearer <NOTION_TOKEN>" }
```

`GET /health` is a read-only health check. Both `/run` and `/test-email` require the `NOTION_TOKEN` bearer credential; do not expose unauthenticated email triggers. Avoid running `/run` at the same time as the scheduled trigger because KV is eventually consistent and does not provide atomic locks.

## Immediate Notion comment webhooks

The Worker exposes `POST /webhook` for near-real-time comment updates. The existing hourly cron remains enabled as a fallback for inactivity reminders and other scheduled checks.

### 1. Deploy a publicly reachable Worker

Run `.\deploy.ps1` or deploy manually. The public endpoint is:

```text
https://<your-worker-name>.<your-workers-subdomain>.workers.dev/webhook
```

If the Worker uses a custom domain, use `https://<your-domain>/webhook` instead. The URL must use HTTPS and must remain public because Notion will send it events directly.

Confirm the endpoint is live before creating the subscription:

```powershell
Invoke-WebRequest -Method GET -Uri https://<your-worker-domain>/health
```

This is a read-only health check and should return `ok`.

### 2. Configure the Notion connection

1. Open the Notion developer connection settings.
2. Select the internal connection that uses `NOTION_TOKEN`.
3. Confirm that the connection has **Read comments** and **Insert comments** capabilities.
4. Share the task and sprint databases and their task pages with the connection.
5. Open the connection's **Webhooks** tab.
6. Select **Comment created** events such as `comment.created` or `page.discussion.comment.created`. Do not select comment deletion or unrelated page events unless they are needed later.
7. Enter the deployed `/webhook` URL exactly as shown above.

The webhook URL cannot be changed after verification. Delete and recreate the subscription if the URL needs to change.

### 3. Verify the subscription

When Notion creates the subscription, it sends a one-time payload containing `verification_token` to `/webhook`. The Worker stores this token briefly in `WATCHDOG_STATE` and returns success without echoing or logging the secret. Retrieve it through the authenticated one-time endpoint:

1. Create the subscription in Notion.
2. Before completing verification, request the token using your existing `NOTION_TOKEN`:

```powershell
$headers = @{ Authorization = "Bearer <NOTION_TOKEN>" }
$verification = Invoke-RestMethod `
  -Method GET `
  -Uri https://<your-worker-domain>/webhook/verification-token `
  -Headers $headers
$verification.verification_token
```

The endpoint returns the token and deletes it from KV. The pending token expires if not retrieved within 15 minutes. KV can take a short time to replicate between Cloudflare locations, so if retrieval says no token is pending, wait briefly and retry.

3. Store the returned value as a Worker secret:

```powershell
uv run pywrangler secret put NOTION_WEBHOOK_VERIFICATION_TOKEN
```

When prompted, paste the token retrieved above. Then paste the same value into Notion's **Verify subscription** dialog and complete verification. Do not expose or commit this token. It is used to validate `X-Notion-Signature` on later event deliveries. Rotating the token requires updating the Worker secret and recreating or reconfiguring the webhook subscription according to Notion's verification process.

### 4. Verify event deliveries

Add a normal comment to a shared task page. The connection should deliver a signed `comment.created` event within about a minute, and the Worker will run immediately.

The webhook returns:

- `200` with `{"ok":true,...}` for a processed comment event.
- `200` with `{"ok":true,"ignored":true}` for an unrelated event type.
- `400` for invalid JSON.
- `401` for an invalid or missing `X-Notion-Signature`.
- `503` if `NOTION_WEBHOOK_VERIFICATION_TOKEN` is missing.
- `500` if processing the comment fails.

No signature is generated by the Notion verification request itself. The Worker only validates signatures after the verification token secret is configured.

### 5. Test and monitor

Use the Worker log tail:

```powershell
uv run pywrangler tail
```

Look for `notion_webhook_processed` after a valid comment event. A processing error appears as `notion_webhook_error`. Invalid signatures, missing configuration, or other setup problems should result in HTTP status errors visible in Wrangler logs and/or the Notion webhook delivery history.

For update commands, look for `notion_webhook_processed`, then `admin_command_received` with the task and comment IDs. If the commenter is not configured in `MY_NOTION_USER_ID`, the Worker logs `admin_command_rejected` and posts an explanation on the task. Command processing failures are logged as `admin_command_error`. Commands are processed on Done tasks too.

During setup, run `uv run pywrangler tail` before clicking **Resend token** in Notion. A successful verification callback logs `notion_webhook_verification_received` without logging the token. If this event does not appear, confirm the subscription's URL is exactly the deployed `/webhook` endpoint and resend the token. After the log appears, wait briefly for KV replication and retry the authenticated retrieval request. Retrieve within 15 minutes.

### Delivery behavior

- Comment webhooks trigger the immediate Watchdog run for update commands and recent human sentiment comments.
- Bot-authored comment webhooks are ignored to prevent the Worker from retriggering itself on its own confirmation/reminder comments.
- The initial watcher still polls during the hourly cron and therefore remains the recovery mechanism for missed or retried deliveries.
- KV deduplication prevents duplicate emails and comment confirmations when webhook and cron runs overlap.
- Notion may retry failed deliveries; repeated event delivery is safe because command and notification actions are deduplicated by comment ID.

## KV-backed state

`wrangler.toml` binds a KV namespace as `WATCHDOG_STATE`. Wrangler automatically provisions it on the first deploy and writes the namespace ID into the config; local development gets a persistent local namespace. To use an existing namespace instead, add its ID to the `[[kv_namespaces]]` block. No D1 database or Python KV package is required.

The Worker stores one compact JSON state value per active sprint. It tracks the sentiment cursor and deduplication timestamps for short-comment nudges, inactivity reminders and escalations, sentiment emails, the sprint-end planning alert, and the daily digest. The value expires after 90 days without updates. Existing unresolved watchdog marker comments and daily digest confirmation lines are imported as a migration fallback so recorded alerts are not resent. New Notion comments are human-readable notifications, not the state ledger; the daily digest still leaves its requested confirmation comment on the Sprint page.

KV updates are eventually consistent across Cloudflare locations. Resend idempotency keys reduce duplicate emails if a run is retried, but avoid overlapping manual and scheduled runs. The integration must continue to be able to read human comments and add comments to task and sprint pages.
