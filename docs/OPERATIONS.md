# Operations Runbook

Runtime gotchas, deployment workflows, and known-working patterns for the Lawn Command Center. This is the first place to check when something isn't behaving as expected.

---

## Environment changes and service reloads

A plain `docker restart` does **not** pick up changes to `.env`. Docker injects environment variables at container creation time, so the container must be recreated to see new values.

Use the helper script instead:

```sh
# Recreate api only (most common — after RACHIO_API_KEY, DATABASE_URL changes, etc.)
./ops/reload-env.sh

# Recreate all services (api, web, db)
./ops/reload-env.sh all

# Recreate specific services
./ops/reload-env.sh api web
```

This wraps `docker compose up --force-recreate` for the named services without rebuilding images.

---

## Dev mode vs. production mode

The production `docker-compose.yml` sets `NODE_ENV: production` for the `web` service. `docker-compose.dev.yml` **must** override this with `NODE_ENV: development` — without it, the Next.js dev server gets a conflicting environment and the CSS/PostCSS pipeline breaks (all routes return 500).

To start the dev stack:

```sh
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d api web
```

To run production (no overlay):

```sh
docker compose -f docker-compose.yml up -d --build api web
```

`postcss.config.js` uses CommonJS `module.exports` — do not convert it to ESM `export default`. The Next.js build resolves this file before the ESM loader is set up.

---

## Frontend component conventions (@base-ui/react)

This project uses `@base-ui/react` (shadcn style: `base-nova`). **It is not Radix UI.** The APIs differ in one critical way: base-ui uses a `render` prop instead of `asChild`.

```tsx
// ❌ Wrong — Radix pattern, does not work with base-ui
<DropdownMenuTrigger asChild><Button>Open</Button></DropdownMenuTrigger>

// ✅ Correct — base-ui render prop pattern
<DropdownMenuTrigger render={<Button />}>Open</DropdownMenuTrigger>
```

The `Button` component in `web/src/components/ui/button.tsx` intercepts the `asChild` prop and converts it to `render` for backward compatibility with any code that passes `asChild`. When `Button` renders a non-`<button>` element (e.g., a Next.js `Link`), pass `nativeButton={false}` to suppress the a11y warning:

```tsx
<Button asChild nativeButton={false}><Link href="/foo">Go</Link></Button>
```

base-ui `Select` does not support `defaultValue`. It must be used in controlled mode:

```tsx
// ❌ Wrong
<Select defaultValue={field.value} ... />

// ✅ Correct
<Select value={field.value} onValueChange={field.onChange} ... />
```

---

## Adding shadcn components

Because `node_modules` are not bind-mounted in production (and the base-nova style requires the component be generated inside the container against the correct package versions), new shadcn components must be installed via the container, then copied back to the host.

```sh
# 1. Install inside the running dev container
docker exec -it lawn-web sh -c "npx shadcn@latest add <component-name> --overwrite --yes"

# 2. Copy back to host (use docker cp — never a shell redirect)
docker cp lawn-web:/app/src/components/ui/<name>.tsx \
  /opt/apps/lawn/web/src/components/ui/<name>.tsx
```

**Never use a shell redirect (`cat > file`) to copy back from the container.** The redirect opens and truncates the file before the command runs, resulting in an empty file. Use `docker cp` exclusively.

---

## API client — 204 No Content responses

All DELETE endpoints return HTTP 204 with no response body. The `apiRequest` wrapper in `web/src/lib/api.ts` handles this by skipping JSON parsing when the status is 204:

```ts
if (response.status === 204) return undefined as TResponse;
```

Without this guard, `response.json()` throws "Unexpected end of JSON input". If you add new endpoints that return 204, this is already handled — no change needed. If you change a DELETE to return 200 with a body, update the callers to pass the correct response type.

---

## Scheduled jobs and admin endpoints

The API runs an in-process APScheduler (`main.py` lifespan):

- **Weather refresh** — every 6h. Fetches Open-Meteo, upserts observations,
  forecast, and `weather_daily` (recent 7-day tail).
