# Team-Endurance

A private training dashboard and data-grounded coach on Intervals.icu.

**App:** https://team-endurance.boxd.sh · **MCP:** https://team-endurance.boxd.sh/mcp

## Architecture

- `web/`: Next.js/React dashboard; overview, calendar, insights, coaching chat.
- `backend/`: FastAPI, PostgreSQL cache, Intervals client, shared coaching tools and authenticated MCP.
- `worker/`: Cloudflare cron scheduler. Amsterdam-local morning/evening slots, 20-minute activity polling, retry state in KV. Its only HTTP route is `/health`.
- `ops/`: durable VM scheduler fallback when Cloudflare is unavailable.
- `deploy/`: systemd units, private-loopback PostgreSQL bootstrap, nginx and live smoke tests.

Intervals remains the source of truth for Garmin/imported activities and planned workouts. The cache backfills twelve months; planned-workout writes go upstream and refresh the cache. App-recorded sessions and WHOOP workouts live in separate tables, alongside that cache. No demo workouts or fabricated missing measurements.

## Access and secrets

The dashboard uses a private password/session login. The generated password is `APP_PASSWORD` in the local ignored `.env`; the deployed environment is root-owned `/opt/team-endurance/.env` with mode 600 and loaded by systemd. Never put secrets in browser environment variables.

Each user has an account (email and password, hashed with Argon2id) and a session. On the first start with no users the API creates an admin from `ADMIN_EMAIL` and `APP_PASSWORD`, so set `ADMIN_EMAIL` in the environment and restart: the old password then logs in with that email. Without `ADMIN_EMAIL` the API logs one warning and nobody can log in. Set `SIGNUP_INVITE_CODE` to let people create their own account at `/signup` (email, a password of at least 12 characters, and the code); leave it empty to keep sign-up closed. Every signed-in user still sees the same data for now.

**Scheduled reports:** morning (08:30), evening (21:00) and post-workout reviews are generated on the VM/Worker schedule and stored read-only. Read them in the **Reports** view on the Coach page (`/coach?chat=reports`); the scheduled channel never accepts posts, so it has no composer.

The coach sees the last week in detail plus four weekly totals on every message, and can retrieve the whole twelve-month cache on request through weekly or monthly summaries and detailed range tools. MCP uses `Authorization: Bearer <MCP_AUTH_TOKEN>` from `.env`, Streamable HTTP at `/mcp`. Use a client supporting custom bearer headers (e.g. Claude Code). Browser sessions cannot authenticate MCP. The same tool layer supports calendar, activity, fitness, wellness, curves, workout planning/moves/updates, zone settings and separately confirmed deletion. Workout writes go straight to Intervals; every write is recorded in `write_audit`, and deletions still require a separate confirmation in the web app.

Coaching uses the server's **OpenRouter API key** and `OPENROUTER_MODEL`. The live VM had already switched providers before the workout release; that behavior is preserved in this checkout. Only the application's validated training tools are exposed, with bounded tool rounds, read-only scheduled coaching, and idempotent writes. Provider credentials never reach the browser.

If coaching fails, the chat reports a safe provider-specific error for missing/rejected credentials, exhausted credits, rate limits, model errors, or timeouts. Update `OPENROUTER_API_KEY` or `OPENROUTER_MODEL` in the private server environment as appropriate and restart `team-endurance-api`. Scheduled work stays queued on failures. The older Claude CLI login script is historical and is not used by the current provider.

The VM's bot protection must be **off** for authenticated API/MCP/Worker traffic. App authentication stays on. Postgres, Next.js and FastAPI listen on loopback; nginx is the public entry point.

## Important live-data limitations

The connected athlete's 50 historical activities currently return Intervals' restriction: `STRAVA activities are not available via the API`. Planned events, wellness/fitness history and the aggregate running pace curve are accessible. Individual activity details, interval comparisons, per-sport loads and zones cannot be manufactured from restricted records. Connect Garmin directly to Intervals or upload original activity files there to make future detailed data available. The app does not bypass Strava's restriction.

Cloudflare's CLI currently reports **not authenticated**. Consequently the Worker is implemented/tested but **not deployed**; VM scheduling is the operational fallback. The VM must remain awake in this mode. Cloudflare Access is not provisioned; the dashboard's own authenticated session is the active protection.

## Cloudflare cutover

1. Authenticate the account: `cd worker && npx wrangler login`.
2. From the project root run `python3 deploy/publish-worker.py`. It creates/reuses KV and uploads only required Worker secrets via stdin, not command-line arguments.
3. Verify the returned Worker URL's `/health`; run `npm test` in `worker/`.
4. Verify an authenticated Worker-to-box job. The backend's persistent job keys deduplicate overlap across the fallback and Worker.
5. Disable the fallback service. Then configure `boxd machine config set team-endurance auto-suspend.timeout 300`. Keep auto-hibernate off until cold-start behavior is verified. Incoming HTTP wake-up has been verified with boxd bot protection disabled.

Never enable sleep while relying on in-VM cron scheduling: sleeping clocks cannot execute scheduled jobs.

## Development and verification

Python 3.12+, Node 24+, PostgreSQL 17. Copy `backend/.env.example` as a reference, but keep real configuration in the ignored root `.env`.

