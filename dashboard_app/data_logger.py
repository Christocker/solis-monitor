"""
DATA LOGGER (Phase 4 prelude).

Records the normalized inverter snapshot to a local SQLite database
so historical data is available for the History page and analytics.

Design:
  - Uses the SAME normalized snapshot the API serves (normalize.build_snapshot).
  - Runs on a background thread, one row per inverter reading.
  - Writes are batched per poll and committed once, so disk writes are small.
  - Never blocks the Modbus poller or the web server.

Schema: table "readings" — one column per available field, plus a
UNIX timestamp and ISO timestamp.
"""

import os
import sqlite3
import threading
import time

from . import modbus_layer
from . import normalize
from .config import POLL_INTERVAL, GRID_CONNECTED_THRESHOLD_V

# Database file lives next to the app (project root).
DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "solis_history.db")

# Signed battery_power is only trustworthy from this timestamp on (the
# battery-direction fix, commit b1c602e; first correct row 2026-09-20 07:32
# +0800). Grid energy is derived from the power balance, so it is only
# integrated from here to avoid the historically wrong battery signs.
GRID_ENERGY_VALID_FROM = 1789860600.0

# Columns stored for every reading.
# key -> (column_name, converter)
FIELDS = [
    # (snapshot key path, column name)
    ("pv1_voltage", "pv1_voltage"),
    ("pv1_current", "pv1_current"),
    ("pv2_voltage", "pv2_voltage"),
    ("pv2_current", "pv2_current"),
    ("pv_power_total", "pv_power"),
    ("grid_voltage", "grid_voltage"),
    ("grid_frequency", "grid_frequency"),
    ("battery_voltage", "battery_voltage"),
    ("battery_current", "battery_current"),
    ("battery_power", "battery_power"),
    ("battery_soc", "battery_soc"),
    ("battery_soh", "battery_soh"),
    ("house_load", "house_load"),
    ("backup_load", "backup_load"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_unix REAL NOT NULL,
    ts_iso TEXT NOT NULL,
    {columns}
);
CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings(ts_unix);
"""

# Pre-aggregated per-minute rollup. Wide History windows would otherwise scan
# every raw row (~1.8M for a month of 2-second samples); reading ~43k rollup
# rows instead turns a multi-second sweep into a few hundred milliseconds.
# Per column we keep SUM(value) and COUNT(value) so AVG() can be rebuilt
# exactly (NULLs are ignored, exactly like AVG over the raw rows).
ROLLUP_TABLE = "readings_1m"
ROLLUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS readings_1m (
    bucket_ts INTEGER PRIMARY KEY,   -- minute start (unix seconds)
    samples INTEGER NOT NULL,
    ts_first REAL,
    ts_last REAL,
    grid_seconds REAL,               -- grid-connected seconds in the minute
    pv_power_max REAL,
    {columns}
);
"""

# Buckets narrower than this are read from the raw table (rollup resolution).
# Wide windows only: a minute-granular rollup row is assigned to a bucket as a
# whole, so with narrow buckets the shift at a bucket edge would be visible.
# Windows with sub-15-minute buckets are cheap to scan raw anyway (a full day
# over 240 buckets takes ~100 ms).
ROLLUP_MIN_BUCKET = 900.0


def _col_decl(name):
    return f"{name} REAL"


def _rollup_cols():
    out = []
    for _, c in FIELDS:
        out.append(f"{c}_sum REAL")
        out.append(f"{c}_n INTEGER")
    return out


class DataLogger:
    """Background logger writing one row per inverter reading to SQLite."""

    def __init__(self, db_path=DB_PATH, poll_interval=POLL_INTERVAL):
        self.db_path = db_path
        self.poll_interval = poll_interval
        self._stop_event = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._last_row_count = 0
        self._last_read_time = None   # reading already stored

        cols = ", ".join(_col_decl(c) for _, c in FIELDS)
        self._insert_sql = (
            "INSERT INTO readings (ts_unix, ts_iso, "
            + ", ".join(c for _, c in FIELDS)
            + ") VALUES (?, ?, "
            + ", ".join("?" for _ in FIELDS)
            + ")"
        )

        # Recomputes the rollup rows for every minute touched by [start, end).
        # INSERT OR REPLACE makes it idempotent: the current minute is simply
        # rebuilt after each new sample.
        rollup_names = ["bucket_ts", "samples", "ts_first", "ts_last",
                        "grid_seconds", "pv_power_max"]
        rollup_values = [
            "CAST(ts_unix / 60 AS INTEGER) * 60",
            "COUNT(*)",
            "MIN(ts_unix)",
            "MAX(ts_unix)",
            ("(CASE WHEN COUNT(*) > 1 THEN "
             "SUM(CASE WHEN grid_voltage >= 50 THEN 1 ELSE 0 END) * 1.0 "
             "* (MAX(ts_unix) - MIN(ts_unix)) / (COUNT(*) - 1) "
             "ELSE 0 END)"),
            "MAX(pv_power)",
        ]
        for _, c in FIELDS:
            rollup_names += [f"{c}_sum", f"{c}_n"]
            rollup_values += [f"SUM({c})", f"COUNT({c})"]
        self._rollup_sql = (
            f"INSERT OR REPLACE INTO {ROLLUP_TABLE} ("
            + ", ".join(rollup_names) + ") SELECT "
            + ", ".join(rollup_values)
            + " FROM readings WHERE ts_unix >= ? AND ts_unix < ?"
            + " GROUP BY CAST(ts_unix / 60 AS INTEGER)"
        )
        self._rollup_warned = False

    # ------------------------------------------------------------------
    def _connect(self):
        # Schema is created once in _init_db(); don't re-run DDL on every
        # 2-second insert. WAL keeps reads from blocking the writer.
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_db(self):
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            conn.executescript(SCHEMA.format(columns=cols_schema()))
            conn.executescript(
                ROLLUP_SCHEMA.format(columns=",\n    ".join(_rollup_cols()))
            )
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.commit()
        finally:
            conn.close()

    # -- 1-minute rollup maintenance -----------------------------------
    def _rollup_refresh(self, conn, start_ts, end_ts):
        """Rebuild rollup rows covering [start_ts, end_ts)."""
        conn.execute(self._rollup_sql, (float(start_ts), float(end_ts)))

    def _rollup_minute(self, conn, ts_unix):
        """Rebuild the rollup row for the minute containing `ts_unix`."""
        minute = int(ts_unix // 60) * 60
        self._rollup_refresh(conn, minute, minute + 60)

    def _backfill_rollup(self, chunk_seconds=86400.0):
        """Bring the rollup table up to date with the raw table.

        Runs once at startup and only covers the range after the newest
        existing rollup minute, so a restart costs a fraction of a second in
        steady state (a from-scratch build takes a couple of seconds for the
        current archive and happens in day-sized commits).
        """
        conn = self._connect()
        try:
            lo, hi = self.min_max_time()
            if lo is None:
                return
            have = conn.execute(
                f"SELECT bucket_ts FROM {ROLLUP_TABLE} "
                "ORDER BY bucket_ts DESC LIMIT 1"
            ).fetchone()
            start = (float(have[0]) if have is not None
                     else float(int(lo // 60) * 60))
            end = float(hi) + 1.0
            while start < end:
                stop = min(start + chunk_seconds, end)
                self._rollup_refresh(conn, start, stop)
                conn.commit()
                start = stop
        except Exception as exc:
            print(f"[data_logger] rollup backfill failed: {exc}")
        finally:
            conn.close()

    def _insert(self, conn, row):
        conn.execute(self._insert_sql, row)

    # ------------------------------------------------------------------
    def _record_cycle(self):
        """Build one row from the current snapshot and store it."""
        raw, errors, now = modbus_layer.reader.get_timed_snapshot()
        if now is None or now == self._last_read_time:
            return                      # nothing new since the last row
        identification = modbus_layer.reader.get_identification()
        snapshot = normalize.build_snapshot(raw, errors, identification)

        ts_iso = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))

        row = [now, ts_iso]
        for snap_key, _col in FIELDS:
            # snap_key is a top-level snapshot field name
            # e.g. pv1_voltage lives under snapshot["solar"]
            row.append(_extract(snapshot, snap_key))

        # Inverter offline -> every field is NULL. Don't fill the database
        # (or the history charts) with useless rows.
        if all(v is None for v in row[2:]):
            return

        conn = self._connect()
        try:
            self._insert(conn, row)
            # Keep the rollup in lock-step with the raw row so wide History
            # windows never have to fall back to scanning the raw table.
            try:
                self._rollup_minute(conn, now)
            except Exception as exc:
                if not self._rollup_warned:
                    self._rollup_warned = True
                    print(f"[data_logger] rollup update failed: {exc}")
            conn.commit()
            self._last_read_time = now
            with self._lock:
                self._last_row_count += 1
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    def _poll_loop(self):
        while not self._stop_event.wait(self.poll_interval):
            try:
                self._record_cycle()
            except Exception as exc:
                print(f"[data_logger] write failed: {exc}")

    def start(self):
        self._init_db()
        # Build/catch up the rollup before the API can serve History requests
        # (a from-scratch build is a couple of seconds for the current archive;
        # afterwards it only covers the minutes logged while we were down).
        self._backfill_rollup()
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._poll_loop, daemon=True, name="data-logger"
        )
        self._thread.start()

    def stop(self):
        self._stop_event.set()

    # ------------------------------------------------------------------
    def row_count(self):
        with self._lock:
            return self._last_row_count

    def query(self, limit=100):
        """Return the most recent rows (for debugging/preview), newest first.

        Row layout: ts_iso, ts_unix, then one value per FIELDS column (in order).
        """
        cols = ", ".join(c for _, c in FIELDS)
        conn = self._connect()
        try:
            cur = conn.execute(
                f"SELECT ts_iso, ts_unix, {cols} FROM readings ORDER BY id DESC LIMIT ?",
                (limit,),
            )
            rows = cur.fetchall()
        finally:
            conn.close()
        return rows

    def query_range(self, start_unix, end_unix, columns=None, limit=None):
        """Return rows within a UNIX time window, oldest first.

        columns: optional list of column names (from FIELDS). Default = all.
        limit:   optional cap; keeps the most recent `limit` rows in the window.
        """
        cols = columns or [c for _, c in FIELDS]
        col_sql = ", ".join(cols)
        conn = self._connect()
        try:
            if limit:
                cur = conn.execute(
                    f"SELECT ts_unix, ts_iso, {col_sql} FROM readings "
                    "WHERE ts_unix >= ? AND ts_unix <= ? "
                    "ORDER BY ts_unix DESC LIMIT ?",
                    (start_unix, end_unix, int(limit)),
                )
                rows = cur.fetchall()
                rows.reverse()
            else:
                cur = conn.execute(
                    f"SELECT ts_unix, ts_iso, {col_sql} FROM readings "
                    "WHERE ts_unix >= ? AND ts_unix <= ? ORDER BY ts_unix ASC",
                    (start_unix, end_unix),
                )
                rows = cur.fetchall()
        finally:
            conn.close()
        return rows

    def energy_summary(self, start_unix, end_unix, max_gap=300.0):
        """Integrate power over time to get energy (kWh) for a time range.

        Returns a dict:
            solar, consumption, battery_charge, battery_discharge (kWh)
            grid_import, grid_export (kWh, derived from the power balance)
            samples, intervals
        Consumption is house_load + backup_load. Grid energy is only integrated
        from GRID_ENERGY_VALID_FROM, where the battery sign is trustworthy.
        Intervals longer than `max_gap` seconds are skipped so missing data
        never fabricates energy.
        """
        conn = self._connect()
        solar = consumption = charge = discharge = 0.0
        grid_import = grid_export = 0.0
        prev = None
        intervals = 0
        samples = 0
        try:
            cur = conn.execute(
                "SELECT ts_unix, pv_power, battery_power, house_load, "
                "backup_load, grid_voltage "
                "FROM readings WHERE ts_unix >= ? AND ts_unix <= ? "
                "ORDER BY ts_unix ASC",
                (start_unix, end_unix),
            )
            # Stream the cursor (do not fetchall): history can be millions of
            # rows and materialising it all spikes memory.
            for ts, pv, batt, house, backup, gv in cur:
                samples += 1
                load = None
                if house is not None or backup is not None:
                    load = (house or 0.0) + (backup or 0.0)
                if prev is not None:
                    dt = ts - prev[0]
                    if 0 < dt <= max_gap:
                        used = False
                        if prev[1] is not None and pv is not None:
                            solar += (prev[1] + pv) / 2.0 * dt
                            used = True
                        # Battery charge/discharge split is only trustworthy
                        # from GRID_ENERGY_VALID_FROM (the direction-register
                        # fix); before that the magnitude sign was wrong.
                        if (ts >= GRID_ENERGY_VALID_FROM
                                and prev[0] >= GRID_ENERGY_VALID_FROM
                                and prev[2] is not None and batt is not None):
                            e = (prev[2] + batt) / 2.0 * dt
                            if e > 0:
                                discharge += e
                            else:
                                charge += -e
                            used = True
                        if prev[3] is not None and load is not None:
                            consumption += (prev[3] + load) / 2.0 * dt
                            used = True
                        # Derived grid import/export (both endpoints must be
                        # post-fix and grid-connected).
                        if (ts >= GRID_ENERGY_VALID_FROM
                                and prev[0] >= GRID_ENERGY_VALID_FROM
                                and gv is not None and prev[4] is not None
                                and gv >= GRID_CONNECTED_THRESHOLD_V
                                and prev[4] >= GRID_CONNECTED_THRESHOLD_V
                                and prev[1] is not None and pv is not None
                                and prev[2] is not None and batt is not None
                                and prev[3] is not None and load is not None):
                            g_prev = prev[3] - prev[1] - prev[2]
                            g_now = load - pv - batt
                            e = (g_prev + g_now) / 2.0 * dt
                            if e >= 0:
                                grid_import += e
                            else:
                                grid_export += -e
                            used = True
                        if used:
                            intervals += 1
                prev = (ts, pv, batt, load, gv)
        finally:
            conn.close()

        kwh = 3_600_000.0
        return {
            "solar": solar / kwh,
            "consumption": consumption / kwh,
            "battery_charge": charge / kwh,
            "battery_discharge": discharge / kwh,
            "grid_import": grid_import / kwh,
            "grid_export": grid_export / kwh,
            "samples": samples,
            "intervals": intervals,
        }

    def query_buckets(self, start_unix=None, end_unix=None, buckets=240):
        """Aggregate readings into `buckets` time buckets, oldest first.

        Returns one dict per non-empty bucket with averaged columns (the
        same column names as the raw rows) plus:
            bucket_ts    : timestamp of the first sample in the bucket
            ts_unix      : alias of bucket_ts (so the charts can reuse rows)
            samples      : number of raw rows in the bucket
            bucket_width : nominal width of the bucket in seconds
            grid_seconds : grid-connected seconds actually covered by the
                           samples in this bucket (fraction x coverage)
            pv_power_max : peak PV power within the bucket

        If start/end are omitted the full recorded range is used, so the
        History page can show everything from the first record to now.
        """
        buckets = max(1, int(buckets))
        conn = self._connect()
        try:
            if start_unix is None or end_unix is None:
                # ORDER BY + LIMIT lets SQLite use the ts index for both ends;
                # MIN() and MAX() together force a full scan of the index.
                lo = conn.execute(
                    "SELECT ts_unix FROM readings ORDER BY ts_unix ASC LIMIT 1"
                ).fetchone()
                hi = conn.execute(
                    "SELECT ts_unix FROM readings ORDER BY ts_unix DESC LIMIT 1"
                ).fetchone()
                if not lo or not hi:
                    return []
                if start_unix is None:
                    start_unix = lo[0]
                if end_unix is None:
                    end_unix = hi[0]

            span = float(end_unix) - float(start_unix)
            if span <= 0:
                span = 1.0
            width = span / buckets

            if width >= ROLLUP_MIN_BUCKET and self._rollup_ready(
                    conn, start_unix, end_unix):
                rows = self._buckets_from_rollup(
                    conn, start_unix, end_unix, buckets, width)
            else:
                rows = self._buckets_from_raw(
                    conn, start_unix, end_unix, buckets, width)
            return rows
        finally:
            conn.close()

    def _rollup_ready(self, conn, start_unix, end_unix):
        """True when the rollup table covers the parts of the window that
        actually contain samples (so it can replace a raw scan)."""
        try:
            r_lo = conn.execute(
                f"SELECT bucket_ts FROM {ROLLUP_TABLE} "
                "ORDER BY bucket_ts ASC LIMIT 1"
            ).fetchone()
            r_hi = conn.execute(
                f"SELECT bucket_ts FROM {ROLLUP_TABLE} "
                "ORDER BY bucket_ts DESC LIMIT 1"
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        if not r_lo or not r_hi:
            return False
        # ORDER BY + LIMIT keeps these O(log n); MIN() and MAX() together make
        # SQLite scan the whole table.
        lo = conn.execute(
            "SELECT ts_unix FROM readings ORDER BY ts_unix ASC LIMIT 1"
        ).fetchone()
        hi = conn.execute(
            "SELECT ts_unix FROM readings ORDER BY ts_unix DESC LIMIT 1"
        ).fetchone()
        if not lo or not hi:
            return False
        # A minute of slack absorbs the partial minute at either edge.
        want_lo = max(float(start_unix), float(lo[0]))
        want_hi = min(float(end_unix), float(hi[0]))
        if want_hi <= want_lo:
            return True
        return r_lo[0] <= want_lo + 60.0 and r_hi[0] >= want_hi - 180.0

    def _buckets_from_rollup(self, conn, start_unix, end_unix, buckets, width):
        cols = [c for _, c in FIELDS]
        avg_cols = ", ".join(
            f"SUM({c}_sum) / NULLIF(SUM({c}_n), 0) AS {c}" for c in cols
        )
        # Whole minutes only: the first/last minute of the window is included
        # in full (at most 59 extra seconds at each edge).
        r_start = float(int(float(start_unix) // 60) * 60)
        r_end = float(int(float(end_unix) // 60) * 60)
        sql = (
            "SELECT MIN(r.ts_first) AS bucket_ts, "
            "SUM(r.samples) AS samples, "
            "SUM(r.grid_seconds) AS grid_seconds, "
            "? AS bucket_width, "
            f"{avg_cols}, MAX(r.pv_power_max) AS pv_power_max "
            f"FROM {ROLLUP_TABLE} r "
            "WHERE r.bucket_ts >= ? AND r.bucket_ts <= ? "
            # A rollup row covers a whole minute, so assign it by the minute's
            # midpoint: that halves the worst-case bucket-edge shift.
            "GROUP BY MIN(CAST((r.bucket_ts + 30 - ?) / ? AS INTEGER), ?) "
            "ORDER BY 1"
        )
        cur = conn.execute(
            sql, (width, r_start, r_end, float(start_unix), width, buckets - 1)
        )
        names = ["bucket_ts", "samples", "grid_seconds", "bucket_width",
                 *cols, "pv_power_max"]
        rows = []
        for r in cur.fetchall():
            row = dict(zip(names, r))
            row["ts_unix"] = row["bucket_ts"]
            rows.append(row)
        return rows

    def _buckets_from_raw(self, conn, start_unix, end_unix, buckets, width):
        cols = [c for _, c in FIELDS]
        avg_cols = ", ".join(f"AVG({c}) AS {c}" for c in cols)
        # grid_seconds = connected fraction x the time actually covered by
        # the bucket's samples (span + one sample interval), so short or
        # partial buckets are not credited a full nominal width.
        coverage = (
            "(MAX(ts_unix) - MIN(ts_unix)) * "
            "(CASE WHEN COUNT(*) > 1 THEN COUNT(*) * 1.0 / (COUNT(*) - 1) "
            "ELSE 0 END)"
        )
        sql = (
            "SELECT MIN(ts_unix) AS bucket_ts, "
            "COUNT(*) AS samples, "
            f"AVG(CASE WHEN grid_voltage >= 50 THEN 1.0 ELSE 0.0 END) * {coverage} "
            "AS grid_seconds, "
            "? AS bucket_width, "
            f"{avg_cols}, MAX(pv_power) AS pv_power_max "
            "FROM readings "
            "WHERE ts_unix >= ? AND ts_unix <= ? "
            "GROUP BY MIN(CAST((ts_unix - ?) / ? AS INTEGER), ?) "
            "ORDER BY bucket_ts"
        )
        cur = conn.execute(
            sql, (width, start_unix, end_unix, start_unix, width, buckets - 1)
        )
        names = ["bucket_ts", "samples", "grid_seconds", "bucket_width",
                 *cols, "pv_power_max"]
        rows = []
        for r in cur.fetchall():
            row = dict(zip(names, r))
            row["ts_unix"] = row["bucket_ts"]
            rows.append(row)
        return rows

    def estimate_battery_capacity(self, max_gap=120.0, step_soc=2.0):
        """Estimate the battery pack capacity (kWh) from recorded history.

        The inverter reports SOC (%) and signed battery power (W), so the pack
        size can be measured: accumulate the energy moved between SOC steps and
        divide by the SOC change (no pack size needs to be known in advance).
        Only post-fix data is used (the battery sign is trustworthy there).

        Returns {"capacity_kwh", "samples", "soc_min", "soc_max"} or None when
        there is not enough trustworthy data. The estimate is the median of the
        per-segment ratios with an IQR outlier trim, so a few bad segments
        cannot skew it.
        """
        import statistics
        conn = self._connect()
        ratios = []
        seg_soc = None
        seg_ts = 0.0
        seg_ws = 0.0
        prev = None
        soc_min, soc_max = None, None
        try:
            cur = conn.execute(
                "SELECT ts_unix, battery_soc, battery_power FROM readings "
                "WHERE ts_unix >= ? AND battery_soc IS NOT NULL "
                "AND battery_power IS NOT NULL ORDER BY ts_unix ASC",
                (GRID_ENERGY_VALID_FROM,),
            )
            for ts, soc, power in cur:
                soc_min = soc if soc_min is None else min(soc_min, soc)
                soc_max = soc if soc_max is None else max(soc_max, soc)
                if seg_soc is None:
                    seg_soc, seg_ts, seg_ws = soc, ts, 0.0
                    prev = (ts, power)
                    continue
                dt = ts - prev[0]
                if dt <= 0 or dt > max_gap or (ts - seg_ts) > 12 * 3600:
                    # real data gap or an over-long segment: restart cleanly
                    seg_soc, seg_ts, seg_ws = soc, ts, 0.0
                    prev = (ts, power)
                    continue
                seg_ws += (prev[1] + power) / 2.0 * dt      # watt-seconds
                dsoc = soc - seg_soc
                if abs(dsoc) >= step_soc:
                    energy_wh = abs(seg_ws) / 3600.0
                    ratios.append(energy_wh / (abs(dsoc) / 100.0) / 1000.0)
                    seg_soc, seg_ts, seg_ws = soc, ts, 0.0
                prev = (ts, power)
        finally:
            conn.close()

        if len(ratios) < 5:
            return None
        ratios.sort()
        n = len(ratios)
        q1, q3 = ratios[n // 4], ratios[(3 * n) // 4]
        iqr = q3 - q1
        trimmed = [r for r in ratios if q1 - 1.5 * iqr <= r <= q3 + 1.5 * iqr] or ratios
        return {
            "capacity_kwh": round(statistics.median(trimmed), 3),
            "samples": len(ratios),
            "soc_min": soc_min,
            "soc_max": soc_max,
        }

    def min_max_time(self):
        """Return (first_ts, last_ts) recorded in the database, or None."""
        conn = self._connect()
        try:
            # Two indexed lookups; MIN()+MAX() in one query scans the index.
            lo = conn.execute(
                "SELECT ts_unix FROM readings ORDER BY ts_unix ASC LIMIT 1"
            ).fetchone()
            hi = conn.execute(
                "SELECT ts_unix FROM readings ORDER BY ts_unix DESC LIMIT 1"
            ).fetchone()
            if not lo or not hi:
                return (None, None)
            return (lo[0], hi[0])
        finally:
            conn.close()

    def count(self):
        """Return total number of rows."""
        conn = self._connect()
        try:
            cur = conn.execute("SELECT COUNT(*) FROM readings")
            return cur.fetchone()[0]
        finally:
            conn.close()


def _extract(snapshot, field_name):
    """Extract a scalar value from the snapshot for a given field key.

    FIELDS uses short keys that map to nested snapshot locations.
    """
    # Map short key -> (category, key)
    cat_map = {
        "pv1_voltage": ("solar", "pv1_voltage"),
        "pv1_current": ("solar", "pv1_current"),
        "pv2_voltage": ("solar", "pv2_voltage"),
        "pv2_current": ("solar", "pv2_current"),
        "pv_power_total": ("solar", "power"),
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
    if field_name not in cat_map:
        return None
    cat, key = cat_map[field_name]
    field = snapshot.get(cat, {}).get(key)
    if field is None:
        return None
    if field.get("state") != "available":
        return None
    return field.get("value")


def cols_schema():
    return ", ".join(_col_decl(c) for _, c in FIELDS)


# Shared logger instance.
logger = DataLogger()


# Battery capacity (kWh) is measured from history (or set by BATTERY_CAPACITY_KWH)
# and cached here because the scan touches every stored row (~3 s).
_CAPACITY_CACHE = {"t": 0.0, "info": None}
_CAPACITY_TTL = 1800.0


def battery_capacity_info():
    """Return cached {"capacity_kwh", "source", ...} or None if unknown.

    A configured BATTERY_CAPACITY_KWH wins; otherwise the pack is measured from
    the recorded charge/discharge history. The scan is cached ~30 min.
    """
    from .config import BATTERY_CAPACITY_KWH
    if BATTERY_CAPACITY_KWH:
        return {"capacity_kwh": round(float(BATTERY_CAPACITY_KWH), 3),
                "source": "configured"}
    now = time.time()
    cached = _CAPACITY_CACHE
    if cached["info"] is not None and now - cached["t"] < _CAPACITY_TTL:
        return cached["info"]
    try:
        info = logger.estimate_battery_capacity()
    except Exception:
        info = None
    if info:
        info = {**info, "source": "measured"}
        cached["info"] = info
        cached["t"] = now
    return info


def peek_battery_capacity():
    """The already measured (or configured) capacity, without a scan."""
    from .config import BATTERY_CAPACITY_KWH
    if BATTERY_CAPACITY_KWH:
        return battery_capacity_info()
    return _CAPACITY_CACHE["info"]


def start_logger():
    """Start the shared data logger (idempotent)."""
    from .config import DEMO_MODE
    if DEMO_MODE:
        return
    logger.start()
