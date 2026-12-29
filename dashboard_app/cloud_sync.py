"""
CLOUD SYNC (integrated into the dashboard process).

Reads the shared Modbus snapshot (the dashboard's own Modbus connection)
and pushes it to a Supabase cloud database every ~10 seconds, so the
Vercel-hosted website can show live data from anywhere.

This module is used in two ways:
  1. Standalone (repo root cloud_sync.py) with its own ModbusReader.
  2. Integrated (dashboard_app/api.py) reusing the dashboard's shared
     reader, because the S2-WL-ST logger allows only ONE Modbus TCP
     connection at a time.

The sync itself is STRICTLY READ-ONLY toward the inverter.
"""

import json
import math
import os
import socket
import threading
import time
from datetime import datetime, timezone

import requests

# One keep-alive session for every Supabase call (avoids a TLS handshake
# per upload).
_SESSION = requests.Session()

from .config import CONFIG
from . import normalize


def _sync_interval():
    """CLOUD_SYNC_INTERVAL from the environment (default 10 s, minimum 2 s)."""
    try:
        value = float(os.environ.get("CLOUD_SYNC_INTERVAL", ""))
    except ValueError:
        return 10.0
    return max(2.0, value) if math.isfinite(value) else 10.0


# How often to push a reading to the cloud (seconds). Every upload is a stored
# row plus a logged API request, and Supabase limits both, so this is slower
# than the local 2 s recording. The website treats data older than 45 s as
# offline: stay well below that.
SYNC_INTERVAL = _sync_interval()

# Column names for the Supabase "readings" table (match the SQLite logger).
READINGS_COLUMNS = [
    "pv1_voltage", "pv1_current", "pv2_voltage", "pv2_current",
    "pv_power", "grid_voltage", "grid_frequency",
    "battery_voltage", "battery_current", "battery_power",
    "battery_soc", "battery_soh", "house_load", "backup_load",
]

# Map snapshot field -> (category, key)
SNAPSHOT_MAP = {
    "pv1_voltage": ("solar", "pv1_voltage"),
    "pv1_current": ("solar", "pv1_current"),
    "pv2_voltage": ("solar", "pv2_voltage"),
    "pv2_current": ("solar", "pv2_current"),
    "pv_power": ("solar", "power"),
    "grid_voltage": ("grid", "voltage"),
    "grid_frequency": ("grid", "frequency"),
    "battery_voltage": ("battery", "voltage"),
    "battery_current": ("battery", "current"),
    "battery_power": ("battery", "power"),
    "battery_soc": ("battery", "soc"),
    "battery_soh": ("battery", "soh"),
    "house_load": ("load", "house_load"),
    "backup_load": ("load", "backup_power"),
}


