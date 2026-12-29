"""Recording: one row per inverter reading, stamped with its own time."""

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from dashboard_app import data_logger, modbus_layer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FRESH = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const ctx = vm.createContext({ console, setTimeout, clearTimeout, AbortController, URL,
    navigator: {}, location: { protocol: "file:" }, window: { addEventListener() {} },
    localStorage: { getItem() {}, setItem() {} }, sessionStorage: { getItem() {}, setItem() {} },
    document: { addEventListener() {}, getElementById() {}, querySelector() {}, documentElement: { dataset: {} } } });
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const online = (age) => ctx.buildSnapshot({ ts_unix: Date.now() / 1000 - age, pv_power: 1 }, null).system.online;
for (const age of [0, 20, 44, -5, -120]) assert.strictEqual(online(age), true, "age " + age);
for (const age of [46, 3600, -900]) assert.strictEqual(online(age), false, "age " + age);
"""


class RecordingTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.log = data_logger.DataLogger(os.path.join(self.dir.name, "t.db"))
        self.log._init_db()

    def record(self, raw, at):
        reader = mock.Mock(**{"get_timed_snapshot.return_value": (raw, {}, at),
                              "get_identification.return_value": {}})
        with mock.patch.object(modbus_layer, "reader", reader):
            self.log._record_cycle()

    def rows(self):
        return [r[1] for r in reversed(self.log.query(10))]

    def test_one_row_per_reading_with_its_own_time(self):
        raw, _ = modbus_layer.build_demo_snapshot()
        self.record(raw, None)                    # nothing read yet
        for at in (1000.0, 1000.0, 1004.0, 1004.0, 1004.0, 1008.0):
            self.record(raw, at)                  # equal values, new readings
        self.assertEqual(self.rows(), [1000.0, 1004.0, 1008.0])

    def test_offline_reading_is_not_stored(self):
        self.record({}, 1000.0)
        self.assertEqual(self.rows(), [])

    def test_reader_keeps_the_time_of_the_last_good_reading(self):
        reader = modbus_layer.ModbusReader()
        good = {"battery_soc": [50]}

        def one_cycle(raw):
            reader._stop_event.clear()
            with mock.patch.object(reader, "read_identification", return_value={}), \
                    mock.patch.object(reader, "read_cycle", return_value=(raw, {})), \
                    mock.patch.object(reader._stop_event, "wait",
                                      side_effect=lambda _: reader._stop_event.set()):
                reader._poll_loop()
            return reader.get_timed_snapshot()

        self.assertIsNone(reader.get_timed_snapshot()[2])
        raw, _, first = one_cycle(good)
        self.assertEqual(raw, good)
        self.assertEqual(first, reader.get_stats()["last_success_time"])
        raw, _, after_failure = one_cycle({"battery_soc": None})
        self.assertEqual((raw, after_failure), ({"battery_soc": None}, first))

    def test_uploads_never_wait_for_the_capacity_scan(self):
        with mock.patch.object(data_logger.logger, "estimate_battery_capacity") as scan, \
                mock.patch("dashboard_app.config.BATTERY_CAPACITY_KWH", None), \
                mock.patch.dict(data_logger._CAPACITY_CACHE, {"info": None}):
            self.assertIsNone(data_logger.peek_battery_capacity())
            data_logger._CAPACITY_CACHE["info"] = {"capacity_kwh": 15.6}
            self.assertEqual(data_logger.peek_battery_capacity()["capacity_kwh"], 15.6)
        scan.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js not available")
    def test_phone_clock_may_be_slightly_wrong(self):
        res = subprocess.run(["node", "-e", FRESH, os.path.join(ROOT, "web", "js", "common.js")],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
