"""
LAYER 3: APPLICATION / API LAYER.

Responsibility:
  - Expose the normalized snapshot to the GUI over HTTP (JSON).
  - Serve the web pages and static assets.
  - Report diagnostics (register table + stats).

This layer never talks to Modbus directly; it consumes Layer 1 raw data
via Layer 2 normalization.
"""

import math
import threading
import time

from flask import jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from .config import (
    CLOUD_SYNC_ENABLED, DEMO_MODE, SERVER_HOST, SERVER_PORT, POLL_INTERVAL, CONFIG,
    CO2_KG_PER_KWH, CO2_KG_PER_TREE_YEAR,
    BATTERY_RESERVE_SOC, INVERTER_EFFICIENCY,
)
from . import modbus_layer
from . import normalize
from . import data_logger
from . import cloud_sync
from . import alerts
from . import sonoff
from . import relay_cloud
from . import access
from . import delivery
from . import lifetime
from . import assistant
from . import forecast

# Grid-control relay (SONOFF MINIR4 through Home Assistant). The SOC provider
# is wired up in create_app() so this module stays import-safe.
sonoff_controller = sonoff.SonoffController()
relay_cloud_sync = relay_cloud.RelayCloud(sonoff_controller)


# --- Today's energy totals (integrated from recorded readings) ---
_ENERGY_CACHE_SECONDS = 20.0
_energy_cache = {"t": 0.0, "fields": None}


def _start_of_today():
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _energy_field(name, value):
    if value is None:
        return {"name": name, "value": None, "state": "unavailable", "unit": "kWh"}
    return {"name": name, "value": round(value, 3), "state": "available", "unit": "kWh"}


def _today_energy_fields():
    """Today's energy totals, computed from recorded readings (cached ~20s)."""
    now = time.time()
    if (_energy_cache["fields"] is not None
            and now - _energy_cache["t"] < _ENERGY_CACHE_SECONDS):
        return _energy_cache["fields"]
    try:
        summary = data_logger.logger.energy_summary(_start_of_today(), now)
    except Exception:
        summary = {}
    has_data = bool(summary.get("intervals"))
    val = lambda key: (summary.get(key) if has_data else None)
    fields = {
        "today_solar": _energy_field("Today's Solar Generation", val("solar")),
        "today_consumption": _energy_field("Today's Consumption", val("consumption")),
        "today_battery_charge": _energy_field("Today's Battery Charged",
                                              val("battery_charge")),
        "today_battery_discharge": _energy_field("Today's Battery Discharged",
                                                 val("battery_discharge")),
        # Grid import/export are derived from the power balance (only from the
        # point where the battery sign is trustworthy).
        "grid_import": _energy_field("Grid Import", val("grid_import")),
        "grid_export": _energy_field("Grid Export", val("grid_export")),
    }
    _energy_cache["t"] = now
    _energy_cache["fields"] = fields
    return fields


# --- Lifetime totals (whole recorded history) ---
_LIFETIME_CACHE_SECONDS = 300.0
_lifetime_cache = {"t": 0.0, "fields": None}


def _co2_field(name, kwh):
    """CO2 avoided estimate (kg) from generated kWh, plus a tree-year equivalent."""
    if kwh is None:
        return {"name": name, "value": None, "state": "unavailable",
                "unit": "kg", "trees": None}
    co2 = kwh * CO2_KG_PER_KWH
    return {
        "name": name,
        "value": round(co2, 1),
        "state": "available",
        "unit": "kg",
        "trees": round(co2 / CO2_KG_PER_TREE_YEAR, 1),
    }


def _lifetime_placeholders():
    return {
        "lifetime_solar": _energy_field("Lifetime Solar Generation", None),
        "lifetime_consumption": _energy_field("Lifetime Consumption", None),
        "lifetime_battery_charge": _energy_field("Lifetime Battery Charged", None),
        "lifetime_battery_discharge": _energy_field("Lifetime Battery Discharged", None),
        "co2_avoided": _co2_field("CO2 Avoided", None),
        "first_record": None,
    }


