"""
Solar forecast and battery simulation for the Ask page.

All numbers come from here, never from the AI:
  - expected sunshine from Open-Meteo (only the configured location is sent),
  - turned into watts with this system's own recorded history,
  - the house's usual load for each hour of the day,
  - stepped forward to see what the battery does.
"""

import logging
import threading
import time

import requests

from .config import (
    BATTERY_RESERVE_SOC, INVERTER_EFFICIENCY, INVERTER_MAX_W,
    WEATHER_LAT, WEATHER_LON,
)

log = logging.getLogger(__name__)

HISTORY_DAYS = 14
STEP_S = 600
HORIZON_S = 48 * 3600
CHARGE_EFFICIENCY = 0.97
FULL_SOC = 99.5
SPARE_SOC = 20            # "spare" power never takes the battery below this
_WEATHER_TTL = 1800.0
_WEATHER_RETRY = 120.0
_WEATHER_MAX_AGE = 6 * 3600.0
_URL = "https://api.open-meteo.com/v1/forecast"

_lock = threading.Lock()
_weather = {"tried": 0.0, "t": 0.0, "hours": None}


def _hour(ts):
    return time.localtime(ts).tm_hour


def weather(now=None):
    """{hour_start: {"sun", "cloud", "rain", "temp"}} or None when unavailable."""
    if WEATHER_LAT is None or WEATHER_LON is None:
        return None
    now = time.time() if now is None else now
    with _lock:
        fresh = now - _weather["t"] < _WEATHER_TTL
        if not fresh and now - _weather["tried"] >= _WEATHER_RETRY:
            _weather["tried"] = now
            try:
                res = requests.get(_URL, timeout=8, allow_redirects=False, params={
                    "latitude": WEATHER_LAT, "longitude": WEATHER_LON,
                    "hourly": "shortwave_radiation,cloud_cover,"
                              "precipitation_probability,temperature_2m",
                    "past_days": HISTORY_DAYS, "forecast_days": 4,
                    "timeformat": "unixtime",
                })
                res.raise_for_status()
                _weather["hours"] = _parse_weather(res.json()["hourly"])
                _weather["t"] = now
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                log.warning("weather forecast failed: %s", type(exc).__name__)
        return _weather["hours"] if now - _weather["t"] < _WEATHER_MAX_AGE else None


def _parse_weather(h):
    """Sunshine and rain are given for the hour BEFORE each timestamp."""
    at = {int(t): i for i, t in enumerate(h["time"])}
    out = {}
    for t, i in at.items():
        nxt = at.get(t + 3600)
        if nxt is None or h["shortwave_radiation"][nxt] is None:
            continue
        out[t] = {"sun": float(h["shortwave_radiation"][nxt]),
                  "cloud": h["cloud_cover"][i],
                  "rain": h["precipitation_probability"][nxt],
                  "temp": h["temperature_2m"][i]}
    return out


def hourly_history(logger, now):
    """[(hour_start, solar W, house W, highest SOC)] for the last two weeks."""
    conn = logger._connect()
    try:
        rows = conn.execute(
            "SELECT bucket_ts/3600*3600 AS h, 1.0*SUM(pv_power_sum)/SUM(pv_power_n), "
            "1.0*SUM(house_load_sum)/SUM(house_load_n), "
            "1.0*SUM(backup_load_sum)/SUM(backup_load_n), "
            "MAX(1.0*battery_soc_sum/battery_soc_n), COUNT(*) "
            "FROM readings_1m WHERE bucket_ts >= ? GROUP BY h ORDER BY h",
            (int(now) - HISTORY_DAYS * 86400,)).fetchall()
    finally:
        conn.close()
    return [(h, pv, (house or 0.0) + (backup or 0.0), soc)
            for h, pv, house, backup, soc, n in rows
            if n >= 30 and pv is not None and (house is not None or backup is not None)]


def _solar_per_sun(history, wx):
    """Watts per W/m2 for each hour of the day, learned from past sunshine.

    Hours with a nearly full battery are left out: the inverter throttles the
    panels then, so they would look weaker than they are.
    """
    by_hour = {}
    for h, pv, _load, soc in history:
        sun = (wx.get(h) or {}).get("sun")
        if sun and sun > 5 and soc is not None and soc < 95:
            by_hour.setdefault(_hour(h), []).append((pv, sun))
    pairs = [p for v in by_hour.values() for p in v]
    if len(pairs) < 10:
        return None
    ratio = lambda v: sum(p for p, _ in v) / sum(s for _, s in v)
    overall = ratio(pairs)
    return lambda hr: ratio(by_hour[hr]) if len(by_hour.get(hr, ())) >= 3 else overall


