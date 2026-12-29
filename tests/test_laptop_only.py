"""CLOUD_SYNC=0: the app starts fully, but never touches the cloud."""

import contextlib
import os
import subprocess
import sys
import unittest
from unittest import mock

from dashboard_app import api

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LaptopOnlyTest(unittest.TestCase):
    def start(self, enabled):
        with contextlib.ExitStack() as stack:
            on = lambda *a, **k: stack.enter_context(mock.patch.object(*a, **k))
            on(api, "CLOUD_SYNC_ENABLED", enabled)
            on(api, "DEMO_MODE", False)
            local = [on(api.modbus_layer, "start_poller"), on(api.data_logger, "start_logger"),
                     on(api.alerts, "start_alerts"), on(api, "start_lifetime_worker"),
                     on(api.sonoff_controller, "start")]
            cloud = [on(api.cloud_sync, "start_syncer"), on(api.relay_cloud_sync, "start")]
            api.create_app()
            return [m.called for m in local], [m.called for m in cloud]

    def test_cloud_off(self):
        local, cloud = self.start(False)
        self.assertTrue(all(local))
        self.assertFalse(any(cloud))

    def test_cloud_on(self):
        local, cloud = self.start(True)
        self.assertTrue(all(local) and all(cloud))

    def test_setting(self):
        for value, expected in (("0", "False"), ("off", "False"), ("1", "True")):
            out = subprocess.run(
                [sys.executable, "-c", "from dashboard_app import config; print(config.CLOUD_SYNC_ENABLED)"],
                cwd=ROOT, env={**os.environ, "CLOUD_SYNC": value},
                capture_output=True, text=True, timeout=30)
            self.assertEqual(out.stdout.strip(), expected, out.stderr)


if __name__ == "__main__":
    unittest.main()
