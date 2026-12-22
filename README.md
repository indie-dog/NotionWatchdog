# Notion Task and Sprint Watchdog

A Python Worker that runs hourly, checks tasks linked to the single active sprint, and uses Notion page comments as its durable notification ledger. It needs no added Notion properties, KV, or D1. VADER is the sole direct runtime dependency for sentiment analysis.

## What it does

- Finds the sprint whose date range includes the current UTC date. If overlapping sprints are found, the run fails instead of choosing one arbitrarily.
- Queries tasks with a Notion relation filter for that sprint only, then ignores archived, trashed, and configured done-status tasks.
- Counts human comments with at least `MIN_COMMENT_CHARS` characters as updates. Short comments are excluded from the inactivity clock and get one tagged comment and one email per source comment.
- Posts a 48-hour owner reminder and, if no later valid update arrives, escalates to the owner and team leader 48 hours after the reminder.
- Sends the team leader a next-sprint planning email one calendar day before the sprint end date.
- Scores new human comments with VADER plus a small robotics/engineering blocker lexicon; negative flags go only to the team leader's email, with no public mention.
- Sends a daily progress digest at `DAILY_DIGEST_HOUR_UTC` (UTC), listing completed tasks, valid updates, attention events, stalled tasks, and the sprint snapshot.
- Includes a task or sprint link in every email. Resend idempotency keys and comment markers make retries safe during normal hourly operation.

## Configure Notion

1. Create a Notion internal integration and share both the task and sprint databases with it.
2. Enable **Read content**, **Read comments**, and **Insert comments** capabilities.
3. Use a task database with a People owner property, a Status property, and a relation to the sprint database. The sprint database needs a Date property containing both the start and end dates.
4. Configure the exact property names in `wrangler.toml`. `DONE_STATUSES` is a comma-separated list; `MIN_COMMENT_CHARS` must be a positive integer. `SENTIMENT_THRESHOLD` must be between -1 and 1, and `DAILY_DIGEST_HOUR_UTC` must be an hour from 0 to 23.
5. Each database must expose exactly one readable data source. The integration must also be able to read the related sprint database.
6. Notion's comments-list API returns unresolved comments only. Keep human update threads and watchdog marker comments unresolved; resolving them hides them from the API and can make an old task look inactive or cause a notification to be repeated.
7. Notion must expose each task owner/commenter's email to the integration (the Worker also tries the Notion user lookup endpoint). A notification fails explicitly if an email is unavailable.

The sprint date property is treated as a date range. The Worker compares dates in UTC, matching the UTC cron trigger. A sprint without both a start and end date is not considered active. The daily digest runs at or after the configured UTC hour, retrying on a later hourly run if the send or its confirmation log failed.

## Configure secrets

Install `uv` and Node.js, then run `uv sync --group dev`. Add secrets interactively; never put these values in `wrangler.toml` or commit them:

```powershell
uv run pywrangler secret put NOTION_TOKEN
uv run pywrangler secret put NOTION_DATABASE_ID
uv run pywrangler secret put SPRINTS_DATABASE_ID
uv run pywrangler secret put RESEND_API_KEY
uv run pywrangler secret put MY_NOTION_USER_ID
uv run pywrangler secret put MY_EMAIL
uv run pywrangler secret put FROM_EMAIL
```

`FROM_EMAIL` must be a sender identity verified with Resend. `MY_NOTION_USER_ID` is the tean leader's Notion user ID. All seven credentials/configuration values above are Cloudflare Worker secrets; the property names and thresholds are non-secret `[vars]`.

For local development, create an untracked `.dev.vars` file with the same seven key/value pairs. It is ignored by `.gitignore`.

## Run and deploy

```powershell
uv sync --group dev
uv run pywrangler dev
uv run pywrangler deploy
```

The `0 * * * *` cron trigger runs at minute zero every hour. To manually run a check against a local or deployed Worker, make an authenticated POST using the Notion token as the bearer credential:

```powershell
Invoke-WebRequest -Method POST `
  -Uri http://localhost:8787/run `
  -Headers @{ Authorization = "Bearer <NOTION_TOKEN>" }
```

`GET /health` is a read-only health check. `/run` is intentionally authenticated; do not expose an unauthenticated trigger that can send team emails.

## Comment-based state

Since the design disallows external state, the active Sprint page stores opaque sentiment-processing, daily-attention, and digest markers. These markers contain no comment text or sentiment score and do not tag anyone. Task reminder comments retain their existing delivery markers. Sentiment scans use the last successful hourly cursor, and each alert uses a stable Resend idempotency key.

The Notion comments endpoint only exposes unresolved comments. No new status columns, checkboxes, databases, or Cloudflare storage bindings are created.