def _compute_lifetime_fields():
    """Build the field-shaped lifetime totals from the shared cache."""
    data = lifetime.get()
    if not data:
        return None
    return {
        "lifetime_solar": _energy_field("Lifetime Solar Generation", data["solar_kwh"]),
        "lifetime_consumption": _energy_field("Lifetime Consumption", data["consumption_kwh"]),
        "lifetime_battery_charge": _energy_field("Lifetime Battery Charged",
                                                 data["battery_charge_kwh"]),
        "lifetime_battery_discharge": _energy_field("Lifetime Battery Discharged",
                                                    data["battery_discharge_kwh"]),
        "co2_avoided": _co2_field("CO2 Avoided", data["solar_kwh"]),
        "first_record": data["first_record"],
        "computed_at": data.get("computed_at"),
    }


def _lifetime_energy_fields():
    """Serve the last computed lifetime totals (never block on the scan)."""
    return _lifetime_cache["fields"] or _lifetime_placeholders()


# --- Battery pack capacity (auto-detected from history; cached) ---
_capacity_cache = {"t": 0.0, "info": None}


def _compute_capacity_info():
    """Return capacity info (env override or measured; cached by the logger)."""
    return data_logger.battery_capacity_info()


def _capacity_field():
    info = _capacity_cache["info"]
    if not info or info.get("capacity_kwh") is None:
        return {"name": "Battery Capacity", "value": None,
                "state": "unavailable", "unit": "kWh"}
    field = {"name": "Battery Capacity", "value": info["capacity_kwh"],
             "state": "available", "unit": "kWh",
             "source": info.get("source")}
    if info.get("soc_min") is not None:
        field["soc_min"] = info["soc_min"]
        field["soc_max"] = info["soc_max"]
    return field


def _lifetime_loop():
    while True:
        try:
            fields = _compute_lifetime_fields()
            if fields:
                _lifetime_cache["t"] = time.time()
                _lifetime_cache["fields"] = fields
            info = _compute_capacity_info()
            if info:
                _capacity_cache["info"] = info
        except Exception as exc:
            print(f"[lifetime] error: {type(exc).__name__}: {exc}")
        time.sleep(_LIFETIME_CACHE_SECONDS)


def start_lifetime_worker():
    threading.Thread(target=_lifetime_loop, daemon=True, name="lifetime").start()


# --- Short-lived cache for the (expensive) bucket aggregation ---
_BUCKETS_TTL = 30.0
_buckets_cache = {}


def _cached_buckets(start, end, buckets):
    key = (start, end, buckets)
    now = time.time()
    ent = _buckets_cache.get(key)
    if ent and now - ent[0] < _BUCKETS_TTL:
        return ent[1]
    rows = data_logger.logger.query_buckets(start, end, buckets)
    _buckets_cache[key] = (now, rows)
    if len(_buckets_cache) > 16:
        oldest = min(_buckets_cache, key=lambda k: _buckets_cache[k][0])
        _buckets_cache.pop(oldest, None)
    return rows


