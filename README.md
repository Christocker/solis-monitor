# solis-monitor

Alternative monitoring software for the **Solis S6-EH1P6K-L-PLUS** hybrid
inverter, accessed via the **Solis S2-WL-ST** data logger over Modbus TCP.

## Communication Path

```
PC → 192.168.1.45:502 → S2-WL-ST → RS485 → S6-EH1P6K-L-PLUS
```

> The S2-WL-ST gets its address over DHCP and can change (it moved from
> `.46` to `.45` on 2026-09-16). Override without editing code by setting
> `SOLIS_HOST` / `SOLIS_PORT` in the environment, e.g. in the systemd unit
> or a shell: `SOLIS_HOST=192.168.1.x python run_server.py`.
>
> **Self-healing:** if the configured host stops answering for
> `SOLIS_DISCOVERY_AFTER` seconds (default 30), the poller scans the
> `/24` subnet for a Modbus device answering the PV1-voltage register and
> adopts the first one it finds. Disable with `SOLIS_DISCOVERY=0`; adjust
> the interval with `SOLIS_DISCOVERY_INTERVAL` (default 300 s). A DHCP
> reservation is still the most reliable fix.

## Running on boot

The app runs as a **systemd user service** (`solis-monitor.service`, created
outside the repo) with `Restart=always`, `StartLimitIntervalSec=0`, and
linger enabled, so it starts automatically at boot (no login required) and
is restarted forever if it crashes or the network is not ready yet. The
poller and cloud sync retry on their own, so a reboot recovers without
manual intervention.

## Two Applications

### 1. Diagnostic tool (Phase 1, CLI)

```
python solis_diagnostic.py
```
or double-click `run_solis.bat`.

Reads verified registers and prints them to the console. Read-only.

### 2. Web Dashboard (Phase 2A, GUI)

```
python run_dashboard.py
```
or double-click `run_dashboard.bat`, then open **http://127.0.0.1:8080**

### 3. Server mode (dedicated server laptop)

```
python run_server.py
```
or double-click `run_server.bat`. This binds to **0.0.0.0** so any
device on the LAN can open the dashboard at
**http://<server-laptop-IP>:8080**.

> Windows Firewall may block port 8080 — add an inbound rule for
> TCP 8080 if other devices cannot connect.

## Laptop only (no cloud)

Set `CLOUD_SYNC=0` in `.env` and restart the service. The dashboard, the full
history (`solis_history.db`), alerts and the grid switch all run on the laptop.
Nothing is sent to or read from Supabase (the optional Ask page uses its own services), and the hosted site stops updating.
Remove the line to turn the cloud copy back on; readings taken in between stay
on the laptop only.

## Cloud / Vercel Deployment

The website can be hosted online on **Vercel** and accessed from
anywhere. Live data flows through a **Supabase** cloud database:

```
Inverter → S2-WL-ST → [laptop: cloud_sync.py] → Supabase → Vercel website
```

### 4. Cloud sync (runs on the always-on laptop)

```
python cloud_sync.py
```
or double-click `run_cloud_sync.bat`.

This reads the inverter and uploads a row to Supabase every 10 seconds.

### 5. Hosted website (Vercel)

The static site in `web/` reads from Supabase directly (browser-side,
using the public anon key). No server needed on Vercel.

---

### Setup steps

**A. Create a Supabase project** (free at supabase.com)
1. Create a project, note the project URL and the `anon` public key
   (Project Settings > API).
2. Open the SQL Editor and run the contents of `supabase/schema.sql`.
   This creates the `readings` + `system_info` tables with row-level
   security. Nothing is public: the site can read only after you run
   `supabase/auth_lockdown.sql` (see "Private hosted site" below).

**B. On the laptop** (the one reading the inverter)
1. `pip install -r requirements.txt`
2. Copy `.env.example` to `.env` and fill in:
   - `SUPABASE_URL` = your project URL
   - `SUPABASE_SERVICE_KEY` = the **service_role** key (server-side
     only — never put this in the website)
3. Run `python cloud_sync.py` (or `run_cloud_sync.bat`).
   You should see a new line every 10 seconds.

