"""Website relay commands, with Home Assistant and Supabase simulated."""

import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

import requests

from dashboard_app import relay_cloud, sonoff


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class FakeHomeAssistant:
    """Stands in for `requests` inside sonoff.py."""

    def __init__(self, state="on"):
        self.state, self.up, self.switches = state, True, []

    def _check(self):
        if not self.up:
            raise requests.ConnectionError("Home Assistant is down")

    def get(self, *_a, **_k):
        self._check()
        return mock.Mock(**{"json.return_value": {"state": self.state}})

    def post(self, url, **_k):
        self._check()
        self.state = "on" if url.endswith("turn_on") else "off"
        self.switches.append(self.state)
        return mock.Mock()


class RelayCloudTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ha = FakeHomeAssistant()
        for target, value in {
            "_STATE_FILE": os.path.join(tmp.name, "state.json"),
            "requests": self.ha,
            "SONOFF_ENABLED": True,
            "SONOFF_HA_TOKEN": "test",
            "SONOFF_ENTITY": "switch.test",
        }.items():
            self.patch(sonoff, target, value)
        self.patch(relay_cloud, "print", mock.Mock(), create=True)
        self.patch(sonoff, "print", mock.Mock(), create=True)

        self.controller = sonoff.SonoffController()
        self.cloud = relay_cloud.RelayCloud(self.controller)
        self.row = {}
        self.ack_works = True
        self.published = []
        self.cloud._patch = self.fake_patch
        self.cloud._get_command = lambda: dict(self.row)
        self.cloud._get_config = mock.Mock(return_value=None)

    def patch(self, *args, **kwargs):
        patcher = mock.patch.object(*args, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_patch(self, table, payload):
        if table == "relay_control":
            if not self.ack_works:
                raise requests.ReadTimeout("slow")
            self.row.update(payload)
        elif table == "relay_status":
            self.published.append(payload)

    def command(self, desired, age=0):
        stamp = iso(time.time() - age)
        self.row = {"desired_state": desired, "requested_at": stamp,
                    "applied_at": None}

    def applied(self):
        return self.row["applied_at"] == self.row["requested_at"]

    def test_command_is_applied_once(self):
        self.command("off")
        self.cloud._sync_once()
        self.cloud._sync_once()
        self.assertEqual(self.ha.switches, ["off"])
        self.assertTrue(self.applied())
        self.assertEqual(self.published[-1]["state"], "off")

    def test_command_survives_home_assistant_outage(self):
        self.ha.up = False
        self.command("off")
        self.cloud._sync_once()
        self.assertFalse(self.applied())
        self.assertFalse(self.published[-1]["reachable"])

        self.ha.up = True
        self.cloud._sync_once()
        self.assertEqual(self.ha.state, "off")
        self.assertTrue(self.applied())

    def test_cached_state_does_not_count_as_confirmation(self):
        self.controller.current_state(force=True)       # cached "on"
        self.ha.up = False
        self.command("on")
        self.cloud._sync_once()
        self.assertFalse(self.applied())

    def test_unavailable_relay_keeps_the_command(self):
        self.ha.state = "unavailable"
        self.command("off")
        self.cloud._sync_once()
        self.assertFalse(self.applied())
        self.assertEqual(self.ha.switches, [])

    def test_command_expires_during_a_long_outage(self):
        self.ha.up = False
        self.command("off", age=relay_cloud.STALE_COMMAND_S + 10)
        self.cloud._sync_once()
        self.ha.up = True
        self.cloud._sync_once()
        self.assertTrue(self.applied())
        self.assertEqual(self.ha.switches, [])

    def test_retry_does_not_undo_a_newer_local_press(self):
        self.ha.up = False
        self.command("off")
        self.cloud._sync_once()
        self.ha.up, self.ha.state = True, "off"
        self.controller.manual(True)                    # local button
        self.cloud._sync_once()
        self.assertEqual(self.ha.state, "on")
        self.assertTrue(self.applied())

    def test_lost_acknowledgement_does_not_undo_a_local_press(self):
        self.ack_works = False
        self.command("off")
        self.cloud._sync_once()
        self.controller.manual(True)
        self.ack_works = True
        self.cloud._sync_once()
        self.assertEqual(self.ha.switches, ["off", "on"])
        self.assertTrue(self.applied())

    def test_new_command_wins_over_an_earlier_local_press(self):
        self.controller.manual(False)
        self.command("on")
        self.cloud._sync_once()
        self.assertEqual(self.ha.state, "on")

    def test_unchanged_status_is_not_republished_every_poll(self):
        self.controller.current_state(force=True)
        for _ in range(4):
            self.cloud._sync_once()
        self.assertEqual(len(self.published), 1)
        self.controller.manual(False)                   # change: publish now
        self.cloud._sync_once()
        self.assertEqual(len(self.published), 2)

    def test_settings_are_polled_less_often_than_commands(self):
        clock = [1000.0]
        with mock.patch.object(relay_cloud.time, "time", lambda: clock[0]):
            for _ in range(4):
                self.cloud._sync_once()
                clock[0] += relay_cloud.POLL_INTERVAL_S
        self.assertEqual(self.cloud._get_config.call_count, 2)


if __name__ == "__main__":
    unittest.main()