def _current_snapshot():
    """Return the latest normalized snapshot."""
    if DEMO_MODE:
        raw, errors = modbus_layer.build_demo_snapshot()
        identification = {
            "serial_number": [0x3130, 0x3331, 0x3733, 0x3032, 0x3541, 0x3237, 0x3130, 0x3335],
            "inverter_type": [0x2190],
            "product_model": [0x3173],
            "dsp_version": [21],
            "hmi_version": [41],
        }
        stats = {}
    else:
        raw, errors = modbus_layer.reader.get_raw_snapshot()
        identification = modbus_layer.reader.get_identification()
        stats = modbus_layer.reader.get_stats()

    snapshot = normalize.build_snapshot(raw, errors, identification)

    # Honesty: report the data's own timestamp and derive "online" from
    # freshness, so a dead poller cannot keep claiming SYSTEM ONLINE.
    now = time.time()
    last = stats.get("last_success_time")
    # Match the web client's freshness window (30 s).
    stale_after = max(15 * POLL_INTERVAL, 30.0)
    age = (now - last) if last is not None else None
    fresh = age is not None and age <= stale_after
    data_ts = last if last is not None else now

    system = snapshot.get("system", {})
    system["online"] = bool(fresh and system.get("online"))
    system["stale"] = (age is None) or (age > stale_after)
    system["age_seconds"] = round(age, 1) if age is not None else None
    iso = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(data_ts))
    system["last_update"] = iso
    system["data_ts_unix"] = data_ts
    snapshot["system"] = system
    snapshot["timestamp"] = iso

    snapshot["stats"] = {
        "last_success_time": last,
        "last_error_time": stats.get("last_error_time"),
        "last_error_message": stats.get("last_error_message"),
        "read_errors": stats.get("read_errors", 0),
        "connection_errors": stats.get("connection_errors", 0),
        "total_reads": stats.get("total_reads", 0),
        "stale": system["stale"],
        "age_seconds": system["age_seconds"],
        "cloud": cloud_sync.syncer.get_status(),
    }
    energy = _today_energy_fields()
    energy.update(_lifetime_energy_fields())
    snapshot["energy"] = energy
    # Battery pack capacity (used for the runtime estimate) and the constants
    # the client needs to turn SOC + a chosen load into "time left".
    if isinstance(snapshot.get("battery"), dict):
        snapshot["battery"]["capacity_kwh"] = _capacity_field()
    snapshot["runtime"] = {
        "reserve_soc": BATTERY_RESERVE_SOC,
        "efficiency": INVERTER_EFFICIENCY,
    }
    snapshot["alerts"] = alerts.active_alerts()
    snapshot["sonoff"] = sonoff_controller.status()
    return snapshot


def _value(section, key):
    field = (section or {}).get(key) or {}
    return field.get("value") if field.get("state") == "available" else None


_days_cache = {}


def _recent_days(count=5):
    """One line per finished day; a finished day never changes."""
    lt, out = time.localtime(), []
    for back in range(count, 0, -1):
        start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - back, 0, 0, 0, 0, 0, -1))
        if start not in _days_cache:
            e = data_logger.logger.energy_summary(start, start + 86400)
            _days_cache[start] = (e["solar"], e["consumption"]) if e["samples"] else None
        if _days_cache[start]:
            out.append("- {}: solar {:.1f} kWh, house {:.1f} kWh".format(
                time.strftime("%A %d %b", time.localtime(start)), *_days_cache[start]))
    for old in [k for k in _days_cache if k < time.time() - 10 * 86400]:
        _days_cache.pop(old, None)
    return out


def _answer(messages):
    """Collect what the assistant needs from the same snapshot the page shows."""
    snap = _current_snapshot()
    battery, system = snap.get("battery"), snap.get("system") or {}
    soc, capacity = _value(battery, "soc"), _value(battery, "capacity_kwh")
    if not system.get("online") or soc is None:
        raise assistant.AskError("The inverter isn't sending data right now, so I can't work anything out.")
    if not capacity:
        raise assistant.AskError("The battery size is still being measured. Try again in a minute.")
    load, solar = _value(snap.get("load"), "power"), _value(snap.get("solar"), "power")
    power, relay = _value(battery, "power"), snap.get("sonoff") or {}
    auto = relay.get("auto") and relay.get("reachable")
    outlook = forecast.Outlook(data_logger.logger, soc, capacity, load,
                               relay.get("on_soc") if auto else None, solar_w=solar)
    watts = lambda v: "unknown" if v is None else f"{v:.0f}"
    live = {
        "battery": "power unknown" if power is None else "idle" if abs(power) <= 20
                   else f"{'charging' if power < 0 else 'supplying'} at {abs(power):.0f} W",
        "solar": watts(solar), "load": watts(load),
        "grid": "connected" if (snap.get("grid") or {}).get("connected") else "off",
        "switch": (f"The grid switch turns the grid on by itself at {relay['on_soc']:g}%." if auto
                   else "The automatic grid switch is off, so the house could lose power after that."),
    }
    return assistant.ask(messages, outlook, live, _recent_days())


def _sonoff_soc():
    """(soc %, data timestamp) for the relay controller.

    Uses the same snapshot the dashboard shows, so the relay can never be
    driven by a value the user isn't seeing.
    """
    snapshot = _current_snapshot()
    soc_field = (snapshot.get("battery") or {}).get("soc") or {}
    soc = soc_field.get("value") if soc_field.get("state") == "available" else None
    data_ts = (snapshot.get("system") or {}).get("data_ts_unix")
    return soc, data_ts