class Outlook:
    """Expected solar and house load from now on, plus the battery's state."""

    def __init__(self, logger, soc, capacity_kwh, load_w, floor_soc, now=None, solar_w=None):
        self.now = time.time() if now is None else now
        self.soc = float(soc)
        self.capacity = float(capacity_kwh)
        self.load_now = load_w
        self.floor = max(BATTERY_RESERVE_SOC, floor_soc or 0)
        history = hourly_history(logger, self.now)
        by_hour = {}
        for h, pv, load, _soc in history:
            by_hour.setdefault(_hour(h), []).append((pv, load))
        mean = lambda hr, i, default: (
            sum(r[i] for r in by_hour[hr]) / len(by_hour[hr]) if hr in by_hour else default)
        self.usual_load = {hr: mean(hr, 1, load_w or 0.0) for hr in range(24)}
        usual_solar = {hr: mean(hr, 0, 0.0) for hr in range(24)}
        wx = weather(self.now)
        rate = _solar_per_sun(history, wx) if wx else None
        self.uses_weather = rate is not None
        self.hours = []
        start = int(self.now // 3600) * 3600
        for t in range(start, start + HORIZON_S + 7200, 3600):
            hr, w = _hour(t), (wx or {}).get(t) or {}
            solar = rate(hr) * w["sun"] if rate and "sun" in w else usual_solar[hr]
            self.hours.append({"t": t, "solar": min(solar, INVERTER_MAX_W),
                               "load": self.usual_load[hr], "cloud": w.get("cloud"),
                               "rain": w.get("rain"), "temp": w.get("temp")})
        if load_w is not None:
            self.hours[0]["load"] = load_w      # what is on right now
        if solar_w is not None:
            self.hours[0]["solar"] = min(max(0.0, solar_w), INVERTER_MAX_W)

    def _at(self, ts):
        return self.hours[min(len(self.hours) - 1, int((ts - self.hours[0]["t"]) // 3600))]

    def simulate(self, extras=(), until=None):
        """Step the battery forward. extras: [(watts, start_ts, end_ts)].

        Returns empty_at (None if it never runs down), lowest SOC and when,
        the highest total load, `soc_at(ts)`, and the whole track.
        """
        end = min(until or self.now + HORIZON_S, self.now + HORIZON_S)
        ts, soc = self.now, self.soc
        track, peak, empty = [(ts, soc)], 0.0, ts if soc <= self.floor else None
        while ts < end:
            step = min(STEP_S, end - ts)
            h = self._at(ts)
            load = h["load"] + sum(
                w * max(0.0, min(b, ts + step) - max(a, ts)) / step for w, a, b in extras)
            peak = max(peak, load)
            net = h["solar"] - load / INVERTER_EFFICIENCY
            if net > 0:
                net *= CHARGE_EFFICIENCY
            soc = min(100.0, soc + net * step / 3_600_000 / self.capacity * 100)
            ts += step
            if empty is None and soc <= self.floor:
                empty = ts
            soc = max(self.floor, soc) if empty else soc
            track.append((ts, soc))
        low_ts, low = min(track, key=lambda p: p[1])
        return {"empty_at": empty, "lowest": low, "lowest_at": low_ts, "peak_w": peak, "track": track,
                "soc_at": lambda x: min(track, key=lambda p: abs(p[0] - x))[1]}

    def charge_peaks(self, run):
        """[(day, SOC, when)] for today and tomorrow: when the battery is first
        full, or its highest level on a day it doesn't get there."""
        lt, out = time.localtime(self.now), []
        midnight = [time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + d, 0, 0, 0, 0, 0, -1))
                    for d in range(3)]
        for day, a, b in zip(("today", "tomorrow"), midnight, midnight[1:]):
            points = [(ts, soc) for ts, soc in run["track"] if a <= ts < b]
            if points:
                ts, soc = next((p for p in points if p[1] >= FULL_SOC),
                               max(points, key=lambda p: p[1]))
                out.append((day, soc, ts))
        return out

    def battery_only_hours(self, extra_w=0.0):
        """No sun at all: the same sum the dashboard shows."""
        load = (self.load_now if self.load_now is not None
                else self.hours[0]["load"]) + extra_w
        if load <= 0:
            return None
        return (self.capacity * max(0.0, self.soc - self.floor) / 100
                * INVERTER_EFFICIENCY / (load / 1000))

    def spare(self, start, end):
        """Most extra watts from start to end that keeps SPARE_SOC until the
        sun is back the next morning."""
        lt = time.localtime(end)
        morning = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + (lt.tm_hour >= 8),
                               8, 0, 0, 0, 0, -1))
        busiest = max(self._at(t)["load"] for t in range(int(start), int(end), 1800))
        lo, hi = 0, max(0, int((INVERTER_MAX_W - busiest) // 50))
        ok = lambda w: self.simulate([(w * 50, start, end)], morning)["lowest"] >= SPARE_SOC
        if not ok(0):
            return 0
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if ok(mid) else (lo, mid - 1)
        return lo * 50

    def windows(self):
        """Spare power for the useful parts of today and tomorrow."""
        lt = time.localtime(self.now)
        at = lambda day, hr: time.mktime(
            (lt.tm_year, lt.tm_mon, lt.tm_mday + day, hr, 0, 0, 0, 0, -1))
        out = []
        for name, a, b in (("today in the sun", at(0, 9), at(0, 15)),
                           ("tonight", at(0, 20), at(1, 6)),
                           ("tomorrow in the sun", at(1, 9), at(1, 15))):
            a = max(a, self.now)
            if b - a >= 1800:
                out.append({"name": name, "start": a, "end": b, "spare_w": self.spare(a, b)})
        return out
