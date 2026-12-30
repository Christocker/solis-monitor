"""
Dashboard configuration.

Central place for connection settings and application settings.
The Phase 1 diagnostic tool keeps its own copy of these values so it
can remain fully independent.
"""

import os


def _load_env_file():
    """Load KEY=VALUE pairs from the project .env (if present).

    Dependency-free, and values already exported in the environment win, so a
    systemd unit or a shell export can still override the file.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "..", ".env"), os.path.join(here, ".env")):
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    os.environ.setdefault(
                        key.strip(), value.strip().strip('"').strip("'")
                    )
        except OSError:
            pass
        return


_load_env_file()

# Modbus TCP connection to the S2-WL-ST data logger.
# The logger gets its address over DHCP, so it can move. Override without
# editing code by setting SOLIS_HOST / SOLIS_PORT in the environment
# (e.g. in the systemd unit or a .env file).
CONFIG = {
    "host": os.environ.get("SOLIS_HOST", "192.168.1.45"),
    "port": int(os.environ.get("SOLIS_PORT", "502")),
    "slave_id": int(os.environ.get("SOLIS_SLAVE_ID", "1")),
    "timeout": 3,          # seconds
    "retries": 2,
    "retry_delay": 1.0,    # seconds between retries
}

# How often the background poller reads the inverter (seconds)
POLL_INTERVAL = 2.0

# Optional LAN auto-discovery. The logger's DHCP lease can change (it has
# happened before), so if the configured host stops answering, the poller can
# scan the subnet for a Modbus device that answers the PV1-voltage register
# and adopt it. Disable with SOLIS_DISCOVERY=0.
DISCOVERY_ENABLED = os.environ.get("SOLIS_DISCOVERY", "1").lower() not in (
    "0", "false", "no", "off",
)
DISCOVERY_AFTER = float(os.environ.get("SOLIS_DISCOVERY_AFTER", "30"))     # s offline before scanning
DISCOVERY_INTERVAL = float(os.environ.get("SOLIS_DISCOVERY_INTERVAL", "300"))  # s between scans

# Grid is considered connected when grid voltage is above this threshold (V)
GRID_CONNECTED_THRESHOLD_V = 50.0

# Grid power is derived from the energy balance (no dedicated grid meter):
#   grid = load - pv - battery   (+battery = discharging)
# Positive = importing, negative = exporting. |value| below this is treated as
# zero to hide register rounding/measurement noise.
GRID_POWER_DEADBAND_W = float(os.environ.get("GRID_POWER_DEADBAND_W", "50"))

# Grid CO2 intensity used for the "CO2 avoided" estimate (kg CO2e per kWh).
# Default ~0.7 (typical grid); override with CO2_KG_PER_KWH.
CO2_KG_PER_KWH = float(os.environ.get("CO2_KG_PER_KWH", "0.7"))

# A mature tree absorbs roughly this many kg CO2 per year (for the equivalent).
CO2_KG_PER_TREE_YEAR = 21.0

# --- Battery runtime estimate -------------------------------------------
# The inverter reports battery SOC (%), not kWh, so a pack capacity is needed
# to turn "state of charge" into "remaining energy". Leave BATTERY_CAPACITY_KWH
# unset (or 0) to auto-detect it from the recorded charge/discharge history;
# set it to a number to override the measurement.
_cap_env = os.environ.get("BATTERY_CAPACITY_KWH", "").strip()
BATTERY_CAPACITY_KWH = float(_cap_env) if _cap_env and float(_cap_env) > 0 else None

# SOC (%) treated as the usable floor: runtime is counted down to this level,
# not 0 %, because the inverter stops discharging at its own cutoff.
BATTERY_RESERVE_SOC = float(os.environ.get("BATTERY_RESERVE_SOC", "10"))

# Round-trip efficiency used to turn an AC load into battery draw when
# estimating runtime (an AC load of 1000 W draws ~1000/efficiency W from the
# pack). 0.93 is a typical hybrid-inverter figure; override if measured.
INVERTER_EFFICIENCY = float(os.environ.get("INVERTER_EFFICIENCY", "0.93"))

# Web server
SERVER_HOST = "0.0.0.0"     # all interfaces so other devices on the LAN can connect
SERVER_PORT = 8080

# --- Cloud copy (Supabase) and remote commands from the hosted site ----------
# CLOUD_SYNC=0 keeps everything on this laptop: nothing is sent to or read
# from Supabase, even when its URL and key are set.
CLOUD_SYNC_ENABLED = os.environ.get("CLOUD_SYNC", "1").strip().lower() not in (
    "0", "false", "no", "off",
)

# --- Grid-control relay (SONOFF MINIR4 through Home Assistant) --------------
# The relay switches the grid charger. It is driven from the inverter's own
# battery SOC (the same value the dashboard shows), not a second SOC source.
SONOFF_ENABLED = os.environ.get("SONOFF_ENABLED", "1").lower() not in (
    "0", "false", "no", "off",
)
SONOFF_HA_URL = os.environ.get("SONOFF_HA_URL", "http://127.0.0.1:8123").rstrip("/")
SONOFF_HA_TOKEN = os.environ.get("SONOFF_HA_TOKEN", "").strip()
SONOFF_ENTITY = os.environ.get(
    "SONOFF_ENTITY", "switch.minir4_solis_grid_control_sonoff_1002990982_1"
).strip()
SONOFF_ON_SOC = float(os.environ.get("SONOFF_ON_SOC", "8"))     # turn ON at or below
SONOFF_OFF_SOC = float(os.environ.get("SONOFF_OFF_SOC", "10"))  # turn OFF at or above
SONOFF_MANUAL_HOLD_S = float(os.environ.get("SONOFF_MANUAL_HOLD_S", "1800"))
SONOFF_EVAL_INTERVAL = float(os.environ.get("SONOFF_EVAL_INTERVAL", "5"))
SONOFF_MIN_ACTION_GAP = float(os.environ.get("SONOFF_MIN_ACTION_GAP", "60"))
SONOFF_STALE_S = float(os.environ.get("SONOFF_STALE_S", "60"))

# --- Ask page (AI + weather) ------------------------------------------------
# Off until AI_API_KEY is set. Works with any "chat completions" service.
AI_API_KEY = os.environ.get("AI_API_KEY", "").strip()
AI_BASE_URL = (os.environ.get("AI_BASE_URL", "").strip()
               or "https://api.groq.com/openai/v1").rstrip("/")
AI_MODEL = os.environ.get("AI_MODEL", "").strip() or "openai/gpt-oss-120b"
# Location for the Open-Meteo forecast. Two decimals is about 1 km. Without it
# the solar estimate uses the average of recent days.
WEATHER_LAT = float(os.environ["WEATHER_LAT"]) if os.environ.get("WEATHER_LAT") else None
WEATHER_LON = float(os.environ["WEATHER_LON"]) if os.environ.get("WEATHER_LON") else None
# The most the inverter can supply at once (S6-EH1P6K = 6 kW).
INVERTER_MAX_W = int(os.environ.get("INVERTER_MAX_W", "6000"))

# --- Dashboard access ------------------------------------------------------
# MAC allowlist: listed devices get straight in; anything else must enter the
# password. Format: aa:bb:cc:dd:ee:ff, comma separated. Empty = password for
# everyone (loopback and this machine's own addresses are always allowed).
DASHBOARD_ALLOWED_MACS = os.environ.get("DASHBOARD_ALLOWED_MACS", "").strip()
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "").strip()
DASHBOARD_SESSION_DAYS = int(os.environ.get("DASHBOARD_SESSION_DAYS", "30"))
DASHBOARD_LOGIN_MAX_TRIES = int(os.environ.get("DASHBOARD_LOGIN_MAX_TRIES", "5"))
DASHBOARD_LOGIN_WINDOW_S = float(os.environ.get("DASHBOARD_LOGIN_WINDOW_S", "300"))

# Optional DEMO mode. When True, the API serves clearly-labeled mock data
# instead of touching the inverter. NEVER enable this for production.
DEMO_MODE = False