**C. Deploy the website to Vercel**
1. Push the repo to GitHub (or use `vercel` CLI).
2. Import the repo at vercel.com, set the **Root Directory** to `web`.
3. Framework Preset: **Other** (static). Vercel serves `web/` as-is.
4. Deploy. The site reads from Supabase using the values in
   `web/config.js`, so edit `SUPABASE_URL` and `SUPABASE_ANON_KEY`
   there before deploying (anon key is safe to expose — on its own it
   has no access to any data).

---

> **Security note:** the `service_role` key lives only in the
> laptop's `.env` (gitignored). The website uses only the `anon`
> key, which is public but has **no data access**: RLS requires a
> signed-in member of `public.app_users`. See "Private hosted site" below.

Pages:
- **Dashboard** — live cards (Solar, Battery, Grid, Load), energy-flow
  visualization, and **Energy Statistics**: **today's** and **lifetime**
  Solar / Consumption / Battery charged / Battery discharged (kWh),
  integrated from the recorded readings (never fabricated), plus an
  estimated **CO₂ avoided** (`CO2_KG_PER_KWH`, default 0.7 kg/kWh, shown with
  a tree-year equivalent). **Grid power is derived** from the power balance
  (load − pv − battery) while connected — + import / − export, labelled
  "estimated" (no grid meter exists); Grid Import/Export kWh integrate from it.
  Live values carry an **"Updated Xs ago"** indicator; the whole UI has a
  **light/dark theme** toggle.
  The Battery card also shows a **runtime estimate** ("time left at N W"),
  mirrored on the **Battery node of the Energy Flow diagram** where it is
  computed automatically from the **current load** (the diagram ignores the
  card's what-if value). Edit the wattage on the card to see how long the pack
  lasts at other consumption levels. It
  needs the pack capacity, which the laptop **auto-detects** from the recorded
  history (energy moved vs SOC change; override with `BATTERY_CAPACITY_KWH`).
  Runtime is counted down to a `BATTERY_RESERVE_SOC` (default 10 %) reserve and
  divided by `INVERTER_EFFICIENCY` (0.93) to turn an AC load into battery draw.
  The hosted site uses `BATTERY_CAPACITY_KWH` from `web/config.js` (or
  `system_info.battery_capacity_kwh` once the SQL is applied).
- **History** — one large chart that works like a trading chart: **drag** to
  move through time, **scroll** (or pinch) to zoom at the cursor, drag the time
  or value scale to stretch it, double-click to reset. Hover, or hold a finger,
  to read values. Tabs switch between power, energy, battery level, panels,
  battery, grid and loads; in **Energy**, clicking a bar opens that day or
  month. Click the date to pick one. Totals sit below the chart; averages,
  **CSV export** and a link to the view are under "All measurements". Keys:
  arrows to move, `+` / `-` to zoom, `Esc` to reset.
- **Shared design** — `css/style.css`, `css/history.css`, `js/ui.js`,
  `js/live.js` and `js/history.js` are identical in `web/` and
  `dashboard_app/static/`; `tests/test_site.py` fails if they drift. When you
  change a file in `web/`, raise the version in `web/sw.js` and in every `?v=`,
  because browsers keep versioned files.
- **System** — system info, connection settings, register diagnostics table

## Data Logger (SQLite)

While the dashboard is running, a background thread records every poll
(one row per inverter reading, about every 4 seconds) to **`solis_history.db`** (SQLite, no extra
dependencies, built into Python). This gives you a usable historical
record starting immediately, without waiting for the full Phase 4
database work.

The database has a single `readings` table with columns:

`ts_unix, ts_iso, pv1_voltage, pv1_current, pv2_voltage, pv2_current,
pv_power, grid_voltage, grid_frequency, battery_voltage, battery_current,
battery_power, battery_soc, battery_soh, house_load, backup_load`

Rows with unavailable values store `NULL` (never fabricated).

The API exposes recorded data at `GET /api/history?limit=200` (returns
the most recent rows, newest first) and downsampled history at
`GET /api/history/buckets?buckets=480&start=&end=` (one aggregated row per
time bucket; omitting start/end covers everything from the first record).

To view the data directly (e.g. from a terminal):

```
python -c "import sqlite3; c=sqlite3.connect('solis_history.db'); print(c.execute('SELECT ts_iso,pv_power,battery_soc,grid_voltage,house_load,backup_load FROM readings ORDER BY id DESC LIMIT 10').fetchall())"
```

## Full history (cloud)

The cloud `readings` table holds one raw row per ~10 s (about **260k
rows/month**; older data has one per ~2 s). Because the Supabase REST API returns at most **1000
rows per request**, the History page cannot page through a whole month of
raw rows. Instead, the website fetches large ranges through a Postgres
function, `public.history_buckets(...)`, which aggregates the raw rows into
a fixed number of time buckets in a single request.

This function is part of `supabase/schema.sql`. If the History page shows
**"Full history needs supabase/schema.sql (history_buckets)"**, run that
file once in the Supabase SQL Editor (it is idempotent and safe to re-run).

### Fast history (recommended)

Aggregating raw rows is slow: a month is ~1.3M rows, so a wide History window
used to need dozens of sequential chunked requests (tens of seconds). Run
`supabase/rollup.sql` once in the SQL Editor to add a per-minute rollup table
(`readings_1m`) plus `history_buckets_fast()`. It backfills the existing
archive, a trigger keeps the rollup current on every new reading, and the
website automatically uses it when present:

* one request for the whole window instead of ~1 call per day,
* a month-range chart in a few hundred milliseconds,
* narrow windows (buckets under 15 minutes) still read raw rows for exactness,
* if the file has not been run, the site keeps using `history_buckets`
  exactly as before.

The local Flask dashboard has the same rollup built in (`readings_1m` inside
`solis_history.db`), maintained by the logger and backfilled at startup, so
wide local History windows are equally fast.

### Staying inside the Supabase Free plan

The Free plan includes 500 MB of database and 1 GB of logs. Every stored
reading uses the first and every API request uses the second, so:

* the laptop uploads every 10 s (`CLOUD_SYNC_INTERVAL` in `.env`; keep it at
  20 or less, because the site calls data older than 45 s offline). It still
  records every inverter reading (about every 4 s) locally;
* the relay queue is polled every 5 s and rule settings every 10 s;
* an open website tab refreshes every 10 s, or every 60 s in the background;
* `supabase/retention.sql` keeps 14 days of raw readings in the cloud and
  deletes older ones daily. The per-minute history (`readings_1m`) is kept for
  all dates, so long-range charts still work; old windows just have one point
  per minute.

`retention.sql` **permanently deletes** the older raw rows from Supabase. Run
it only after deploying the current `web/` and running the current
`supabase/rollup.sql`. The laptop always keeps the complete raw history in
`solis_history.db`.

## Cloud sync health + daily rollups

`supabase/schema.sql` also creates `sync_status` (a heartbeat the laptop
upserts every minute) and `daily_energy` (one row per day, upserted every
5 minutes). The website uses the heartbeat to tell **"laptop offline"** apart
from **"inverter offline"**, and the daily table powers period summaries.
Re-run `supabase/schema.sql` once to create them (it is idempotent); until
then the site simply shows `—` for the heartbeat.

## Installable app (PWA)

The website ships a manifest and a service worker, so it can be **installed**
to a phone/desktop home screen (offline shell + last-known reading).

## Grid control relay (SONOFF via Home Assistant)

The relay feeding the grid charger is switched from the inverter's **own**
battery SOC (the value the dashboard shows, not a second SOC source):

| Condition | Action |
|-----------|--------|
| SOC <= `SONOFF_ON_SOC` (8 %) and relay OFF | turn ON |
| SOC >= `SONOFF_OFF_SOC` (10 %) and relay ON | turn OFF |
| in between | hold position (hysteresis) |

The two thresholds and the **Rule** switch are editable from both the local
dashboard and the hosted site. The switch disables SOC automation completely,
so you can set the relay manually and it will stay there. Saved values persist
in `sonoff_state.json`; the environment values are only first-run defaults.

Safety rules: stale data (poller offline) means *no action*, never a blind
switch; at least 60 s between relay actions; the dashboard button overrides
automation for `SONOFF_MANUAL_HOLD_S` (30 min, then auto resumes).

It drives the relay through Home Assistant, because the MINIR4 is paired
there. Set a long-lived token in `.env` (`SONOFF_HA_TOKEN`) plus
`SONOFF_ENTITY`.

## Public relay control (hosted website)

The hosted site is static, so it cannot reach Home Assistant. Relay commands
travel through Supabase instead:

```
website --PATCH--> relay_control --polled by--> local monitor --> HA
website <--SELECT-- relay_status <--written by-- local monitor
```

- `supabase/relay.sql` creates the command tables, RLS, the 3 s command
  throttle, and the `relay_config` rule-settings row. Run it once in the SQL
  editor (idempotent).
- `relay_status` is readable by signed-in members. `relay_control` and
  `relay_config` require the authenticated session described below; `anon`
  has no read or write access. The 3 s throttle limits command spam; the
  controller's 60 s action gap limits relay chatter.
- `dashboard_app/relay_cloud.py` polls every 5 s, applies commands through the
  same `SonoffController.manual()` / `set_rule()` paths as the dashboard, and
  publishes the result. A command is retried until Home Assistant confirms
  the relay state. Commands older than 5 minutes are dropped, never
  replayed; rule settings are last-write-wins.
- Turning ON asks for one confirming tap. Turning OFF is immediate.

Latency is up to ~5 s (queue poll), not instant.

## Private hosted site (6-digit PIN)

The hosted site is static, so the PIN is checked by **Supabase Auth**, not by
JavaScript. The anon key remains public, but it has no data access:

```
PIN screen -> Supabase Auth -> user JWT -> all reads/RPCs/relay writes
                                    |
                              RLS: is_app_user()
```

Setup:

1. Create the shared Auth user (already done in this deployment):
   `viewer@solis-monitor.local`, password = the 6-digit PIN. The PIN is not
   stored in the repository.
2. In Supabase → Authentication, **disable new user sign-ups** and tighten the
   sign-in rate limit (for example 10 attempts / 5 minutes per IP). A 6-digit
   PIN is only ~1M combinations; rate limiting is what makes it practical.
3. Run `supabase/auth_lockdown.sql` once. It creates `public.app_users`, adds
   the shared user, removes every `anon` grant, and makes all reads, history
   RPCs, and relay writes require an allowlisted authenticated user.
4. Deploy `web/`. The login page asks only for the PIN; the email is an
   identifier and is not shown.

Sessions are stored in `localStorage`, refreshed automatically, and last until
the **Lock** button is pressed, the browser storage is cleared, or the session
is revoked. To add another person, create their Auth user and insert their
`auth.users.id` into `public.app_users`. To revoke the shared PIN, change the
Auth user's password and sign out its sessions.

The service worker caches only the app shell, never Supabase responses, so
history and readings are not left in CacheStorage on a shared device. Logout
also clears `solis:last`, the lifetime cache, history `sessionStorage`, and the
service-worker cache.

The local Flask dashboard is unaffected: it keeps its own LAN gate and the
laptop keeps using `service_role` for polling, cloud sync, and relay control.

## Lifetime statistics

The hosted **Lifetime** tiles use `public.lifetime_stats`, a single row the
laptop upserts every 5 minutes from its complete SQLite archive. This is the
same calculation the local dashboard uses, so both show the same totals.

Run `supabase/lifetime.sql` once after `supabase/auth_lockdown.sql`. If the
table is missing, or the laptop has not published yet, the hosted site falls
back to integrating cloud history buckets and marks the note as **estimate**.

## Ask page (AI)

`/ask` answers questions such as "how long will my battery last with a 1 HP
aircon?" or "given the weather, what can I run today?". Set `AI_API_KEY` in
`.env` to turn it on, and `WEATHER_LAT` / `WEATHER_LON` for the solar forecast.

- `forecast.py` does all the math on the laptop: Open-Meteo sunshine, turned into
  watts with this system's own last two weeks, the usual load per hour, and a
  48-hour battery simulation down to the reserve.
- `records.py` adds up the recorded history for any period: totals, average day,
  best and worst days, peaks, and lists by day, week, month or hour of the day.
- `assistant.py` lets the AI ask for those numbers and explain them. It cannot
  switch anything.
- What leaves the laptop: the AI service gets the conversation, live readings,
  the forecast, the hourly usual load, recent daily and monthly totals, and the
  totals of any period a question is about. Open-Meteo gets the
  location. This also applies with `CLOUD_SYNC=0`.
- Appliance watts are typical values unless the question gives them.

## Access control (LAN)

The local dashboard is gated by MAC allowlist with a password fallback:

- `localhost` and this machine's own IPs always pass.
- A client whose MAC is in `DASHBOARD_ALLOWED_MACS` passes.
- Everything else (VPN, another subnet, a randomised phone MAC) gets the
  password form at `/login`; API calls get `401 auth_required`.

A MAC list is a convenience filter, not real security (MACs can be spoofed),
so keep the password strong. A password of digits only is shown as a PIN.
Visitors from the internet (Tailscale Funnel) share a limit of 20 wrong tries
a day; the home network and signed-in devices are not affected. The login page prints the detected MAC so it can
be copied into the allowlist. The hosted site is unaffected.

## Architecture (4 layers)

```
Layer 4  GUI ............ dashboard_app/templates/ + static/
Layer 3  API ............ dashboard_app/api.py        (Flask JSON endpoints)
Layer 2  Normalization .. dashboard_app/normalize.py  (normalized snapshot)
Layer 1  Modbus ......... dashboard_app/modbus_layer.py (pymodbus poller)
```

- Layer 1 reads the verified registers on a background thread.
- Layer 2 converts raw registers into a **state-aware** snapshot
  (`available` / `unavailable` / `unverified` / `error`).
- Layer 3 exposes `GET /api/status`, `GET /api/diagnostics`, `GET /api/config`,
  and `GET /api/history`.
- The data logger (Layer 2 companion) writes each snapshot to SQLite.
- The GUI polls `/api/status` every 2 seconds and re-renders in place.

**No fabricated values.** Unverified registers render as `--`. Grid
disconnection is a normal state, not an error.

## Load Power (total)

Registers 33147 (`house_load`) and 33148 (`backup_load`) are two output
ports. On this installation 33147 is almost always 0 and 33148 carries the
load in **both** grid states, so the dashboard's **Load Power** is their sum
(labelled "Total Load (House + Backup)"), with the two individual values
shown beneath it.

## Energy Flow Diagram

The inverter is shown as the central hub connecting Solar, Battery, Load,
and Grid. The inverter itself displays no value — it is the junction, not
a measurement point. Arrows indicate direction only when the relevant
power data is available:

| Link | Arrow when active |
|------|-------------------|
| Solar → Inverter | PV power > 0 |
| Inverter → Load | Load power > 0 |
| Battery ↔ Inverter | discharging: battery → hub; charging: hub → battery |
| Grid ↔ Inverter | import: grid → hub (up); export: hub → grid (down) |

## Files

| File / Folder | Purpose |
|---------------|---------|
| `solis_diagnostic.py` | Phase 1 CLI diagnostic (kept) |
| `solis_verified_read.py` | Clean verified-register readout (kept) |
| `run_dashboard.py` | Web dashboard entry point (localhost) |
| `run_server.py` | Web dashboard entry point bound to 0.0.0.0 (LAN) |
| `cloud_sync.py` | Laptop side: push readings to Supabase (every 10s) |
| `run_cloud_sync.bat` | Launcher for cloud_sync.py |
| `supabase/schema.sql` | Supabase tables + `history_buckets` + RLS (run first) |
| `supabase/rollup.sql` | 1-minute rollup + `history_buckets_fast` (run once) |
| `supabase/relay.sql` | Relay command queue + rule settings (run once) |
| `supabase/auth_lockdown.sql` | Private-site PIN gate: `app_users` + authenticated-only RLS (run last) |
| `supabase/retention.sql` | Keeps 14 days of raw cloud readings, deletes older ones daily (run after rollup) |
| `supabase/lifetime.sql` | Exact lifetime totals published by the laptop (run after auth_lockdown) |
| `web/` | **Vercel static site** (reads from Supabase) |
| `web/config.js` | Supabase URL + anon key + shared Auth email |
| `web/login.html` | PIN screen for the hosted site |
| `web/js/auth.js` | Supabase Auth login / refresh / lock |
| `dashboard_app/config.py` | Connection + app settings |
| `dashboard_app/registers.py` | **Single source of truth** for the register map |
| `dashboard_app/modbus_layer.py` | Layer 1: Modbus acquisition + poller |
| `dashboard_app/normalize.py` | Layer 2: normalized snapshot |
| `dashboard_app/api.py` | Layer 3: Flask API |
| `dashboard_app/data_logger.py` | SQLite history recorder (background thread) |
| `dashboard_app/cloud_sync.py` | Supabase uploader, heartbeat, daily energy |
| `dashboard_app/sonoff.py` | Grid-control relay (SOC hysteresis via Home Assistant) |
| `dashboard_app/relay_cloud.py` | Website relay/rule command queue |
| `dashboard_app/forecast.py` | Solar forecast + battery simulation |
| `dashboard_app/records.py` | Ask page: totals and averages from recorded history |
| `dashboard_app/assistant.py` | Ask page: AI service + battery and history tools |
| `dashboard_app/access.py` | LAN gate: MAC allowlist + password fallback |
| `tests/` | Automated tests: `python3 -m unittest discover -s tests` |
| `dashboard_app/templates/` | Layer 4: HTML pages |
| `dashboard_app/static/` | Layer 4: CSS + JS (incl. local Chart.js, works offline) |
| `archive/` | Temporary Phase 1 discovery scripts |

## Verified Register Map (S6-EH1P, ESINV-33000ID protocol)

All registers use **Function 04 (Read Input Registers)**, no address offset.
Cross-validated against the inverter LCD on 2026-08-11.

| Register | Parameter | Type | Scale |
|----------|-----------|------|-------|
| 33049 | PV1 Voltage | U16 | x0.1 V |
| 33050 | PV1 Current | U16 | x0.1 A |
| 33051 | PV2 Voltage | U16 | x0.1 V |
| 33052 | PV2 Current | U16 | x0.1 A |
| 33057-58 | PV Power Total | U32 | x1 W |
| 33073 | Grid Voltage | U16 | x0.1 V |
| 33079-80 | AC Power | S32 | x1 W |
| 33094 | Grid Frequency | U16 | x0.01 Hz |
| 33133 | Battery Voltage | U16 | x0.1 V |
| 33134 | Battery Current | S16 | x0.1 A |
| 33135 | Battery Direction | U16 | 0=charge, 1=discharge |
| 33139 | Battery SOC | U16 | x1 % |
| 33140 | Battery SOH | U16 | x1 % |
| 33141 | BMS Voltage | U16 | x0.01 V |
| 33147 | House Load | U16 | x1 W |
| 33148 | Backup Load | U16 | x1 W |
| 33149-50 | Battery Power | S32 | x1 W |

## DEMO Mode

For UI development without touching the inverter, set `DEMO_MODE = True`
in `dashboard_app/config.py`. The API then returns clearly-labeled mock data
and the dashboard shows a **DEMO DATA** badge. Never enable for production.

## Project Phases

1. **Phase 1 (DONE):** Communication and Modbus verification
2. **Phase 2A (IN PROGRESS):** Graphical interface (layered architecture)
3. **Phase 2B:** Reliable inverter data acquisition
4. **Phase 3:** Data normalization and decoding (partial in 2A)
5. **Phase 4:** Local database and historical data
6. **Phase 5:** Backend/API (partial in 2A)
7. **Phase 6:** Web dashboard (partial in 2A)
8. **Phase 7:** Charts and historical analytics
9. **Phase 8:** Alerts and notifications
10. **Phase 9:** Authentication and secure remote access
11. **Phase 10:** Optional advanced features
