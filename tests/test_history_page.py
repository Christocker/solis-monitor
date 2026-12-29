"""History page: calendar periods, tick marks and energy maths (run in Node)."""

import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "web")
LOCAL = os.path.join(ROOT, "dashboard_app", "static")

SCRIPT = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const css = { getPropertyValue: () => "#000" };
const ctx = vm.createContext({ console, URLSearchParams, setTimeout, clearTimeout,
    NORMAL_DASH: "-", getComputedStyle: () => css,
    document: { documentElement: {}, addEventListener() {} } });
const src = fs.readFileSync(process.argv[1], "utf8");
const { T, E } = vm.runInContext(src + ";({ T: HistoryTime, E: HistoryEnergy })", ctx);
const at = (...a) => new Date(...a).getTime() / 1000;
const near = (a, b, eps, msg) => assert(Math.abs(a - b) <= eps, `${msg}: ${a} vs ${b}`);
const plain = (x) => JSON.parse(JSON.stringify(x));
const now = at(2026, 11, 29, 12, 30);            // Tuesday
const bounds = { min: at(2026, 8, 16, 21, 40), max: now };

// Periods are calendar periods, and lengths follow the calendar.
const r = (p, a) => plain(T.range(p, a, now, bounds));
assert.deepStrictEqual(r("day", null), { start: at(2026, 11, 29), end: at(2026, 11, 30) });
assert.deepStrictEqual(r("week", null), { start: at(2026, 11, 28), end: at(2027, 0, 4) });
assert.deepStrictEqual(r("week", at(2026, 11, 27, 23)), { start: at(2026, 11, 21), end: at(2026, 11, 28) });
assert.deepStrictEqual(r("month", at(2026, 10, 15)), { start: at(2026, 10, 1), end: at(2026, 11, 1) });
assert.deepStrictEqual(r("hour", null), { start: now - 3600, end: now });
assert.deepStrictEqual(r("hour", at(2026, 11, 28, 14, 20)), { start: at(2026, 11, 28, 14), end: at(2026, 11, 28, 15) });
assert.deepStrictEqual(r("year", null), { start: at(2026, 8, 16), end: now });
assert.deepStrictEqual(r("all", null), { start: bounds.min, end: now });
assert.strictEqual(T.add(at(2026, 11, 1), "month", 1), at(2027, 0, 1));
// Days are 23 or 25 hours long when clocks change (TZ is set by the test).
assert.strictEqual(T.range("day", at(2026, 2, 8, 12), now, null).end - at(2026, 2, 8), 23 * 3600);
assert.strictEqual(T.range("day", at(2026, 10, 1, 12), now, null).end - at(2026, 10, 1), 25 * 3600);

// Ticks: round local times, inside the window, not too many.
for (const [span, max] of [[300, 5], [3600, 9], [86400, 9], [7 * 86400, 9], [31 * 86400, 5], [104 * 86400, 9], [800 * 86400, 9]]) {
    const t = plain(T.ticks(now - span, now, max));
    assert(t.values.length >= 2 && t.values.length <= max + 2, `span ${span}: ${t.values.length} ticks`);
    t.values.forEach((v, i) => {
        assert(v >= now - span && v <= now && (i === 0 || v > t.values[i - 1]));
        const d = new Date(v * 1000);
        assert.strictEqual(d.getSeconds(), 0);
        if (t.unit !== "time") assert.strictEqual(d.getHours(), 0);
        if (t.unit === "month") assert.strictEqual(d.getDate(), 1);
    });
}
assert.deepStrictEqual(plain(T.ticks(at(2026, 11, 28), at(2026, 11, 29), 9)).values.map((v) => new Date(v * 1000).getHours()),
    [0, 3, 6, 9, 12, 15, 18, 21, 0]);

// Labels stay on the same dates while the window is dragged.
for (const span of [12, 20, 40, 100].map((d) => d * 86400)) {
    const a = plain(T.ticks(now - span, now, 9)).values, b = plain(T.ticks(now - span + 86400, now + 86400, 9)).values;
    assert.deepStrictEqual(b.filter((t) => t <= now), a.filter((t) => t >= now - span + 86400), `span ${span}`);
}
assert.strictEqual(plain(T.ticks(now - 3 * 86400, now, 9, "day")).unit, "day");

