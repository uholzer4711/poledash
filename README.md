# poledash

**Current version: v1.56.0** — 2026-12-07

| Version | Date | What changed |
|---|---|---|
| **v1.56.0** | 2026-12-07 | New winter mode: a topbar switch (Off/Auto/On) cuts the poll cadence to a few times a day instead of every few minutes, for a car parked unused over winter — "Auto" engages itself once the odometer hasn't moved for 3+ days (configurable), no need to remember to flip it. Charging or an unexpected move still wakes it up immediately; door/lock, GPS and low-battery alerts keep working, just checked less often |
| v1.55.3 | 2026-12-04 | Fix: bump `pypolestar` to `>=1.13` — Polestar ID switched its login page from PingFederate to Keycloak on 2026-11-27, breaking every poll for a week (`PolestarAuthException: Unable to acquire initial token`); 1.13.0 added Keycloak support (upstream `pypolestar/pypolestar#83`) and declares `backoff` correctly, so the explicit `backoff` pin from v1.55.1 is no longer needed and was removed |
| v1.55.2 | 2026-11-16 | Fix: pin `sqlmodel<0.0.45` — 0.0.45 switched datetime columns to a new `UTCDateTime` type requiring timezone-aware values by default, breaking this app's naive-UTC storage (tripbook/routes pages 500'd, dashboard SoH + C3-card lookups failed) |
| v1.55.1 | 2026-11-16 | Fix: pin `backoff` explicitly — `pypolestar` 1.12.7 imports it without declaring it (upstream `pypolestar/pypolestar#81`; fix landed on their `main` but was never released), so a fresh build crash-looped with `ModuleNotFoundError: No module named 'backoff'` |
| v1.55.0 | 2026-11-16 | New dashboard climate mini-chart: cabin vs. outside vs. target temperature, shown only while climate is actively running (new `/api/c3/climate-history` endpoint walks the current `climate_active` streak) |
| v1.54.0 | 2026-09-04 | Battery & Charging page redesigned as collapsible accordions (was one long flat scroll); new monthly charging-cost chart (paid vs. free kWh, price-level breakdown); battery life forecast moved from Dashboard to Battery & Charging; clearer +/− toggle affordance and visible inline text links |
| v1.53.2 | 2026-09-03 | Fix: `${{ }}` Jinja/JS footgun in the forecast checkpoint table broke its mobile `data-label` |
| v1.53.1 | 2026-09-03 | Fix: annual-km bug in the battery forecast + presentation cleanup |
| v1.53.0 | 2026-09-03 | Battery life forecast (0–250,000 km capacity-retention model under SoH) |
| v1.52.3 | 2026-08-31 | Fix: `unofficial-polestar-api` bumped to `0.3.1` (stale pin was silently failing `get_vehicles()` with HTTP 426) + worked around a second, server-side Polestar breaking change (broken `VehicleInformation` query) by building the C3 vehicle handle from a known VIN instead of the broken vehicle-listing call — C3 fully recovered |
| v1.52.2 | 2026-08-12 | Fix: the evening auto-lock automation could run in unattended "Autonom" mode and lock the car with the key still inside — that mode is now permanently unavailable for this rule |
| v1.52.1 | 2026-08-08 | Fix: windows/lock-after-time automations could fire while the car was actively being driven (flaky `speed` field read as "parked") — now vetoed by the same robust driving detector used for poll cadence |
| v1.52.0 | 2026-08-08 | Detect the car's own modem/SIM going offline ("no internet"), not just a degraded C3 login — the connection lost/restored alert now covers both |
| v1.51.0 | 2026-08-06 | Per-integration notification toggle (mute WhatsApp/ntfy/Telegram/email/MQTT individually); removed unused files ahead of the public release |
| v1.50.0 | 2026-08-06 | New automation: lock the car if it's still unlocked in the evening |
| v1.49.1 | 2026-08-05 | Fix: phantom charge sessions from downhill recuperation (take 2) |
| v1.49.0 | 2026-08-05 | Cabin climate temp + seat/steering heating from C3; charge-schedule-conflict hint |

Full history with details: [`CHANGELOG.md`](CHANGELOG.md).

Self-hosted dashboard for your **Polestar 2**. Polls the (unofficial)
Polestar consumer API + a separate C3 (live GPS / doors / climate) backend,
stores everything in SQLite, and serves a single-binary web app: live
telemetry, charging sessions, tripbook, cost/efficiency insights, remote
vehicle control, and a small automation engine — plus optional push
notifications, MQTT/Home Assistant, and Prometheus.