- **Rachio poll** — hourly (only if `RACHIO_API_KEY` is set). Captures irrigation
  runs and schedule skips, idempotent by `rachio_event_id`. **This is the primary
  irrigation source** — webhooks are deferred (they need a public endpoint; see
  the completion report).
- **Reminder check** — daily 08:00 Central. First runs the reminder *rules*
  (`services/reminder_rules`), then notifies via ntfy about anything due. An open
  reminder re-notifies every day until it is completed.
- **Assistant briefing** — daily at `briefing_hour_local` (default 06:00 Central).
  Generates the irrigation-first briefing, pushes it to the briefings ntfy topic, and
  persists it as a `kind='briefing'` conversation. Frequency is checked on every run
  (see the AI assistant section); the hour is read at startup, so changing it needs an
  api restart.

Job bodies live in `services/scheduler_jobs.py`; `main.py`'s lifespan only registers them.

Manual triggers (all `POST`, no body):

| Endpoint | Does |
|---|---|
| `/api/v1/admin/refresh-weather` | Run the weather refresh now |
| `/api/v1/admin/poll-rachio?lookback_hours=N` | Poll Rachio now (default 168h) |
| `/api/v1/admin/evaluate-reminders` | Run the reminder rules now |
| `/api/v1/admin/run-briefing` | Fire the assistant briefing now (bypasses frequency; real API call + push) |

**Mowing season** (app_setting rows; defaults apply when the row is absent):

| Key | Default | Meaning |
|---|---|---|
| `mow_season_start_month_day` | `03-15` | First day the mow-overdue reminder may fire. |
| `mow_season_end_month_day` | `11-30` | Last day it may fire. |

The mow-overdue rule needs both the season window and a soil reading above 50°F. The
window exists because the soil reading is the *surface* (0 cm) value, which swings 30°F
within a day — on its own it let a mild December morning raise a reminder that then
notified daily. Outside the window the rule creates nothing and **completes any
mow-overdue reminder still open**, so a late-season one stops on its own. Both are read
on every run — no restart. A malformed value is ignored (logged) in favor of the default.
To change one:

```sh
docker exec lawn-db psql -U lawn -d lawn -c \
  "INSERT INTO app_setting (key, value, description) VALUES ('mow_season_end_month_day', '\"12-15\"'::jsonb, 'Last day the mow-overdue reminder may fire (MM-DD)')
   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
```

**GDD backfill** (one-time, from a Python shell in the `lawn-api` container):

```python
from lawn_api.db import AsyncSessionLocal
from lawn_api.services.weather import backfill_weather_daily
async with AsyncSessionLocal() as db:
    await backfill_weather_daily(db, "2026-03-15", "2026-07-21")  # green-up → today
```

This pulls daily highs/lows from Open-Meteo's **archive API** (a different host
than the forecast endpoint) to give GDD a full season of history. Idempotent.

## AI assistant (Phase 3)

Configuration (all via `.env`; recreate the api container with `./ops/reload-env.sh` after
changing any of them):

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | *(empty)* | Required for the assistant. Empty = assistant disabled; surfaces report "assistant not configured". |
| `LLM_MODEL` | `claude-sonnet-5` | Model ID sent to the API. Verify the current model string before changing. |
| `LLM_MAX_TOKENS` | `8192` | Response cap per call. Adaptive thinking draws from this budget too — set it well above the visible answer length. |

**Cost monitoring**: every call logs one line — `LLM call: model=… input=… output=…
cache_read=… cache_write=…` — from `integrations/llm.py`, and every bundle build logs its
size. Check spend drivers with:

```sh
docker logs lawn-api 2>&1 | grep "LLM call"
```

Expected scale: the full context bundle is ~12–15k input tokens per call; a daily briefing
plus a handful of chats lands in single-digit dollars per month. Materially more than that
warrants a look at the logs.

**End-to-end smoke test** (makes one real, billable API call):

```sh
docker compose exec api python -m lawn_api.scripts.assistant_smoke \
  "When did I last apply nitrogen, and how much can I still apply this month?"
```

