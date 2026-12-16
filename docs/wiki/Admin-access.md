# HSBG private admin and API request inbox

This guide documents the deployed HSBG request inbox and private admin at `admin.hsbg.win`. Keep production configuration and the database private.

## What the feature does

- The public request form accepts a project name, contact email, optional project URL, a purpose of at least 10 characters and agreement to credit HSBG. It allows at most five requests per source IP per UTC day.
- The request inbox and actions are protected by Cloudflare Access at `admin.hsbg.win`. The application verifies the Cloudflare JWT, audience, issuer and exact owner email itself. Admin POST actions also require the exact origin and JSON content type.
- A new API access request triggers a private notification email through Resend to `HSBG_ADMIN_NOTIFICATION_EMAIL`, falling back to the Cloudflare Access owner address in `HSBG_ADMIN_EMAIL`. The request is stored before the notification is attempted, so a mail-provider outage does not lose the request or make the requester resubmit. The notification uses a stable idempotency key and omits the source IP. If email delivery fails, review the private inbox; there is no automatic email retry.
- Approval sends a one-time API key by Resend. The database keeps a hash after delivery; while delivery is pending, the raw key is encrypted and deleted from that encrypted field after Resend accepts the message. The encryption key must remain stable for pending retries.
- Decline uses a standard response, with optional custom wording. The custom-response action sends a message and leaves the request pending.
- The admin workspace at `/admin` combines a searchable request list, selected-request details and review actions, API key status, and usage totals. Requests can be archived and restored; permanent deletion is available only after archiving and is blocked while the request has an active key. Deletion removes its request, events and inactive credential metadata.
- The API-key view shows a masked prefix and state only. The full key is emailed once and cannot be retrieved from the admin panel.
- Approved keys access `GET /api/v1/seasons`, `POST /api/v1/search`, `POST /api/v1/career`, and `GET /api/v1/career/{job_id}`. Send the key in `Authorization: Bearer <key>`. Search names go in JSON request bodies, not URL query strings.
- Each key is limited to 10 requests per minute. The admin usage panel shows aggregate counts per key and endpoint for the last 30 days. The API usage table does not store BattleTags/search terms or client IPs; this statement describes that table only and does not make a claim about separate infrastructure logs. Daily aggregates are retained for up to 90 days.

The public browser search remains anonymous and keeps its existing limit. The API keys are for server-side integrations only; never embed them in browser JavaScript or a public repository.

## Required private service environment

Set these in the systemd service environment or a root-owned environment file. Do not put real values in Git, the deployment script, or the webpage.

| Variable | Meaning |
| --- | --- |
| `HSBG_ADMIN_DB_PATH` | Absolute path to the SQLite database, for example `/var/lib/hsbg-admin/requests.sqlite3`. |
| `HSBG_REQUEST_IP_PEPPER` | At least 32 random bytes as hex text, stable across restarts. |
| `HSBG_API_KEY_ENCRYPTION_KEY` | Fernet key used only for keys awaiting email delivery. Generate it with the command below. Keep it stable and private. |
| `HSBG_ACCESS_TEAM_DOMAIN` | Cloudflare Access team domain without `https://`. |
| `HSBG_ADMIN_ACCESS_AUD` | Audience tag of the protected Access application. |
| `HSBG_ADMIN_EMAIL` | Exact owner email allowed to administer the inbox; also the default notification recipient. |
| `HSBG_ADMIN_NOTIFICATION_EMAIL` | Optional private notification recipient override; defaults to `HSBG_ADMIN_EMAIL`. |
| `HSBG_ADMIN_ORIGIN` | Exact origin `https://admin.hsbg.win`. |
| `RESEND_API_KEY` | Private Resend API key authorized to send mail. |
| `HSBG_EMAIL_FROM` | Verified sender such as `api@hsbg.win`. |

Generate the two local secrets with:

```sh
openssl rand -hex 32
.venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

The API key encryption key is used to recover the same random API key if email delivery has an uncertain result. Do not rotate it while any request shows a pending decision. After delivery completes, that request's encrypted key is erased and only its SHA-256 hash and short prefix remain.

## Database and network

The service creates the database directory with owner-only permissions and attempts to restrict the database file to owner read/write. The service account must own the configured directory. Back up the database privately; it contains applicant emails, project details and messages. Archive requests to remove them from the active inbox without deleting them; permanently delete archived test requests when they should be erased.

Keep Uvicorn bound to loopback behind Nginx. Protect the complete admin hostname with the owner-only Cloudflare Access policy and enrolled authenticator MFA. Do not add broad CORS for the keyed API. The keyed API should be used by backend services, not browser code.

## File responsibilities

- `admin_api.py` implements the private inbox, request review, API keys, and per-key usage counters.
- `admin.html` provides the admin workspace structure; `assets/admin.css` styles it; `assets/admin.js` loads and updates its panels.
- `assets/access-request.js` submits the public API request form; `index.html` contains the form and its privacy/eligibility notes.
- `tests/test_admin_api.py` covers request, authentication, key and notification behavior.
- `docs/wiki/API-access.md` is the public guide applicants and API integrators should follow.

## Before production

1. Back up the existing application and confirm the backup can be read.
2. Configure the admin hostname and Access policy; verify unauthenticated requests are denied.
3. Set the environment values above without committing them.
4. Test request submission, email failure/retry, approval, key authentication, rate limiting, usage display and revocation with a test inbox and a test API key.
5. Confirm requester emails, message bodies, API keys and BattleTags do not appear in routine application or reverse-proxy logs.
6. Check Resend's delivery status after a test. A successful API response confirms Resend accepted the email request; it does not guarantee the recipient's mail provider placed it in the inbox.
