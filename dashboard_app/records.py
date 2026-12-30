"""
Recorded history for the Ask page: totals, averages and best days.

Everything is added up here from the 1-minute table; the AI only picks the
period and explains the result. Days are the laptop's local days.
"""

import time
from datetime import date, datetime, timedelta

from .config import GRID_CONNECTED_THRESHOLD_V
from .data_logger import GRID_ENERGY_VALID_FROM
from .forecast import FULL_SOC

MAX_LINES = 31
GROUPS = ("total", "day", "week", "month", "hour")

# One row per recorded hour. Each minute's average watts / 60000 is its kWh.
_HOURS_SQL = f"""
WITH m AS (
  SELECT bucket_ts AS ts, grid_seconds,
         1.0*pv_power_sum/NULLIF(pv_power_n, 0) AS pv,
         1.0*battery_power_sum/NULLIF(battery_power_n, 0) AS batt,
         1.0*battery_soc_sum/NULLIF(battery_soc_n, 0) AS soc,
         1.0*grid_voltage_sum/NULLIF(grid_voltage_n, 0) AS gv,
         CASE WHEN COALESCE(house_load_n, 0) + COALESCE(backup_load_n, 0) > 0 THEN
           COALESCE(1.0*house_load_sum/NULLIF(house_load_n, 0), 0)
           + COALESCE(1.0*backup_load_sum/NULLIF(backup_load_n, 0), 0) END AS used
  FROM readings_1m WHERE bucket_ts >= ? AND bucket_ts < ?)
SELECT strftime('%Y-%m-%d %H', ts, 'unixepoch', 'localtime') AS hour, COUNT(*),
  SUM(pv)/60000, SUM(used)/60000,
  SUM(CASE WHEN ts >= {GRID_ENERGY_VALID_FROM} AND batt < 0 THEN -batt END)/60000,
  SUM(CASE WHEN ts >= {GRID_ENERGY_VALID_FROM} AND batt > 0 THEN batt END)/60000,
  SUM(CASE WHEN ts >= {GRID_ENERGY_VALID_FROM} AND gv >= {GRID_CONNECTED_THRESHOLD_V}
           THEN MAX(0, used - pv - batt) END)/60000,
  SUM(grid_seconds)/3600, MIN(soc), MAX(soc), MAX(used), MAX(pv),
  MIN(CASE WHEN soc >= {FULL_SOC} THEN ts END)
FROM m GROUP BY hour ORDER BY hour"""


def _midnight(d):
    return time.mktime((d.year, d.month, d.day, 0, 0, 0, 0, 0, -1))


def _hour_name(hr):
    return time.strftime("%I %p", (2000, 1, 1, hr % 24, 0, 0, 0, 1, 0)).lstrip("0")


def _day_name(d, year=False):
    return d.strftime("%a %d %b" + (" %Y" if year else ""))


def _least(values):
    return min((v for v in values if v is not None), default=None)


def _most(values):
    return max((v for v in values if v is not None), default=None)


class Hour:
    __slots__ = ("day", "hr", "minutes", "solar", "used", "charged", "discharged",
                 "grid", "grid_hours", "soc_min", "soc_max", "peak_w", "peak_solar_w", "full_ts")

    def __init__(self, row):
        when = datetime.strptime(row[0], "%Y-%m-%d %H")
        self.day, self.hr, self.minutes = when.date(), when.hour, row[1]
        (self.solar, self.used, self.charged, self.discharged, self.grid,
         self.grid_hours) = (v or 0.0 for v in row[2:8])
        (self.soc_min, self.soc_max, self.peak_w, self.peak_solar_w, self.full_ts) = row[8:]


class Period:
    """Some recorded hours added together."""

    def __init__(self, hours):
        self.hours = hours
        for name in ("solar", "used", "charged", "discharged", "grid", "grid_hours", "minutes"):
            setattr(self, name, sum(getattr(h, name) for h in hours))
        self.soc_min = _least(h.soc_min for h in hours)
        self.soc_max = _most(h.soc_max for h in hours)
        self.full_ts = _least(h.full_ts for h in hours)

    def line(self):
        text = f"solar {self.solar:.1f} kWh, house {self.used:.1f} kWh"
        if self.soc_min is not None:
            text += f", battery {self.soc_min:.0f}-{self.soc_max:.0f}%"
        if self.grid_hours >= 0.1:
            text += f", grid on {self.grid_hours:.1f} h"
        return text


