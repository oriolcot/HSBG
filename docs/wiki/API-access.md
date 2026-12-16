# Request and use HSBG API access

HSBG keeps ordinary player searches available without an account. A separate API key is intended for community projects that need a supported, server-to-server integration.

## Request access

1. Open [hsbg.win](https://hsbg.win/) and choose **API access** in the navigation, or go directly to [the request form](https://hsbg.win/#api-access).
2. Enter a project name, a contact email, and a short description of what the integration will do. The description must contain at least 10 characters. A public project URL is optional.
3. Confirm that the project will credit HSBG as its data source, then submit the form.
4. HSBG reviews requests manually. Sending the form does not issue a key. The form currently accepts up to five submissions from a single IP address per UTC day.
5. If approved, the key is sent to the email address in the request. If you do not receive a decision, check spam and make sure the contact address is correct.

## Keep the key private

Treat the API key like a password. Store it in a server-side environment variable or secret manager, and send it only from your backend. Do not put it in browser JavaScript, a mobile app, a public issue, a screenshot, or a Git repository. If it is exposed, contact HSBG and ask for the key to be revoked.

Use this header on every API request:

```text
Authorization: Bearer YOUR_HSBG_API_KEY
```

The limit is **10 requests per minute per API key**, shared across the API endpoints. Requests above the limit receive HTTP `429`; wait until the next minute before retrying. The admin usage view reports totals by integration and endpoint. Its usage table does not store search terms or client IPs; that describes the API usage table, not separate web-server or network logs.

## Endpoints

The public API base URL is `https://hsbg.win`.

| Method and path | Purpose |
| --- | --- |
| `GET /api/v1/seasons?mode=battlegrounds&region=EU` | Lists the current season and seasons available for that region and mode. |
| `POST /api/v1/search` | Searches up to 20 comma- or newline-separated public player names in a selected season. |
| `POST /api/v1/career` | Starts a single-player history search across available seasons. |
| `GET /api/v1/career/{job_id}` | Checks the status and result of a history search started with the preceding endpoint. Use the same key that started it. |

Supported modes are `battlegrounds` (Solo) and `battlegroundsduo` (Duos). Regions are `EU`, `US`, and `AP`. Search season can be `current` or a numeric season ID. Not every historical season is available; current snapshots and archived history have the coverage described on the main site.

### List seasons

```sh
curl 'https://hsbg.win/api/v1/seasons?mode=battlegrounds&region=EU' \
  -H "Authorization: Bearer ${HSBG_API_KEY}"
```

### Search player names

```sh
curl 'https://hsbg.win/api/v1/search' \
  -H "Authorization: Bearer ${HSBG_API_KEY}" \
  -H 'Content-Type: application/json' \
  --data '{"btags":"Player#1234,AnotherPlayer","mode":"battlegrounds","region":"EU","season":"current"}'
```

The response is a JSON array with one result per submitted name. Use the supplied BattleTag where available; public names without a discriminator can be shared by multiple players.

### Search season history

Start a history search:

```sh
curl 'https://hsbg.win/api/v1/career' \
  -H "Authorization: Bearer ${HSBG_API_KEY}" \
  -H 'Content-Type: application/json' \
  --data '{"btag":"Player#1234","mode":"battlegrounds","region":"EU"}'
```

The response normally has HTTP `202` and a `jobId`. Poll that job with the same key:

```sh
curl 'https://hsbg.win/api/v1/career/JOB_ID_FROM_RESPONSE' \
  -H "Authorization: Bearer ${HSBG_API_KEY}"
```

The status response includes progress and, when ready, the history result. Jobs are temporary and can expire, so save a completed result if your integration needs to retain it.

## Data and attribution

The API exposes public Battlegrounds leaderboard data and HSBG's available season archive. It does not provide private Battle.net information or guarantee complete historical coverage. Credit HSBG as the source in your integration, as agreed in the request. See the [repository](https://github.com/oriolcot/HSBG) for the project and the [site](https://hsbg.win/) for its data-coverage notes.