def _current_diagnostics():
    if DEMO_MODE:
        raw, errors = modbus_layer.build_demo_snapshot()
        stats = {
            "connection_errors": 0,
            "read_errors": 0,
            "total_reads": 0,
            "last_success_time": None,
            "last_error_time": None,
            "last_error_message": None,
        }
    else:
        raw, errors = modbus_layer.reader.get_raw_snapshot()
        stats = modbus_layer.reader.get_stats()
    return normalize.build_diagnostics_snapshot(raw, errors, stats)


def create_app():
    """Application factory."""
    from flask import Flask
    app = Flask(__name__)
    app.config["DEMO_MODE"] = DEMO_MODE

    # LAN access gate (MAC allowlist + password fallback), registered before
    # any route so it covers every page and API call.
    access.init_app(app)
    delivery.init_app(app)

    @app.errorhandler(Exception)
    def _handle_error(e):
        """Always answer API/browser errors as JSON, never a bare HTML 500."""
        if isinstance(e, HTTPException):
            return jsonify({"error": e.name}), (e.code or 500)
        app.logger.exception("unhandled error")
        return jsonify({"error": "internal server error"}), 500

    @app.route("/")
    def dashboard():
        return render_template("dashboard.html")

    @app.route("/history")
    def history():
        return render_template("history.html")

    @app.route("/system")
    def system():
        return render_template("system.html")

    @app.route("/ask")
    def ask():
        return render_template("ask.html", enabled=assistant.enabled(),
                               weather=forecast.WEATHER_LAT is not None)

    @app.route("/api/ask", methods=["POST"])
    def api_ask():
        if not assistant.enabled():
            return jsonify({"error": "Add AI_API_KEY to .env and restart to use this page."}), 503
        body = request.get_json(silent=True)
        try:
            return jsonify(_answer(body.get("messages") if isinstance(body, dict) else None))
        except assistant.AskError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/status")
    def api_status():
        return jsonify(_current_snapshot())

    @app.route("/api/sonoff")
    def api_sonoff():
        return jsonify(sonoff_controller.status())

    @app.route("/api/sonoff/toggle", methods=["POST"])
    def api_sonoff_toggle():
        """Manual relay toggle. Holds automation off for a while afterwards."""
        if not sonoff_controller.configured:
            return jsonify({"error": "grid control is not configured"}), 503
        current = sonoff_controller.current_state(force=True)
        if current not in ("on", "off"):
            return jsonify({"error": "relay unreachable",
                            "detail": sonoff_controller.status().get("error")}), 502
        return jsonify(sonoff_controller.manual(current != "on"))

    @app.route("/api/sonoff/auto", methods=["POST"])
    def api_sonoff_auto():
        body = request.get_json(silent=True) or {}
        try:
            return jsonify(sonoff_controller.set_rule(
                enabled=bool(body.get("enabled", True))))
        except (TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/sonoff/settings", methods=["POST"])
    def api_sonoff_settings():
        """Change the SOC rule thresholds and/or the enable switch."""
        body = request.get_json(silent=True) or {}
        try:
            return jsonify(sonoff_controller.set_rule(
                on_soc=body.get("on_soc"),
                off_soc=body.get("off_soc"),
                enabled=body.get("enabled") if "enabled" in body else None,
            ))
        except (TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/diagnostics")
    def api_diagnostics():
        return jsonify(_current_diagnostics())

    @app.route("/api/config")
    def api_config():
        return jsonify({
            "host": CONFIG["host"],
            "port": CONFIG["port"],
            "slave_id": CONFIG["slave_id"],
            "timeout": CONFIG["timeout"],
            "poll_interval": POLL_INTERVAL,
            "demo_mode": DEMO_MODE,
            "server_host": SERVER_HOST,
            "server_port": SERVER_PORT,
        })

    @app.route("/api/history")
    def api_history():
        """Return recorded rows from the SQLite history database.

        Query params:
          limit : max rows (default 200, max 10000)
          start : UNIX timestamp (optional) — inclusive
          end   : UNIX timestamp (optional) — inclusive
        Returns rows oldest-first when a range is given, newest-first otherwise.
        """
        limit = request.args.get("limit", default=200, type=int)
        limit = max(1, min(limit, 10000))
        start = request.args.get("start", default=None, type=float)
        end = request.args.get("end", default=None, type=float)
        if start is not None and not math.isfinite(start):
            return jsonify({"error": "start must be a finite number"}), 400
        if end is not None and not math.isfinite(end):
            return jsonify({"error": "end must be a finite number"}), 400
        if start is not None and end is not None and start > end:
            return jsonify({"error": "start must be <= end"}), 400

        columns = [
            "pv1_voltage", "pv1_current", "pv2_voltage", "pv2_current",
            "pv_power", "grid_voltage", "grid_frequency",
            "battery_voltage", "battery_current", "battery_power",
            "battery_soc", "battery_soh", "house_load", "backup_load",
        ]

        if start is not None or end is not None:
            # Honour a single bound too, and keep at most `limit` rows
            # (the most recent ones within the window).
            lo = start if start is not None else 0.0
            hi = end if end is not None else 9.9e12
            rows = data_logger.logger.query_range(
                lo, hi, columns=columns, limit=limit
            )
            rows_out = [
                {"ts": r[1], "ts_unix": r[0],
                 **dict(zip(columns, r[2:]))}
                for r in rows
            ]
        else:
            recent = data_logger.logger.query(limit=limit)
            rows_out = [
                {
                    "ts": r[0],
                    "ts_unix": r[1],
                    "pv1_voltage": r[2],
                    "pv1_current": r[3],
                    "pv2_voltage": r[4],
                    "pv2_current": r[5],
                    "pv_power": r[6],
                    "grid_voltage": r[7],
                    "grid_frequency": r[8],
                    "battery_voltage": r[9],
                    "battery_current": r[10],
                    "battery_power": r[11],
                    "battery_soc": r[12],
                    "battery_soh": r[13],
                    "house_load": r[14],
                    "backup_load": r[15],
                }
                for r in recent
            ]

        return jsonify({"count": len(rows_out), "rows": rows_out})

    @app.route("/api/history/meta")
    def api_history_meta():
        """Return metadata about the history database."""
        min_t, max_t = data_logger.logger.min_max_time()
        return jsonify({
            "first_ts": min_t,
            "last_ts": max_t,
            "total_rows": data_logger.logger.count(),
        })

    @app.route("/api/history/buckets")
    def api_history_buckets():
        """Downsampled history for full-range charts.

        Query params:
          buckets : number of time buckets (default 240, max 2000)
          start   : UNIX timestamp (optional) — default = first record
          end     : UNIX timestamp (optional) — default = latest record
        Returns one aggregated row per non-empty bucket, oldest first.
        """
        buckets = request.args.get("buckets", default=240, type=int)
        buckets = max(1, min(buckets, 2000))
        start = request.args.get("start", default=None, type=float)
        end = request.args.get("end", default=None, type=float)
        if start is not None and not math.isfinite(start):
            return jsonify({"error": "start must be a finite number"}), 400
        if end is not None and not math.isfinite(end):
            return jsonify({"error": "end must be a finite number"}), 400
        if start is not None and end is not None and start > end:
            return jsonify({"error": "start must be <= end"}), 400
        rows = _cached_buckets(start, end, buckets)
        return jsonify({"count": len(rows), "rows": rows})

    # Start the background poller and data logger when the app is created.
    modbus_layer.start_poller()
    data_logger.start_logger()
    # Reuse the dashboard's Modbus connection for the cloud sync
    # (the S2-WL-ST logger allows only ONE connection at a time).
    if not DEMO_MODE:
        if CLOUD_SYNC_ENABLED:
            cloud_sync.start_syncer(modbus_layer.reader)
        alerts.start_alerts()
        start_lifetime_worker()
        # Grid-control relay: only in real mode, and only when configured.
        sonoff_controller.set_soc_provider(_sonoff_soc)
        sonoff_controller.start()
        # Website relay commands (Supabase queue -> HA), if Supabase is set up.
        if CLOUD_SYNC_ENABLED:
            relay_cloud_sync.start()

    return app
