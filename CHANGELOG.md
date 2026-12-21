# HSBG change notes

## API email guide link · 2026-12-21

API decision emails now include a direct link to the public integration guide so requesters can follow the setup instructions when they receive a response.

| File | What changed |
| --- | --- |
| `admin_api.py` | Added the public API guide URL to the plain-text and embedded HTML link in approval, decline and custom-response emails. |
| `tests/test_admin_api.py` | Verified that all three response email types include the guide URL in plain text and a working HTML hyperlink. |
| `CHANGELOG.md` | Recorded the exact API email and test updates in this entry. |

## API access and administration · 2026-12-16

This release adds reviewed API access requests, authenticated integration endpoints, the private admin workspace, and their operating instructions. The table describes the purpose of each changed file in this release.

| File | What changed |
| --- | --- |
| `backend.py` | Added Bearer-key API routes for season lists, player search and season history; associated history jobs with their requesting key. |
| `admin_api.py` | Added API request intake and per-IP daily request limit, private admin authentication, review actions, emailed keys, key revocation, per-key rate limiting and aggregate usage. |
| `requirements.txt` | Added the JWT/cryptography package used to verify Cloudflare Access tokens. |
| `tests/test_admin_api.py` | Added checks for request validation, daily limits, private notifications, admin authentication, key delivery/revocation and usage. |
| `tests/test_security.py` | Updated route checks to cover the mounted admin API router and confirm interactive API documentation stays disabled. |
| `index.html` | Added public navigation and the API request form with its required fields and eligibility notice. |
| `assets/app.css` | Added responsive styling for the public API request form. |
| `assets/access-request.js` | Added form submission, validation feedback and clear success, limit and temporary-error messages. |
| `admin.html` | Added the private admin workspace structure for request review, issued keys and API activity. |
| `assets/admin.css` | Added responsive layout and visual styles for the admin workspace. |
| `assets/admin.js` | Added request search/review, archive/restore/delete actions, API key revocation and usage refresh. |
| `README.md` | Added the API guide link and a precise project file map. |
| `docs/wiki/API-access.md` | Added step-by-step instructions for requesting a key, keeping it private, calling each API endpoint and polling history jobs. |
| `docs/wiki/Admin-access.md` | Documented admin protections, email behavior, key lifecycle, privacy boundaries and the purpose of the related files. |
| `docs/wiki/Home.md` | Added links to the API onboarding and private admin guides. |