class Records:
    def __init__(self, logger, now=None):
        self.logger = logger
        self.now = time.time() if now is None else now
        self.today = date.fromtimestamp(self.now)
        self.first = None
        conn = logger._connect()
        try:
            row = conn.execute("SELECT MIN(bucket_ts) FROM readings_1m").fetchone()
        finally:
            conn.close()
        if row and row[0] is not None:
            self.first = date.fromtimestamp(row[0])

    def _hours(self, first, last):
        conn = self.logger._connect()
        try:
            return [Hour(r) for r in conn.execute(
                _HOURS_SQL, (_midnight(first), _midnight(last + timedelta(days=1))))]
        finally:
            conn.close()

    @staticmethod
    def _by(hours, key):
        groups = {}
        for h in hours:
            groups.setdefault(key(h), []).append(h)
        return {k: Period(v) for k, v in groups.items()}

    def _complete(self, days, hours_wanted=24):
        """Finished days with nearly everything recorded: fair to compare."""
        return {d: p for d, p in days.items()
                if d < self.today and p.minutes >= hours_wanted * 60 * 0.9}

    def summary(self):
        """Short lines the AI always sees."""
        if self.first is None:
            return ["- nothing recorded yet"]
        month = self.today.replace(day=1)
        last_month = (month - timedelta(days=1)).replace(day=1)
        start = min(last_month, self.today - timedelta(days=7))
        days = self._by(self._hours(max(self.first, start), self.today), lambda h: h.day)
        monday = self.today - timedelta(days=self.today.weekday())
        out = [f"- Recorded since {_day_name(self.first, True)}",
               f"- Dates to look up: this week {monday} to {self.today}, last week "
               f"{monday - timedelta(days=7)} to {monday - timedelta(days=1)}, "
               f"past 7 days {self.today - timedelta(days=7)} to {self.today - timedelta(days=1)}"]
        for name, a, b in (("Last month", last_month, month - timedelta(days=1)),
                           ("This month so far", month, self.today)):
            part = {d: p for d, p in days.items() if a <= d <= b}
            full = self._complete(part)
            if part and full:
                out.append(f"- {name} ({a.strftime('%B')}): solar {sum(p.solar for p in part.values()):.1f} kWh, "
                           f"house {sum(p.used for p in part.values()):.1f} kWh; average day solar "
                           f"{sum(p.solar for p in full.values()) / len(full):.1f}, "
                           f"house {sum(p.used for p in full.values()) / len(full):.1f} kWh")
        for d in sorted(days)[-6:]:
            mark = (" (today so far)" if d == self.today
                    else "" if self._complete({d: days[d]}) else " (some hours missing)")
            out.append(f"- {_day_name(d)}{mark}: {days[d].line()}")
        return out

    def look_up(self, args):
        """(facts for the AI, the same facts for the page)."""
        if self.first is None:
            raise ValueError("nothing is recorded yet")
        try:
            first = date.fromisoformat(str(args.get("from") or self.first))
            last = date.fromisoformat(str(args.get("to") or self.today))
        except ValueError:
            raise ValueError("dates must look like 2026-12-25") from None
        if first > last:
            first, last = last, first
        if last < self.first or first > self.today:
            raise ValueError(f"no records then; they run from {self.first} to {self.today}")
        asked_from, first, last = first, max(first, self.first), min(last, self.today)
        group = args.get("group_by") or "total"
        if group not in GROUPS:
            raise ValueError("group_by must be one of " + ", ".join(GROUPS))
        a, b = args.get("from_hour"), args.get("to_hour")
        a, b = int(a or 0) % 24, int(24 if b is None else b)
        if not 0 <= b <= 24:
            raise ValueError("hours must be 0 to 24")
        b = b or 24
        wanted = set(range(a, b)) if a < b else set(range(a, 24)) | set(range(b))

        hours = [h for h in self._hours(first, last) if h.hr in wanted]
        if not hours:
            raise ValueError("nothing was recorded in that period")
        whole, days = Period(hours), self._by(hours, lambda h: h.day)
        full = self._complete(days, len(wanted))
        name = _day_name(first, True) + ("" if first == last else " to " + _day_name(last, True))
        if len(wanted) < 24:
            name += f", {_hour_name(a)} to {_hour_name(b)} only"
        facts = {"period": name, "totals": {
            "solar_kwh": round(whole.solar, 1), "house_kwh": round(whole.used, 1),
            "grid_connected_hours": round(whole.grid_hours, 1)}}
        shown = [("Period", name), ("House", f"{whole.used:,.1f} kWh")]
        if whole.solar >= 0.5:                      # nothing to say about nights
            shown.insert(1, ("Solar", f"{whole.solar:,.1f} kWh"))
        notes = []
        if asked_from < self.first:
            notes.append(f"records only start on {_day_name(self.first, True)}")
        if last == self.today:
            notes.append("today is not finished; it is in the totals, not in averages or lowest days")
        valid = date.fromtimestamp(GRID_ENERGY_VALID_FROM) + timedelta(days=1)
        if last >= valid:
            facts["totals"].update(battery_charged_kwh=round(whole.charged, 1),
                                   battery_supplied_kwh=round(whole.discharged, 1),
                                   grid_bought_kwh=round(whole.grid, 1))
        if first < valid:
            notes.append(f"battery and grid kWh are only known from {_day_name(valid, True)}")
        gaps = sum(d < self.today for d in days) - len(full)
        missing = (last - first).days + 1 - len(days)
        if gaps or missing:
            notes.append(f"days with some hours missing: {gaps}, days with no records: {missing}; "
                         "the totals miss that time, and averages and lowest days leave those days out")
        if full:
            avg = lambda key: sum(getattr(p, key) for p in full.values()) / len(full)
            facts["average_day"] = {"solar_kwh": round(avg("solar"), 1), "house_kwh": round(avg("used"), 1),
                                    "from_days": len(full)}
        if len(days) > 1 and full:
            when = lambda d, key: f"{_day_name(d)}, {getattr(full[d], key):.1f} kWh"
            facts["days"] = {label: when(pick(full, key=lambda d: getattr(full[d], key)), key)
                             for label, pick, key in (
                                 ("most_solar", max, "solar"), ("least_solar", min, "solar"),
                                 ("most_used", max, "used"), ("least_used", min, "used"))}
            shown.append(("Average day", f"solar {avg('solar'):.1f}, house {avg('used'):.1f} kWh"))
        at = lambda h: (f"{_day_name(h.day)} around " if len(days) > 1 else "around ") + _hour_name(h.hr)
        peaks = {}
        for label, key, pick, unit in (("highest_house_load", "peak_w", max, " W"),
                                       ("highest_solar_power", "peak_solar_w", max, " W"),
                                       ("lowest_battery", "soc_min", min, "%"),
                                       ("highest_battery", "soc_max", max, "%")):
            known = [h for h in hours if getattr(h, key) is not None]
            if known:
                h = pick(known, key=lambda h: getattr(h, key))
                peaks[label] = f"{getattr(h, key):.0f}{unit}, {at(h)}"
        facts["records"] = peaks
        if len(wanted) == 24:
            fulls = [p.full_ts for p in days.values() if p.full_ts is not None]
            facts["battery_got_full"] = f"on {len(fulls)} of {len(days)} days"
            if len(fulls) == 1:
                facts["battery_got_full"] += time.strftime(", at %I:%M %p", time.localtime(fulls[0]))

        if group == "hour":
            use = [h for d in full for h in full[d].hours] or hours
            facts["average_by_hour"] = [
                f"{_hour_name(hr)}: solar {60000 * p.solar / p.minutes:.0f} W, house {60000 * p.used / p.minutes:.0f} W"
                for hr, p in sorted(self._by(use, lambda h: h.hr).items())]
        elif group != "total":
            key = {"day": lambda h: h.day, "month": lambda h: h.day.replace(day=1),
                   "week": lambda h: h.day - timedelta(days=h.day.weekday())}[group]
            label = {"day": _day_name, "month": lambda d: d.strftime("%B %Y"),
                     "week": lambda d: "week of " + _day_name(d)}[group]
            parts = sorted(self._by(hours, key).items())
            if len(parts) > MAX_LINES:
                notes.append(f"only the last {MAX_LINES} of {len(parts)} are listed")
            facts["by_" + group] = [f"{label(k)}: {p.line()}" for k, p in parts[-MAX_LINES:]]
        if notes:
            facts["notes"] = notes
        return facts, [{"label": k, "value": v} for k, v in shown]