def load_env():
    """Load a .env file if present (simple KEY=VALUE lines)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env")
    if not os.path.exists(path):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def get_credentials():
    """Return (url, key) from env, or (None, None) if missing."""
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_KEY", "")
    return (url or None), (key or None)


def supabase_post(table, payload, url, key):
    """Insert a row (or rows) into a Supabase table via PostgREST."""
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }
    resp = _SESSION.post(
        f"{url}/rest/v1/{table}", headers=headers,
        data=json.dumps(payload), timeout=10,
    )
    resp.raise_for_status()
    return resp


def build_row(snapshot):
    """Build a single DB row from the normalized snapshot."""
    row = {}
    for col in READINGS_COLUMNS:
        cat, key = SNAPSHOT_MAP[col]
        field = snapshot.get(cat, {}).get(key)
        if field and field.get("state") == "available" and field.get("value") is not None:
            row[col] = field["value"]
        else:
            row[col] = None
    return row


def build_upload_row(snapshot, now=None):
    """Timestamped row ready to upload, or None when the inverter is offline.

    An all-empty row must never be uploaded: the website judges whether the
    system is online from the newest row's age.
    """
    row = build_row(snapshot)
    if all(value is None for value in row.values()):
        return None
    row["ts_unix"] = time.time() if now is None else now
    row["ts_iso"] = time.strftime(
        "%Y-%m-%d %H:%M:%S", time.localtime(row["ts_unix"])
    )
    return row


def next_deadline(previous, interval, now):
    """Next upload time on a steady cadence.

    Ticks missed during a slow or failed upload are skipped. Catching up would
    send a burst of near-identical rows as fast as the network allows.
    """
    return max(previous + interval, now)


def sync_system_info(snapshot, url, key, capacity_kwh=None):
    """Write the system identity row (serial, model, protocol, capacity).

    Returns True when the row was written with the capacity included, False
    when the optional battery_capacity_kwh column is not present yet (older
    schema) and the identity was written without it.
    """
    sys = snapshot.get("system", {})
    product = sys.get("product_model", {}).get("value")
    row = {
        "id": 1,
        "serial_number": sys.get("serial_number", {}).get("value"),
        "inverter_model": sys.get("inverter_model", {}).get("value"),
        "protocol_version": sys.get("protocol_version", {}).get("value"),
        # product_model is an INTEGER column in Supabase
        "product_model": int(product) if product is not None else None,
    }
    include_cap = capacity_kwh is not None
    if include_cap:
        row["battery_capacity_kwh"] = capacity_kwh
    # Upsert: insert or update row with id=1
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    endpoint = f"{url}/rest/v1/system_info?on_conflict=id"
    resp = requests.post(endpoint, headers=headers,
                         data=json.dumps([row]), timeout=10)
    if resp.status_code >= 400 and include_cap:
        # Column not added yet -> write identity without the capacity.
        row.pop("battery_capacity_kwh", None)
        resp = requests.post(endpoint, headers=headers,
                             data=json.dumps([row]), timeout=10)
        resp.raise_for_status()
        return False
    resp.raise_for_status()
    return True


def supabase_upsert(table, rows, url, key, on_conflict=None):
    """Insert or update rows (PostgREST upsert)."""
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    endpoint = f"{url}/rest/v1/{table}"
    if on_conflict:
        endpoint += f"?on_conflict={on_conflict}"
    resp = _SESSION.post(endpoint, headers=headers, data=json.dumps(rows), timeout=10)
    resp.raise_for_status()
    return resp


# How often to write the heartbeat / daily-energy rollups (seconds).
HEARTBEAT_INTERVAL = 60.0
ENERGY_INTERVAL = 300.0


class CloudSyncer:
    """Background thread that pushes the shared reader's snapshot to Supabase."""

    def __init__(self, reader, interval=SYNC_INTERVAL):
        self._reader = reader
        self._interval = interval
        self._stop_event = threading.Event()
        self._thread = None
        self._url, self._key = get_credentials()
        # Health / heartbeat state
        self._last_ok = None
        self._inverter_offline = False  # nothing to upload, but sync is alive
        self._errors = 0
        self._last_error = None
        self._last_heartbeat = 0.0
        self._last_energy = 0.0
        self._last_lifetime = 0.0
        self._lifetime_missing = False
        self._error_printed = 0
        self._capacity_synced = False   # battery capacity pushed to system_info

    @property
    def configured(self):
        return bool(self._url and self._key)

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        if not self.configured:
            print(" WARNING: Cloud sync disabled - SUPABASE_URL / "
                  "SUPABASE_SERVICE_KEY not set (see .env.example).")
            return
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="cloud-sync"
        )
        self._thread.start()

    def get_status(self):
        """Health snapshot for the local API / UI."""
        now = time.time()
        return {
            "configured": self.configured,
            "last_sync_unix": self._last_ok,
            "age_seconds": round(now - self._last_ok, 1) if self._last_ok else None,
            "error_count": self._errors,
            "last_error": self._last_error,
        }

    def _maybe_heartbeat(self):
        now = time.time()
        if now - self._last_heartbeat < HEARTBEAT_INTERVAL:
            return
        self._last_heartbeat = now
        # With the inverter offline there is nothing to upload, so the last
        # upload gets old although this laptop is fine. Report "alive now", or
        # the website would say LAPTOP OFFLINE instead of INVERTER OFFLINE.
        last_sync = now if self._inverter_offline else self._last_ok
        try:
            supabase_upsert("sync_status", [{
                "id": 1,
                "laptop_host": socket.gethostname(),
                "last_sync_unix": last_sync,
                "last_sync_iso": time.strftime(
                    "%Y-%m-%d %H:%M:%S",
                    time.localtime(last_sync or now)),
                "last_error": self._last_error,
                "error_count": self._errors,
                "active_alerts": self._active_alerts(),
            }], self._url, self._key, on_conflict="id")
        except requests.RequestException:
            pass          # heartbeat is best-effort

    @staticmethod
    def _active_alerts():
        try:
            from . import alerts
            return alerts.active_alerts()
        except Exception:
            return []

    def _maybe_energy(self):
        now = time.time()
        if now - self._last_energy < ENERGY_INTERVAL:
            return
        self._last_energy = now
        try:
            from . import data_logger
            rows = []
            for offset in (0, 1):
                lt = time.localtime(now - offset * 86400)
                start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                     0, 0, 0, 0, 0, -1))
                end = now if offset == 0 else start + 86400
                summ = data_logger.logger.energy_summary(start, end)
                if not summ.get("intervals"):
                    continue
                rows.append({
                    "day": time.strftime("%Y-%m-%d", time.localtime(start)),
                    "solar_kwh": round(summ["solar"], 3),
                    "consumption_kwh": round(summ["consumption"], 3),
                    "battery_charge_kwh": round(summ["battery_charge"], 3),
                    "battery_discharge_kwh": round(summ["battery_discharge"], 3),
                    "grid_import_kwh": round(summ["grid_import"], 3),
                    "grid_export_kwh": round(summ["grid_export"], 3),
                    "samples": summ["samples"],
                })
            if rows:
                supabase_upsert("daily_energy", rows, self._url, self._key,
                                on_conflict="day")
        except Exception as exc:
            self._last_error = str(exc)

    def _maybe_lifetime(self):
        """Publish the laptop's exact lifetime totals every 5 minutes.

        The hosted site prefers this row over its cloud-bucket estimate, so the
        hosted and local dashboards show the same numbers. If the table has
        not been created yet, log once and keep going; the site falls back to
        the estimate.
        """
        now = time.time()
        if now - self._last_lifetime < ENERGY_INTERVAL:
            return
        try:
            from . import lifetime
            data = lifetime.peek()
            if not data:
                # The API's lifetime worker warms this cache in its own
                # thread; retry soon without blocking the upload loop.
                self._last_lifetime = now - ENERGY_INTERVAL + 15
                return
            self._last_lifetime = now
            supabase_upsert("lifetime_stats", [{
                "id": 1,
                "solar_kwh": data["solar_kwh"],
                "consumption_kwh": data["consumption_kwh"],
                "battery_charge_kwh": data["battery_charge_kwh"],
                "battery_discharge_kwh": data["battery_discharge_kwh"],
                "grid_import_kwh": data["grid_import_kwh"],
                "grid_export_kwh": data["grid_export_kwh"],
                "first_record": data["first_record"],
                "samples": data["samples"],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }], self._url, self._key, on_conflict="id")
            if self._lifetime_missing:
                print(" Cloud sync: lifetime stats published.")
                self._lifetime_missing = False
        except requests.RequestException as exc:
            # Retry soon: the table may be created while the service is up.
            self._last_lifetime = now - ENERGY_INTERVAL + 30
            if not self._lifetime_missing:
                self._lifetime_missing = True
                print(" Cloud sync: lifetime_stats table unavailable "
                      f"({exc}); run supabase/lifetime.sql to show exact totals.")

    def stop(self):
        self._stop_event.set()

    def _loop(self):
        sync_started = False
        last_read = None            # reading already uploaded
        next_tick = time.monotonic()
        while not self._stop_event.is_set():
            try:
                raw, errors, read_at = self._reader.get_timed_snapshot()
                identification = self._reader.get_identification()
                snapshot = normalize.build_snapshot(raw, errors, identification)

                if not sync_started:
                    serial = snapshot.get("system", {}).get("serial_number", {}).get("value")
                    if serial:
                        sync_system_info(snapshot, self._url, self._key)
                        sync_started = True
                        print(" Cloud sync: system identity synced.")

                # The API's worker measures the battery capacity in its own
                # thread (about a minute after a start). Never measure it here:
                # uploads would wait for it. Push it once it is known (needs the schema column; harmless
                # if the column has not been added yet).
                if not self._capacity_synced:
                    from . import data_logger
                    info = data_logger.peek_battery_capacity()
                    cap = info.get("capacity_kwh") if info else None
                    if cap:
                        if sync_system_info(snapshot, self._url, self._key,
                                            capacity_kwh=cap):
                            self._capacity_synced = True
                            print(f" Cloud sync: battery capacity synced ({cap} kWh).")
                        else:
                            self._capacity_synced = True
                            print(" Cloud sync: battery_capacity_kwh column missing "
                                  "- run supabase/schema.sql to sync capacity.")

                # No new reading since the last upload: the inverter stopped
                # answering. Sending it again would make old values look live.
                row = (None if read_at == last_read
                       else build_upload_row(snapshot, read_at))
                self._inverter_offline = row is None
                if row is not None:
                    supabase_post("readings", [row], self._url, self._key)
                    last_read = read_at
                    self._last_ok = time.time()
                    self._errors = 0
                    self._error_printed = 0
                    self._last_error = None

            except requests.RequestException as exc:
                self._errors += 1
                self._last_error = str(exc)
                self._error_printed += 1
                if self._error_printed <= 1 or self._error_printed % 30 == 0:
                    print(f"  ! cloud sync upload failed ({self._error_printed}): {exc}")
            except Exception as exc:
                self._errors += 1
                self._last_error = str(exc)
                self._error_printed += 1
                if self._error_printed <= 1 or self._error_printed % 30 == 0:
                    print(f"  ! cloud sync error ({self._error_printed}): "
                          f"{type(exc).__name__}: {exc}")

            self._maybe_heartbeat()
            self._maybe_energy()
            self._maybe_lifetime()

            # Sleep only the remainder of the interval so the upload
            # cadence stays exactly SYNC_INTERVAL (not interval + upload time).
            next_tick = next_deadline(next_tick, self._interval, time.monotonic())
            delay = next_tick - time.monotonic()
            if delay > 0:
                self._stop_event.wait(delay)


# Single shared syncer instance used by the dashboard app.
syncer = CloudSyncer(None)


def start_syncer(reader):
    """Start the shared cloud syncer against the given reader (idempotent)."""
    load_env()
    syncer._reader = reader
    syncer._url, syncer._key = get_credentials()
    syncer.start()