> Unofficial, not affiliated with Polestar. Built on reverse-engineered
> endpoints via [pypolestar](https://github.com/pypolestar/pypolestar) and
> [unofficial-polestar-api](https://github.com/kildahldev/unofficial-polestar-api);
> things may break when Polestar changes their backend.

## Screenshots

| Dashboard | Battery & Charging |
|---|---|
| ![Dashboard](docs/screenshots/dashboard.png) | ![Battery & Charging](docs/screenshots/history.png) |

| Insights | Tripbook |
|---|---|
| ![Insights](docs/screenshots/insights.png) | ![Tripbook](docs/screenshots/tripbook.png) |

**Automations** (Settings) — opt-in rules that act on the car for you, e.g.
lock up or close the windows if they're still open in the evening:

![Automations](docs/screenshots/automations.png)

## Quick start

```bash
git clone https://github.com/YOUR/polestar-dash.git
cd polestar-dash
cp .env.example .env
$EDITOR .env       # set POLESTAR_EMAIL + POLESTAR_PASSWORD
docker compose up -d
```

Open <http://localhost:8000> — the container binds to `127.0.0.1:8000` only;
put a reverse proxy in front to expose it (see [below](#reverse-proxy)).

Update: `git pull && docker compose up -d --build`, or run with
`--profile ops` for [Watchtower](https://containrrr.dev/watchtower/)
auto-updates.

> Passwords containing `$` must be wrapped in **single quotes** in `.env`.

**Requirements:** a Linux host with Docker + Compose (VPS, NAS, Raspberry Pi
4+), your Polestar account credentials (same as the mobile app), ~100 MB disk
+ ~10 MB/month of history. No built-in auth — see [Reverse proxy](#reverse-proxy).

## What's inside

| Page | What it does |
|---|---|
| **/** Dashboard | Live SoC, range, charging state, a **vehicle-state diagram** (doors/windows/frunk/boot/sunroof, lock, climate, cabin air, weather) with live GPS on a mini-map, a **battery-health (SoH)** estimate, and a **remote-control panel** (lock, windows, climate, pre-cleaning, flash/honk, wake) with verified command feedback |
| **/history** Battery & Charging | Collapsible sections: telemetry time-series, daily driving, SoH trend, a **battery life forecast** (0–250,000 km projection, scenarios for the current vs. mostly-fast vs. mostly-slow charging mix), a **monthly charging-cost chart** (paid vs. free kWh, price-level breakdown), a **charging control panel** (start/stop, amp limit, target SoC), and the charging-session list + curves |
| **/tripbook** | Trips detected from the odometer, monthly summaries, iCal feed, plus an importer for the official Polestar-app journey-log CSV |
| **/insights** | Answer-first cost & efficiency page — five themed sections (cost, efficiency, battery health, energy waste, environment/patterns) with plain-language auto-generated takeaways, charts as supporting evidence |
| **/routes** | Repeated routes aggregated from imported trips, most/least-efficient leaderboard |
| **/software** | Installed software version + update history (scraped + car-reported) |
| **/spritmonitor** | Export charging sessions to [Spritmonitor.de](https://www.spritmonitor.de/) |
| **/log** | Searchable activity log (polls, sessions, notifications, automations, errors) |
| **/settings** | Prices & loss factor, address/geofence labels + trip-flow map, per-alert toggles + quiet hours, **automations**, language (DE/EN), theme |
| **/lab** | Developer tab — live C3 state, raw API payload, manual control panel, field discovery |
| **/api/\*** | JSON for everything above, plus `/export.csv` and `/tripbook.ics` |
| **/metrics** | Prometheus exposition |

### Live vehicle state (C3)

The consumer API has no live GPS or door/window state. poledash adds a
second, independent poll of the **C3 (Volvo Cloud Connectivity)** backend for
that: live GPS + trail, door/window/lock state, climate, cabin PM2.5, and
on-car weather. It feeds the dashboard diagram, trip/session GPS + on-car
temperature, MQTT (incl. a Home Assistant `device_tracker`), and drives a few
alerts — rain with a window open, door/boot left open, car left unlocked,
health warnings (12V battery, fluids, tyres, lights), and a *connection
lost/restored* pair — covering both the C3 login itself degrading and the
car's own modem/SIM going offline (it keeps serving the last cached state
in that case, so the alert watches the car-reported connectivity reason,
not just missing data). Disable with `C3_ENABLED=false`.

### Remote control & automations

The C3 backend also accepts *write* commands: lock/unlock, open/close
windows, climate + pre-cleaning, flash/honk, start/stop charging (amp limit,
target SoC). Every command is **verified** — poledash re-reads the car's
state afterwards and shows ✓/✗, not just "sent".

On top sits a small **automation engine** (`/settings`): opt-in rules that
act on the car on their own —

- *rain starts while a window is open* → close them,
- *a window is still open past a chosen evening hour* → close them,
- *the car is still unlocked past a chosen evening hour* → lock it.

Each rule runs either **autonomously** (act, verify, then notify) or as a
**one-tap suggestion** (a push with a confirm link — nothing moves until you
tap it). New rules are a trigger function + a registry entry, no UI code
needed. The one-tap link needs `PUBLIC_BASE_URL` set.

### Adaptive polling

Polling **throttles when the car is at rest** — slower overnight and when
locked & parked during the day — and speeds back up instantly on
charge/drive start. It never slows while charging or driving. Tune via the
`*_IDLE_*` / `*_NIGHT_*` variables below.

## Configuration

See [`.env.example`](.env.example) for the full list. Most useful:

| Variable | Default | Notes |
|---|---|---|
| `POLESTAR_EMAIL` / `POLESTAR_PASSWORD` | — | Required |
| `POLESTAR_VINS` | *(auto-discover)* | Comma-separated |
| `POLL_INTERVAL_MIN` / `FAST_POLL_INTERVAL_MIN` | `10` / `2` | Idle / charging cadence (floors: 5 / 1) |
| `C3_ENABLED` | `true` | Poll the C3 backend (GPS, doors, climate, air, weather) |
| `C3_POLL_INTERVAL_MIN` / `C3_FAST_POLL_INTERVAL_MIN` / `C3_DRIVE_POLL_INTERVAL_MIN` | `5` / `5` / `2` | C3 cadence: idle / charging / driving |
| `ADAPTIVE_IDLE_ENABLED` | `true` | Slow polling at rest (never while charging/driving) |
| `NIGHT_HOUR_FROM` / `NIGHT_HOUR_TO` | `23` / `5` | Hard-night window (local time, wraps midnight) |
| `NIGHT_POLL_INTERVAL_MIN` / `C3_NIGHT_POLL_INTERVAL_MIN` | `30` / `30` | Main / C3 cadence during the night window |
| `IDLE_POLL_INTERVAL_MIN` / `C3_IDLE_POLL_INTERVAL_MIN` | `20` / `15` | Main / C3 cadence when locked & parked (day) |
| `WINTER_POLL_INTERVAL_MIN` / `C3_WINTER_POLL_INTERVAL_MIN` | `240` / `360` | Main / C3 cadence while winter mode is in effect — the on/off/auto switch itself lives in the topbar + `/settings`, not env |
| `WINTER_AUTO_IDLE_DAYS` | `3` | "Auto" winter mode engages once the odometer hasn't moved for this many days |
| `NOTIFY_DOOR_OPEN` / `NOTIFY_UNLOCKED` | `true` | Seed default for the door-open / unlocked alerts (each is toggled + time-windowed on `/settings`) |
| `NOTIFY_LOG_ERRORS` | `false` | Notify on ERROR/CRITICAL log lines (deduped, 1/source/hour) |
| `PUBLIC_BASE_URL` | — | External URL for automation one-tap confirm links |
| `CAR_IMAGE_URL` | — | Vehicle photo for the state diagram (or upload on `/settings`) |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_TO` | — | Email notifications |
| `NTFY_TOPIC` | — | [ntfy.sh](https://ntfy.sh) push (unguessable topic string) |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | — | Telegram push |
| `WHATSAPP_URL` / `WHATSAPP_API_KEY` / `WHATSAPP_TO` | — | WhatsApp push via the optional WAHA sidecar — `docker compose --profile whatsapp up -d`, see `docker-compose.yml` |
| `MQTT_HOST` | — | Enables MQTT + Home Assistant discovery |
| `BACKUP_KEEP_DAYS` | `14` | Daily SQLite backups |
| `LOG_PERSIST_INTERVAL_MIN` / `LOG_RETENTION_DAYS` | `2` / `90` | Activity-log flush / retention |
| `PETROL_PRICE_EUR_PER_L` / `PETROL_L_PER_100KM` / `PETROL_CO2_G_PER_KM` | `1.75` / `7.0` / `150` | Reference petrol car for the Insights cost/CO₂ comparison |
| `SOFTWARE_MANUAL_URL` | *(Polestar 2 MY2027 manual)* | Scraped 2×/day for the latest software version |

**Language:** UI + all notifications are available in **German (default)**
and **English**, toggled in the topbar (stored app-wide in the DB, no
restart needed).

<details>
<summary><strong>How the numbers are computed</strong> (energy, cost, SoH, trips…)</summary>

**Session energy & cost.** A charge session's kWh comes from integrating the
reported charging power over the session (trapezoidal `∫ charging_power_w
dt`, with a head/tail correction across poll-cadence gaps at plug-in/unplug).
That's the AC-side energy the charge-point bills, and it avoids the
integer-percent SoC rounding that made short top-ups read ~30% low. Sessions
without power samples (older *inferred* charges) fall back to `ΔSoC ×
calibrated usable capacity × loss factor` (loss factor on `/settings`,
default ×1.12). Cost = energy × the effective price (a default `ct/kWh` on
`/settings`, with per-session overrides).

**Charging locations.** Each session has a **Location** field — a dropdown of
known places (managed on `/settings` → *Charging stations*) that fills in the
saved price; GPS auto-tags a session when an imported trip's coordinates
match a place within ~500 m, but a place can also be name-only.

**Trip energy.** Trips are detected from the odometer (+ the car's own event
timestamp for accurate duration). Per-trip kWh/100km prefers **SoC drop ×
calibrated capacity** once a trip is long enough (≥10 km, ≥2% drop) for the
whole-percent SoC step to be a small fraction of the energy; shorter trips
fall back to the car's reported average consumption × distance. An imported
Polestar-app CSV supplies the exact **kWh (real)** column when available,
plus category, comments, and an odometer-gap check for untracked trips.

**Address & geofence labels.** Friendly names (`Home`, `Work`, …) for
frequent destinations, matched as case-insensitive substrings against
geocoded addresses — keep patterns specific, a pattern like `Austria` would
collapse every route into one label (`/settings` warns if a pattern matches
too broadly). For places where the geocoded street wanders, a **geofence
label** (centre point + radius) is more robust.

**Battery health (SoH).** Neither the consumer API nor C3 exposes a SoH
value, so poledash estimates it TeslaMate-style: each charge implies a usable
pack capacity (`energy_kwh ÷ ΔSoC`), each driven month the same from
consumption; the median of recent samples is shown against the nominal 78 kWh
pack, capped at 100%. It's an estimate — AC losses bias it high, so a healthy
pack reads ~100% until real degradation shows.

**Battery life forecast.** An illustrative 0–250,000 km capacity-retention
model, not a spec: an early formation-loss term (~2.5% by 30,000 km, same for
every scenario) plus a linear per-km term whose annual rate is interpolated
between published fleet-degradation figures for AC-only (~1.3%/year) and
heavy DC fast-charging (~2.8%/year), scaled by *this car's own* measured
DC-fast-charge energy share (sessions with a peak power above the Polestar
2's 11 kW AC onboard-charger ceiling) and its own driven
km/year (from the continuously-polled odometer, extrapolated from its actual
covered span — not journey imports, which are a curated subset and would
understate mileage whenever they don't cover a full year). Shown alongside
"heavy fast" (85% DC) and "heavy slow" (5% DC) comparison curves and
Polestar's warranty floor (70% SoH within 8 years / 160,000 km) as a
reference line.

</details>

## Reverse proxy

The app has **no built-in auth** — put a reverse proxy in front if exposing
it beyond `localhost`:

```caddyfile
poledash.example.com {
    basic_auth {
        admin $2a$14$...    # caddy hash-password
    }
    reverse_proxy 127.0.0.1:8000
}
```

Reference: [`deploy/Caddyfile`](deploy/Caddyfile).

## Rate limits

Polestar publishes no documented rate limit. The official Home Assistant
integration polls every 60 s with no widespread issues; poledash's defaults
(2 min charging / 10 min idle) are conservative. HTTP 429 in `/errors`? Stop
the container for an hour and restart with longer intervals.

## How it works

`pypolestar` does OAuth/PKCE login, discovers your VINs, and queries
Polestar's GraphQL/gRPC endpoints. Each poll writes one typed row
(`VehicleSnapshot`) and one full JSON dump (`RawSnapshot`) to SQLite; a
separate, staggered C3 poll adds `C3Snapshot` / `RawC3Snapshot`. Everything
else — dashboard, MQTT, Prometheus, notifications, sessions, tripbook,
insights — reads from there. APScheduler jobs handle adaptive polling, daily
backup + retention, the software-update scrape, log flushing, and the daily
SoH snapshot.

## Acknowledgements

[pypolestar](https://github.com/pypolestar/pypolestar) (MIT),
[unofficial-polestar-api](https://github.com/kildahldev/unofficial-polestar-api),
ntfy.sh, APScheduler, FastAPI, Chart.js, htmx, Leaflet.

## Licence

MIT — see [`LICENSE`](LICENSE).
