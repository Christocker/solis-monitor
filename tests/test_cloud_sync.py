"""Cloud upload: offline handling, cadence and heartbeat. No network used."""

import os
import unittest
from unittest import mock

import requests

from dashboard_app import cloud_sync as cs


def snapshot(**values):
    """Normalized snapshot with the given columns available, the rest not."""
    snap = {}
    for col, (cat, key) in cs.SNAPSHOT_MAP.items():
        value = values.get(col)
        state = "available" if value is not None else "unavailable"
        snap.setdefault(cat, {})[key] = {"value": value, "state": state}
    return snap


class UploadRowTest(unittest.TestCase):
    def test_offline_inverter_gives_no_row(self):
        self.assertIsNone(cs.build_upload_row(snapshot()))

    def test_real_data_is_timestamped(self):
        row = cs.build_upload_row(snapshot(battery_soc=55), now=1000.0)
        self.assertEqual(row["battery_soc"], 55)
        self.assertEqual(row["ts_unix"], 1000.0)
        self.assertTrue(row["ts_iso"])

    def test_zero_is_real_data(self):
        self.assertIsNotNone(cs.build_upload_row(snapshot(pv_power=0)))


class LoopTest(unittest.TestCase):
    def run_loop_once(self, snap, post=None, read_at=1000.0, rounds=1):
        syncer = cs.CloudSyncer(mock.Mock(**{
            "get_timed_snapshot.return_value": ({}, {}, read_at)}), interval=0)
        syncer._capacity_synced = True
        syncer._maybe_energy = syncer._maybe_lifetime = lambda: None
        heartbeat = syncer._maybe_heartbeat

        left = [rounds]

        def heartbeat_then_stop():
            left[0] -= 1
            if not left[0]:
                heartbeat()
                syncer.stop()

        syncer._maybe_heartbeat = heartbeat_then_stop
        with mock.patch.object(cs.normalize, "build_snapshot", return_value=snap), \
                mock.patch.object(cs, "supabase_post", side_effect=post) as posted, \
                mock.patch.object(cs, "supabase_upsert") as upsert, \
                mock.patch.object(syncer, "_active_alerts", return_value=[]), \
                mock.patch("builtins.print"):
            syncer._loop()
        return syncer, posted, upsert.call_args.args[1][0]

    def test_offline_uploads_nothing_but_reports_laptop_alive(self):
        syncer, posted, beat = self.run_loop_once(snapshot())
        posted.assert_not_called()
        self.assertIsNone(syncer.get_status()["last_sync_unix"])
        # The website shows LAPTOP OFFLINE when this gets old.
        self.assertIsNotNone(beat["last_sync_unix"])

    def test_online_uploads(self):
        syncer, posted, beat = self.run_loop_once(snapshot(battery_soc=50))
        posted.assert_called_once()
        self.assertEqual(beat["last_sync_unix"], syncer._last_ok)

    def test_upload_carries_the_time_of_the_reading(self):
        _, posted, _ = self.run_loop_once(snapshot(pv_power=5), read_at=1234.5)
        self.assertEqual(posted.call_args.args[1][0]["ts_unix"], 1234.5)

    def test_same_reading_is_uploaded_once(self):
        _, posted, beat = self.run_loop_once(snapshot(pv_power=5), rounds=3)
        posted.assert_called_once()
        # The laptop still reports in: the site then says "Inverter offline".
        self.assertAlmostEqual(beat["last_sync_unix"], cs.time.time(), delta=5)

    def test_failed_upload_is_tried_again(self):
        _, posted, _ = self.run_loop_once(
            snapshot(pv_power=5), post=[requests.ConnectionError("x"), None], rounds=2)
        self.assertEqual(posted.call_count, 2)

    def test_failed_upload_is_not_reported_as_synced(self):
        syncer, _, beat = self.run_loop_once(
            snapshot(battery_soc=50), post=requests.ConnectionError("down"))
        self.assertIsNone(beat["last_sync_unix"])
        self.assertIsNone(syncer.get_status()["last_sync_unix"])
        self.assertEqual(syncer._errors, 1)


class CadenceTest(unittest.TestCase):
    def test_steady(self):
        self.assertEqual(cs.next_deadline(100, 10, 101), 110)

    def test_no_burst_after_an_outage(self):
        # Five minutes late: continue from now instead of sending 30 at once.
        self.assertEqual(cs.next_deadline(100, 10, 400), 400)
        self.assertEqual(cs.next_deadline(400, 10, 400.5), 410)

    def test_interval_setting(self):
        for raw, want in (("", 10), ("abc", 10), ("nan", 10), ("inf", 10),
                          ("0", 2), ("-5", 2), ("15", 15)):
            with mock.patch.dict(os.environ, {"CLOUD_SYNC_INTERVAL": raw}):
                self.assertEqual(cs._sync_interval(), want, raw)


if __name__ == "__main__":
    unittest.main()