// Zooming keeps the time under the cursor in place and respects the limits.
const min = bounds.min, view = { start: now - 7200, end: now }, spot = now - 1800;
const z = plain(T.zoom(view, 0.5, spot, min, now));
near(z.end - z.start, 3600, 1e-3, "zoom span");
near((spot - z.start) / 3600, 0.75, 1e-9, "zoom centre");
near(T.zoom(view, 1e-6, spot, min, now).end - T.zoom(view, 1e-6, spot, min, now).start, 300, 1e-3, "closest");
near(T.zoom(view, 1e6, spot, min, now).end - T.zoom(view, 1e6, spot, min, now).start, (now - min) * 1.3, 1e-3, "widest");
// Dragging stops while some of the recording is still in view.
const right = T.clamp(now + 1e6, now + 1e6 + 7200, min, now, 1440);
near(right.start, now - 1440, 1e-3, "drag into the future"); near(right.end - right.start, 7200, 1e-3, "span");
near(T.clamp(min - 1e7, min - 1e7 + 7200, min, now, 1440).end, min + 1440, 1e-3, "drag before the start");

// Energy: 1000 W for a day is 24 kWh, split evenly over its hours.
const day = at(2026, 11, 28), flat = [];
for (let t = day; t <= day + 86400; t += 180) flat.push({ ts_unix: t, samples: 18, pv_power: 1000, battery_power: t < day + 43200 ? -500 : 500 });
near(E.total(flat, "pv_power"), 24, 0.001, "total");
near(E.total(flat, "battery_power", -1), 6, 0.05, "charged");
near(E.total(flat, "battery_power", 1), 6, 0.05, "supplied");
const b = E.bins(flat, day, day + 86400, "hour", [{ col: "pv_power" }]);
assert.strictEqual(b.starts.length, 24);
b.values[0].forEach((v) => near(v, 1, 0.001, "hour"));
// Missing data never becomes energy, and an hour without data stays empty.
const gap = flat.filter((x) => x.ts_unix < day + 6 * 3600 || x.ts_unix > day + 12 * 3600);
near(E.total(gap, "pv_power"), 18, 0.2, "gap");
assert.strictEqual(E.bins(gap, day, day + 86400, "hour", [{ col: "pv_power" }]).values[0][8], null);
// Bars add up to the total even when points straddle the boundaries.
const wide = [];
for (let t = day - 1000; t < day + 3 * 86400; t += 2700) wide.push({ ts_unix: t, samples: 1, pv_power: (t / 60) % 977 });
const w = E.bins(wide, day - 1000, day + 3 * 86400, "day", [{ col: "pv_power" }]);
near(w.values[0].reduce((x, y) => x + (y || 0), 0), E.total(wide, "pv_power"), 1e-6, "bars");
assert.strictEqual(E.total([], "pv_power"), null);
assert.strictEqual(E.total([{ ts_unix: 1, pv_power: 5 }], "pv_power"), null);
"""


class HistoryPageTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js not available")
    def test_time_and_energy(self):
        res = subprocess.run(
            ["node", "-e", SCRIPT, os.path.join(WEB, "js", "history.js")],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "TZ": "America/New_York"})
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_both_sites_share_the_same_page(self):
        def read(*parts):
            with open(os.path.join(*parts), encoding="utf-8") as fh:
                return fh.read()

        def body(html):
            part = html.split('<div class="history-controls">')[1].split("</details>")[0]
            return [line.strip() for line in part.splitlines() if line.strip()]

        for name in (("js", "history.js"), ("css", "history.css")):
            self.assertEqual(read(WEB, *name), read(LOCAL, *name), name)
        self.assertEqual(
            body(read(WEB, "history.html")),
            body(read(ROOT, "dashboard_app", "templates", "history.html")))


if __name__ == "__main__":
    unittest.main()