The system prompt is a versioned file: `api/src/lawn_api/prompts/assistant_system.md`. It is
deliberately generic — the lawn's specifics (grass type, location, area) come from the
context bundle, so prompt edits are about *behavior*, not data. The briefing's instructions
are `prompts/briefing_prompt.md`.

**Briefing settings** (app_setting rows; defaults apply when the row is absent):

| Key | Default | Meaning |
|---|---|---|
| `briefing_frequency` | `daily` | `daily` \| `weekly` (Mondays) \| `off`. Read on every run — no restart. |
| `briefing_hour_local` | `6` | Central hour the job fires. Read at startup — restart api to apply. |

To change one (example — downgrade to weekly):

```sh
docker exec lawn-db psql -U lawn -d lawn -c \
  "INSERT INTO app_setting (key, value, description) VALUES ('briefing_frequency', '\"weekly\"'::jsonb, 'Assistant briefing cadence: daily | weekly | off')
   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
```

Briefings push to their **own ntfy topic** (`NTFY_BRIEFINGS_TOPIC`, default `lawn-briefings`)
so they can be muted on-device independently of reminder alerts — subscribe to the topic in
the ntfy app to receive them. Each briefing is also saved as a `briefing` conversation in the
Assistant page, where it can be continued as a normal chat.

**A failed briefing is audible**: model-call failures (typically exhausted API credits) push
"Lawn briefing failed" to the *alerts* topic with the reason; unexpected crashes push "Lawn
briefing crashed". If you get one, top up credits at console.anthropic.com and retry with
`POST /api/v1/admin/run-briefing`. Credits are prepaid with **no auto-reload by design** — the
balance is the spending cap.

## CSV export

`GET /api/v1/export/{treatments,cultural-practices,irrigation-events,products,soil-tests,weather-daily}.csv`.
Flat, one row per line item, with derived fields (amount used, nitrogen, effective
rate, applications remaining). The web app proxies these through
`/api/export/{entity}` (a Next route handler) because the API base is
container-internal and unreachable from the browser. Download links are on the
Settings page.

## Database backups

Nightly backup via cron:

- Script: `ops/backup-db.sh` — dumps the live `lawn` database with `pg_dump`, gzips, writes to `ops/private/db-backups/`.
- Cron file: `/etc/cron.d/lawn-db-backup` (installed by `ops/install-db-backup-cron.sh`). Runs at 03:30 daily. 14-day retention.
- Logs: `ops/private/db-backups/backup.log`.

To take an ad-hoc backup before any manual schema work:

```sh
./ops/backup-db.sh
```

To restore from a backup:

```sh
./ops/restore-db.sh ops/private/db-backups/<filename>.sql.gz
```

---

## Running tests

Use the test helper — do not run pytest directly on the host:

```sh
./ops/test.sh
```

This runs pytest inside the API container against a dedicated test database (`lawn_test`), then
the web component tests (vitest + testing-library) inside the web container. `./ops/test.sh api`
or `./ops/test.sh web` runs one half; extra pytest args (`-k`, `-x`, `-v`) imply an API-only run.
After any `web/package.json` change, reinstall deps first:
`docker compose -f docker-compose.yml -f docker-compose.dev.yml run --rm --no-deps web npm install`.

The test DB must be initialized first if it doesn't exist:

```sh
./ops/init-test-db.sh
```

See `README.md` for the full testing workflow including `TEST_DATABASE_URL` usage for host-side runs.

---

## Caddy reverse proxy and DNS

The app is served behind a reverse proxy at an internal hostname. **The specific hostname, DNS, and
Caddy config live in the private homelab repo, not here** — this repo is meant to be publishable, so
it doesn't name the internal domain. See `PLATFORM_DEPS.md` for the contract this app depends on.

- The reverse proxy routes the app hostname to `lawn-web:3000` over the shared `homelab` network.
- TLS is handled by the proxy (ACME).
- If you run the dev server behind that hostname, set `NEXT_ALLOWED_DEV_ORIGINS` in `.env` (see
  `.env.example`) so `next dev` accepts the cross-origin request.

To change the proxy entry or hostname, edit the homelab repo's Caddyfile and reload Caddy. Do not
modify this repo for DNS/proxy changes.
