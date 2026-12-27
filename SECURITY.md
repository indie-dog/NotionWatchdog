# Security Policy

> **Note:** This is a personal side project maintained on a best-effort basis in my spare time. There is no dedicated security team or bug bounty program, so I appreciate your patience and responsible disclosure.

## Supported Versions

Only the latest commit on the `main` branch is maintained on a best-effort basis.

| Version / Branch | Supported |
| ---------------- | --------- |
| `main` (latest)  | Yes (best effort) |
| Older commits    | No        |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue, pull request, or discussion for security vulnerabilities.

Instead, report issues privately using **GitHub Private Vulnerability Reporting**:
1. Go to the **Security** tab of this repository.
2. Click **Report a vulnerability** to open a private advisory draft.

*(Optional: If private reporting is unavailable, you may email `security@lionwise.co.uk` with the subject `[Security] Notion Task and Sprint Watchdog`.)*

### What to Include
- A clear description of the issue and its potential impact.
- Step-by-step reproduction instructions or a minimal proof of concept.
- Any relevant Wrangler logs (`uv run pywrangler tail`) with tokens, IDs, and email addresses redacted.

Because this is a solo side project, response times can vary, but I aim to acknowledge reports within **7 days** and share updates as I work on a fix.

## Scope

### In Scope
- **Worker HTTP endpoints:** Authentication, authorization, and signature verification on `POST /webhook`, `POST /run`, `POST /test-email`, `GET /webhook/verification-token`, and `GET /health`.
- **Command authorization:** Enforcement of `MY_NOTION_USER_ID` access controls on `/update` Notion comment commands.
- **Secret and state isolation:** Exposure of credentials or private task/sentiment data in logs, Notion comments, emails, or `WATCHDOG_STATE` KV entries.
- **Dependencies:** Vulnerabilities in the Python Worker code or direct runtime dependencies (`vaderSentiment`).

### Out of Scope
- Automated vulnerability scanning, denial-of-service (DoS), or rate-limit testing against live `*.workers.dev` or custom endpoints.
- Vulnerabilities in third-party platforms themselves (Cloudflare, Notion, Resend, or GitHub).
- Issues caused by self-hosted misconfigurations (e.g., committing `.dev.vars`, placing secrets in `wrangler.toml`, or exposing `NOTION_TOKEN`).
- Social engineering, phishing, or requests for bug bounties/financial rewards.

## Self-Hosting Security Expectations

If you deploy your own instance of this project, keep these boundaries intact:
- **No secrets in config:** Store all tokens, API keys, and sensitive IDs (`NOTION_TOKEN`, `RESEND_API_KEY`, `NOTION_WEBHOOK_VERIFICATION_TOKEN`, etc.) as Cloudflare Worker secrets or in an untracked local `.dev.vars` file—never in `wrangler.toml`.
- **Bearer-protected admin routes:** Keep `/run`, `/test-email`, and `/webhook/verification-token` protected behind `Authorization: Bearer <NOTION_TOKEN>`.
- **Webhook signature verification:** Always configure `NOTION_WEBHOOK_VERIFICATION_TOKEN` so `/webhook` validates `X-Notion-Signature` on incoming Notion events.
- **Admin command gating:** Restrict `MY_NOTION_USER_ID` to the trusted team leader's Notion user ID.