```sh
cd backend
uv venv .venv
uv pip install --python .venv/bin/python --only-binary :all: -r requirements.txt
cd ../web && npm ci --ignore-scripts
cd ../worker && npm ci --ignore-scripts
cd ..
# Backend integration tests require a disposable Postgres connection with schema creation rights:
# export TEST_DATABASE_URL=postgresql://localhost:65431/postgres
make test
make build-web
python3 deploy/smoke.py            # live read-only auth/data/MCP checks
python3 deploy/smoke.py --chat     # additionally exercise one OAuth coaching reply
```

See `backend/IMPLEMENTATION.md`, `web/IMPLEMENTATION.md` and `ops/README.md` for component-specific details and tests. Automated tests use synthetic fixtures, not committed personal health data. Live smoke tests print statuses/counts, never passwords or workout payloads. No destructive real workout mutation is used in verification.

## Operations

```sh
boxd machine exec team-endurance -- 'systemctl is-active team-endurance-api team-endurance-web nginx'
boxd machine exec team-endurance -- 'sudo tail -60 /opt/team-endurance/state/api.log'
# Update the existing VM without copying secrets or OAuth credentials:
bash deploy/update.sh
```

`deploy/bootstrap.py` creates a named Docker volume and loopback-only Postgres container. Environment files are locked to root after bootstrap; run subsequent bootstrap invocations with `sudo`. Intervals tables are a replaceable cache. App-recorded sessions, WHOOP connection credentials and retained WHOOP history are private application data: back up PostgreSQL before replacing or resetting it. OAuth state, pending confirmations and message/job history are private state and should not be committed.

Service logs are private under `/opt/team-endurance/state/` and rotate after seven daily archives. Journald was unavailable on this VM, so systemd writes to those files directly.

Verification: **58 backend tests, 33 relay tests, 10 Worker tests, 18 frontend unit tests, 25 core Chrome browser tests, 5 WebKit login regression tests**. Production build and live API/MCP smoke checks passed. Real-browser checks found no accessibility violations on all four surfaces and no page overflow at 320/768/1440px. Screenshots contain private data and remain ignored in `artifacts/`. See `VERIFICATION.md` for live status and remaining external setup.

The git history contains incremental local checkpoints. No remote repository was configured or created.

## WHOOP

The in-app Workouts tab (stretch and meditation timers, manual session logging) was removed. Previously saved app sessions remain in the calendar and overview and can still be removed from their activity dialog.

### WHOOP through Intervals.icu

No new developer app is needed for WHOOP wellness data. Connect WHOOP in [Intervals.icu settings](https://intervals.icu/settings) and choose the metrics you want synced. Team-Endurance already reads Intervals’ wellness endpoint, including sleep duration, HRV, resting heart rate and WHOOP’s recovery score (Intervals stores it as `readiness`). The selected source is managed in Intervals; this app does not independently choose between Garmin and WHOOP wellness values, with one exception: a watch may write its own resting heart rate on days WHOOP has nothing, so the recovery views show resting HR only on days that also have a WHOOP HRV reading.

The native WHOOP integration does **not currently import workout activities**, according to the [Intervals.icu maintainer’s explanation](https://forum.intervals.icu/t/no-whoop-activities/115164). Its [integration announcement](https://forum.intervals.icu/t/whoop-integration-added/69075) describes the supported wellness metrics. This distinction was checked on 8 October 2026. Any accessible activity that does reach Intervals is already included by our existing activity sync; there is no Garmin-only filter.

For workouts absent from Intervals, enable the optional direct WHOOP workout importer below. The direct importer does not request or replace WHOOP wellness data.

### Optional direct WHOOP workout import

1. Create a personal application in the [WHOOP developer dashboard](https://developer-dashboard.whoop.com/). Register the exact redirect URL **`https://team-endurance.boxd.sh/settings`** (or your configured `APP_ORIGIN` plus `/settings`).
2. Add `WHOOP_CLIENT_ID` and `WHOOP_CLIENT_SECRET` to the private server environment, then restart the API. Keep the secret out of browser variables, chat and git.
3. Open **Settings → Connections → Connect WHOOP** and authorize your own account in the browser. The integration requests only `read:workout` and `offline`, following [WHOOP OAuth documentation](https://developer.whoop.com/docs/developing/oauth/).
4. After sign-in, the first sync imports the last 90 days using the [official v2 workout API](https://developer.whoop.com/api/). Background jobs check every 20 minutes while the service is running. **Sync workouts** refreshes immediately. Connection errors remain visible and can be retried or reconnected.

WHOOP authorization state is single-use, expires after ten minutes and is tied to the signed-in browser session. Tokens stay in private PostgreSQL storage; refreshes are serialized to avoid rotating-token races. Disconnect revokes access and stops imports, retaining previously imported history. Reconnecting replaces the WHOOP import set so different accounts cannot be mixed.

Matching Intervals or manually recorded sessions take priority over WHOOP. A match requires compatible sports, start times within ten minutes, and at least 80% overlap of the longer duration. Matching is recalculated when reading data, so a later Garmin upload also removes double counting. WHOOP records remain available in **Recent WHOOP imports**, including the matching status. Missing timestamps/durations cannot be matched reliably and remain included. WHOOP strain is shown separately and is never converted to Intervals training load; WHOOP duration is elapsed time, not claimed moving time. Failed or incomplete imports leave the previous cache untouched.

Migration `006_workouts.sql` runs automatically on API startup. The workout beta was deployed on 9 October 2026 with live authentication, timer, recovery, and accessibility checks. The optional direct WHOOP importer still needs developer credentials and a real consent/import check; existing WHOOP routing was not changed.
