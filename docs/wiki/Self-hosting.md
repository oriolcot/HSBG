# Host your own HSBG instance

This is generic deployment guidance. Private server addresses, credentials and production service files are intentionally not included.

## Choose the data mode

For a public community site, prefer **snapshot mode** so visitor searches do not multiply requests to Blizzard. Run `python refresh_current.py --scheduled` every five minutes in a scheduler using the project's working directory and virtual environment. Each invocation chooses one UTC time slot; the six boards repeat every 30 minutes. Failed or overlapping captures keep the preceding successful data.

For a personal instance, **live mode** is optional. It requires outbound HTTPS and DNS from the API process. A service sandbox that blocks outbound traffic must be deliberately adapted for your own deployment; changing the environment variable alone cannot override network restrictions. Keep the page and concurrency limits described in [Live mode](Live-mode.md).

## Serve the application

1. Install the repository and dependencies following [Local setup](Local-setup.md).
2. Create a dedicated unprivileged account for the web process.
3. Start `python -m uvicorn backend:app --host 127.0.0.1 --port 8000` through your process manager, with your chosen `HSBG_DATA_MODE` environment variable. Do not use `--reload` in production.
4. Place an HTTPS reverse proxy in front of it. Redirect HTTP to HTTPS and arrange certificate renewal.
5. Serve the HTML and API on the same origin. Do not expose port 8000 publicly.
6. Have the proxy overwrite `X-Real-IP` with the verified client IP. The API trusts this header for limits; never forward an untrusted client-provided value. If using a CDN, trust its client-IP header only from that CDN's published source ranges.
7. Apply request/resource limits, security headers, updates and backups appropriate to your host.

Keep code and archives read-only to the web account. A separate collector needs write permission only for `current_leaderboards/`. Protect credentials and personal files from both processes.

## Require a browser check for public searches

The public `/buscar`, `/career`, and browser career-status routes require a successful Cloudflare Turnstile check. The site stores a Secure, HttpOnly browser cookie for 48 hours; searches then use generous session and IP limits. API integrations use the separately authenticated `/api/v1/` routes and an approved API key. A direct keyless client without the browser cookie is denied. Turnstile is verified server-side; the public site key is not a secret, but the secret key must remain private.

1. In Cloudflare Turnstile, create a Managed widget for `hsbg.win` and `www.hsbg.win`. Do not enable pre-clearance.
2. Add the following two lines to the service's existing private environment file, not to Git or the web root:

   ```dotenv
   HSBG_TURNSTILE_SITE_KEY=your-public-site-key
   HSBG_TURNSTILE_SECRET_KEY=your-private-secret-key
   ```

   The production origins and private database path have safe defaults. The IP pseudonymization key is derived from the Turnstile secret, so there is no third key to generate.
3. Ensure the service has the `StateDirectory=hsbg-browser` systemd setting, which creates a private `/var/lib/hsbg-browser/` for its SQLite database. Permit outbound connections to Cloudflare's published IP ranges for the Siteverify request; keep these ranges current from [Cloudflare's official IP list](https://www.cloudflare.com/ips/). DNS resolution must also work.
4. Install the repository's Nginx security headers, including the CSP allowances for `https://challenges.cloudflare.com`, validate Nginx configuration, then reload Nginx and restart the application service.
5. Open the site in a fresh browser and make one search. Turnstile should appear only on the first search (or after 48 hours), and a successful check should allow the search. A direct request to `/buscar` without the cookie should return 403. `/api/v1/` still requires an approved API key.

For local development only, set `HSBG_BROWSER_ACCESS_MODE=local` in the local process environment. This bypass is accepted only for a direct loopback request to `localhost`/`127.0.0.1` without proxy headers; never set it on a public service. In enforced mode, missing or invalid settings fail closed with HTTP 503.

## Confirm the deployment

- `/health` returns `{"status":"ok"}`.
- `/seasons?region=EU&mode=battlegrounds` reports the intended `dataMode`.
- The homepage, logo and browser icons load over HTTPS.
- A search and a history lookup work; missing archives are understood.
- Snapshot mode needs no outbound Blizzard access from the API.
- HTTP redirects correctly and the API port is not internet-accessible.

The application loads JavaScript from `assets/app.js` and still uses inline styles. Test CSP in report-only mode before enforcing it. Restrict scripts to your own origin and the specific analytics host you use, without unsafe-inline or unsafe-eval. See [SECURITY.md](../../SECURITY.md).

## Publishing these guides to GitHub Wiki

A Wiki is a separate Git repository and is not updated by commits to the main project. Create its Home page in GitHub and paste the contents of [Home.md](Home.md). It links to the maintained guides in the main repository, so future documentation updates remain available without duplicating pages.
