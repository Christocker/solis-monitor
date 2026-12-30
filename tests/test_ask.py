"""Ask page: battery math, solar forecast, the AI's tool, and who may ask."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

import requests
from flask import Flask

from dashboard_app import access, api, assistant, data_logger, forecast, records

NOON = time.mktime((2026, 12, 29, 12, 0, 0, 0, 0, -1))


def outlook(soc=50, solar=0.0, load=1000.0, now=NOON, capacity=10.0):
    """A house with the same load and sunshine every hour."""
    sun = solar if callable(solar) else lambda hr: solar
    history = [(int(now) - k * 3600, sun(time.localtime(int(now) - k * 3600).tm_hour), load, 50.0)
               for k in range(1, 73)]
    with mock.patch.object(forecast, "hourly_history", return_value=history), \
            mock.patch.object(forecast, "weather", return_value=None):
        return forecast.Outlook(None, soc, capacity, load, 8, now=now)


class ForecastTest(unittest.TestCase):
    def test_night_agrees_with_the_dashboard(self):
        o = outlook()                                   # 4 kWh above 10%, 93%, 1 kW
        self.assertAlmostEqual(o.battery_only_hours(), 3.72)
        self.assertAlmostEqual((o.simulate()["empty_at"] - NOON) / 3600, 3.72, delta=0.2)
        self.assertAlmostEqual(o.battery_only_hours(1000), 1.86)

    def test_sun_covers_the_load(self):
        run = outlook(solar=3000).simulate()
        self.assertIsNone(run["empty_at"])
        self.assertEqual(run["soc_at"](NOON + 86400), 100)

    def test_when_full(self):                   # 1 kW house, 10 kWh, 50% to 99.5%
        sunny = outlook(solar=lambda hr: 4000 if 8 <= hr < 17 else 0)
        surplus = (4000 - 1000 / 0.93) * 0.97 / 1000
        day, soc, ts = sunny.charge_peaks(sunny.simulate())[0]
        self.assertEqual((day, soc >= forecast.FULL_SOC), ("today", True))
        self.assertAlmostEqual((ts - NOON) / 3600, 4.95 / surplus, delta=0.2)
        text = assistant.charging(sunny, sunny.simulate())
        self.assertRegex(text["today"], r"^full at 1:\d\d PM, 1h \d+m from now$")
        self.assertRegex(text["tomorrow"], r"^full at .* AM tomorrow|^full at .* PM tomorrow")
        slower, shown = assistant.battery_forecast(sunny, [{"name": "Aircon", "watts": 1000}])
        self.assertRegex(slower["when_full_with_them"]["today"], "^full at 2:")
        self.assertIn("Full today", [s["label"] for s in shown])

    def test_when_not_full(self):
        weak = outlook(solar=lambda hr: 2000 if 8 <= hr < 17 else 0)
        self.assertRegex(assistant.charging(weak, weak.simulate())["today"], r"^NOT full; highest is 9\d% at 5:00 PM")
        _, shown = assistant.battery_forecast(weak, [])
        self.assertRegex({s["label"]: s["value"] for s in shown}["Highest today"], r"^9\d% at 5:00 PM")
        dark = outlook()
        self.assertIn("no more charging", assistant.charging(dark, dark.simulate())["today"])
        full = outlook(soc=100)
        self.assertEqual(assistant.charging(full, full.simulate())["today"], "already full now")

    def test_current_hour_uses_the_live_solar_reading(self):
        with mock.patch.object(forecast, "hourly_history", return_value=[]), \
                mock.patch.object(forecast, "weather", return_value=None):
            o = forecast.Outlook(None, 50, 10.0, 1000.0, 8, now=NOON, solar_w=4000.0)
        self.assertEqual([h["solar"] for h in o.hours[:2]], [4000, 0])

    def test_appliance_only_counts_while_it_runs(self):
        run = outlook(load=100).simulate([(2000, NOON + 3600, NOON + 5400)])
        self.assertAlmostEqual(run["soc_at"](NOON + 5400), 50 - (1000 + 150) / 0.93 / 100, delta=0.2)
        self.assertEqual(run["peak_w"], 2100)

    def test_spare_power_is_really_spare(self):
        o = outlook(soc=80, load=200, solar=lambda hr: 2000 if 8 <= hr < 16 else 0)
        for w in o.windows():
            morning = NOON + (44 if "tomorrow" in w["name"] else 20) * 3600
            low = lambda watts: o.simulate([(watts, w["start"], w["end"])], morning)["lowest"]
            self.assertGreater(w["spare_w"], 0, w["name"])
            self.assertGreaterEqual(low(w["spare_w"]), forecast.SPARE_SOC)
            self.assertLess(low(w["spare_w"] + 50), forecast.SPARE_SOC)
        self.assertEqual({w["spare_w"] for w in outlook(soc=15).windows()}, {0})

    def test_solar_is_learned_without_throttled_hours(self):
        history, wx = [], {}
        for d in range(1, 8):
            for hr in range(9, 15):
                t = int(NOON) - d * 86400 + (hr - 12) * 3600
                full = d == 1
                history.append((t, 100.0 if full else 2000.0, 500.0, 100 if full else 60))
                wx[t] = {"sun": 500.0}
        self.assertAlmostEqual(forecast._solar_per_sun(history, wx)(12), 4.0)
        self.assertAlmostEqual(forecast._solar_per_sun(history, wx)(7), 4.0)     # unseen hour
        self.assertIsNone(forecast._solar_per_sun(history[:5], wx))

    def test_weather_hours_and_outage(self):
        h = {"time": [0, 3600, 7200], "shortwave_radiation": [1, 200, 300], "cloud_cover": [5, 6, 7],
             "precipitation_probability": [0, 40, 50], "temperature_2m": [25, 26, 27]}
        self.assertEqual(forecast._parse_weather(h)[0], {"sun": 200.0, "cloud": 5, "rain": 40, "temp": 25})
        good = mock.Mock(json=lambda: {"hourly": h})
        with mock.patch.multiple(forecast, WEATHER_LAT=1.0, WEATHER_LON=2.0,
                                 _weather={"tried": 0.0, "t": 0.0, "hours": None}), \
                mock.patch.object(forecast.requests, "get", return_value=good) as get:
            self.assertTrue(forecast.weather(NOON))
            forecast.weather(NOON + 60)
            self.assertEqual(get.call_count, 1)                                   # cached
            get.side_effect = requests.ConnectionError()
            with self.assertLogs(forecast.log, "WARNING"):
                self.assertTrue(forecast.weather(NOON + 3600))                    # last one still used
                self.assertIsNone(forecast.weather(NOON + 7 * 3600))
        with mock.patch.object(forecast, "WEATHER_LAT", None):
            self.assertIsNone(forecast.weather(NOON))


class RecordsTest(unittest.TestCase):
    """Three days before NOON's day: 1 kW house all day, sun 9 AM to 3 PM."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.logger = log = data_logger.DataLogger(os.path.join(cls.dir.name, "t.db"))
        log._init_db()
        midnight = NOON - 12 * 3600
        rows = []
        for back, sun, until in ((3, 2000, 24), (2, 4000, 24), (1, 1000, 6), (0, 3000, 12)):
            for m in range(0, until * 60):
                hr, ts = m // 60, midnight - back * 86400 + m * 60
                pv = sun if 9 <= hr < 15 else 0
                full = back == 2 and hr >= 13
                for s in (0, 30):
                    rows.append((ts + s, "", pv, 900, 100, 1000 - pv, 100 if full else 40 + hr, 0))
        conn = log._connect()
        conn.executemany("INSERT INTO readings (ts_unix, ts_iso, pv_power, house_load, backup_load, "
                         "battery_power, battery_soc, grid_voltage) VALUES (?,?,?,?,?,?,?,?)", rows)
        log._rollup_refresh(conn, 0, NOON + 86400)
        conn.commit()
        conn.close()
        cls.records = records.Records(log, NOON)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def look(self, a, b, **more):
        return self.records.look_up({"from": a, "to": b, **more})[0]

    def test_one_day_agrees_with_the_dashboard(self):
        f = self.look("2026-12-27", "2026-12-27")
        start = NOON - 2.5 * 86400
        e = self.logger.energy_summary(start, start + 86400)
        for mine, theirs in (("solar_kwh", "solar"), ("house_kwh", "consumption"),
                             ("battery_charged_kwh", "battery_charge"), ("battery_supplied_kwh", "battery_discharge")):
            self.assertAlmostEqual(f["totals"][mine], e[theirs], delta=0.1, msg=mine)
        self.assertEqual((f["totals"]["solar_kwh"], f["totals"]["house_kwh"]), (24.0, 24.0))
        self.assertEqual(f["battery_got_full"], "on 1 of 1 days, at 01:00 PM")

    def test_averages_leave_out_unfinished_days(self):
        f = self.look("2026-12-01", "2026-12-29", group_by="day")
        self.assertEqual(f["average_day"], {"solar_kwh": 18.0, "house_kwh": 24.0, "from_days": 2})
        self.assertEqual(f["days"]["least_solar"], "Sat 26 Dec, 12.0 kWh")
        self.assertEqual(f["days"]["most_solar"], "Sun 27 Dec, 24.0 kWh")
        self.assertEqual(len(f["by_day"]), 4)
        notes = " ".join(f["notes"])
        for text in ("only start on Sat 26 Dec", "today is not finished", "some hours missing: 1"):
            self.assertIn(text, notes)

    def test_nights_and_hours(self):
        f = self.look("2026-12-26", "2026-12-27", from_hour=18, to_hour=6)
        self.assertEqual((f["totals"]["solar_kwh"], f["totals"]["house_kwh"]), (0.0, 24.0))
        self.assertIn("6 PM to 6 AM only", f["period"])
        f = self.look("2026-12-26", "2026-12-27", group_by="hour")
        self.assertIn("12 PM: solar 3000 W, house 1000 W", f["average_by_hour"])
        self.assertEqual(len(f["average_by_hour"]), 24)

    def test_weeks_and_months(self):
        month = self.look("2026-12-26", "2026-12-29", group_by="month")["by_month"]
        self.assertTrue(month[0].startswith("December 2026: solar 45.0 kWh, house 66.0 kWh"), month)
        self.assertEqual(len(self.look("2026-12-26", "2026-12-29", group_by="week")["by_week"]), 2)

    def test_bad_periods(self):
        for bad in ({"from": "soon"}, {"from": "2025-01-01", "to": "2025-02-01"}, {"group_by": "moon"}, {"to_hour": 30}):
            with self.assertRaises(ValueError):
                self.records.look_up(bad)

    def test_summary(self):
        text = "\n".join(self.records.summary())
        self.assertIn("Recorded since Sat 26 Dec 2026", text)
        self.assertIn("this week 2026-12-28 to 2026-12-29, last week 2026-12-21 to 2026-12-27", text)
        self.assertIn("Mon 28 Dec (some hours missing)", text)
        self.assertIn("Tue 29 Dec (today so far): solar 9.0 kWh, house 12.0 kWh", text)

    def test_empty_database(self):
        with tempfile.TemporaryDirectory() as d:
            log = data_logger.DataLogger(os.path.join(d, "e.db"))
            log._init_db()
            empty = records.Records(log, NOON)
            self.assertEqual(empty.summary(), ["- nothing recorded yet"])
            with self.assertRaises(ValueError):
                empty.look_up({})


def reply(content=None, tool=None, name="battery_forecast"):
    msg = {"content": content}
    if tool is not None:
        msg["tool_calls"] = [{"id": "c1", "type": "function", "function": {
            "name": name, "arguments": tool if isinstance(tool, str) else json.dumps(tool)}}]
    return mock.Mock(status_code=200, json=lambda: {"choices": [{"message": msg}]})


RECORDS = mock.Mock(**{"summary.return_value": ["- Recorded since Aug"]})
LIVE = {"battery": "idle", "solar": "0", "load": "1000", "grid": "off", "switch": ""}
QUESTION = [{"role": "user", "content": "How long with my aircon?"}]


class AssistantTest(unittest.TestCase):
    def setUp(self):
        assistant._asked.clear()
        for p in (mock.patch.object(assistant, "AI_API_KEY", "test-key"),
                  mock.patch.object(assistant.requests, "post")):
            m = p.start()
            self.addCleanup(p.stop)
        self.post = m

    def test_numbers_come_from_the_laptop(self):
        self.post.side_effect = [reply(tool={"appliances": [{"name": "Aircon", "watts": 1000}]}), reply("About 1h 50m.")]
        out = assistant.ask(QUESTION, outlook(), LIVE, RECORDS)
        self.assertEqual(out["answer"], "About 1h 50m.")
        facts = {f["label"]: f["value"] for f in out["facts"]}
        self.assertEqual(facts["If there were no sun"], "1h 52m")
        self.assertIn("With Aircon (1000 W)", facts)
        sent = json.loads(self.post.call_args.kwargs["json"]["messages"][-2]["content"])
        self.assertIn("runs down to 10%", sent["battery_with_them"])

    def test_the_ai_is_told_when_the_battery_is_full(self):
        self.post.side_effect = [reply("ok")]
        assistant.ask([{"role": "user", "content": "What time will my battery be full?"}],
                      outlook(solar=4000), LIVE, RECORDS)
        told = self.post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertRegex(told, r"WHEN FULL.*\n- today: full at 1:\d\d PM")
        self.assertRegex(told, r"- 2:00 PM: solar 4000 W, HOUSE 1000 W, battery 100%")

    def test_history_comes_from_the_records(self):
        recs = mock.Mock(**{"summary.return_value": ["- Last month: solar 618.4 kWh"],
                            "look_up.return_value": ({"totals": 5}, [{"label": "Solar", "value": "5 kWh"}])})
        period = {"from": "2026-10-01", "to": "2026-10-31"}
        self.post.side_effect = [reply(tool=period, name="look_up_history"), reply("5 kWh.")]
        out = assistant.ask(QUESTION, outlook(), LIVE, recs)
        recs.look_up.assert_called_once_with(period)
        self.assertEqual(out["facts"], [{"label": "Solar", "value": "5 kWh"}])
        sent = self.post.call_args.kwargs["json"]["messages"]
        self.assertIn("Last month: solar 618.4 kWh", sent[0]["content"])
        self.assertEqual(json.loads(sent[-2]["content"]), {"totals": 5})

    def test_bad_tool_input_is_answered_not_raised(self):
        for bad in ("not json", {}, {"appliances": [{"name": "x", "watts": -5}]}, {"appliances": ["x"]},
                    {"appliances": [{"name": "x", "watts": 5, "start": "late"}]}):
            self.post.side_effect = [reply(tool=bad), reply("Sorry.")]
            assistant.ask(QUESTION, outlook(), LIVE, RECORDS)
            self.assertIn("error", json.loads(self.post.call_args.kwargs["json"]["messages"][-2]["content"]))

    def test_overload_is_flagged(self):
        facts, shown = assistant.battery_forecast(outlook(), [{"name": "Heater", "watts": 5500}])
        self.assertTrue(facts["overloads_inverter"])
        self.assertIn("6.5 kW is over the 6 kW limit", [s["value"] for s in shown])

    def test_verdict(self):                     # 1 kW house + 1 kW: empty after 1.86 h
        for hours, start in ((1, "YES"), (3, "NO, the battery runs down 1h")):
            facts, shown = assistant.battery_forecast(outlook(), [{"name": "Aircon", "watts": 1000, "hours": hours}])
            self.assertTrue(facts["verdict"].startswith(start), facts["verdict"])
            self.assertTrue(shown[1]["value"].startswith("Yes" if hours == 1 else "No, 1h"))

    def test_times(self):
        self.assertEqual(assistant.clock(NOON + 6.5 * 3600, NOON), "6:30 PM")
        self.assertEqual(assistant.clock(NOON + 18 * 3600, NOON), "6:00 AM tomorrow")
        self.assertEqual(assistant._start_ts("21:00", NOON), NOON + 9 * 3600)
        self.assertEqual(assistant._start_ts("06:00", NOON), NOON + 18 * 3600)

    def test_problems_have_plain_messages(self):
        for result, text in ((mock.Mock(status_code=429, headers={}), "limit"), (mock.Mock(status_code=401), "key"),
                             (mock.Mock(status_code=500), "problem")):
            self.post.side_effect = [result]
            with self.assertRaisesRegex(assistant.AskError, text), mock.patch.object(assistant, "log"):
                assistant.ask(QUESTION, outlook(), LIVE, RECORDS)
        for bad in (None, [], [{"role": "system", "content": "x"}], [{"role": "user", "content": "x" * 501}],
                    [{"role": "assistant", "content": "x"}]):
            with self.assertRaises(assistant.AskError):
                assistant.clean_turns(bad)

    def test_short_limits_are_waited_out(self):
        busy = lambda s: mock.Mock(status_code=429, headers={"Retry-After": s})
        with mock.patch.object(assistant.time, "sleep") as sleep:
            self.post.side_effect = [busy("7"), reply("ok")]
            self.assertEqual(assistant.ask(QUESTION, outlook(), LIVE, RECORDS)["answer"], "ok")
            sleep.assert_called_once_with(7.5)
            for replies in ([busy("7"), busy("7")], [busy("600")]):
                self.post.side_effect = replies
                with self.assertRaisesRegex(assistant.AskError, "limit"):
                    assistant.ask(QUESTION, outlook(), LIVE, RECORDS)

    def test_daily_limit_says_when_to_come_back(self):
        self.post.side_effect = [mock.Mock(status_code=429, headers={"Retry-After": "7200"})]
        with self.assertRaisesRegex(assistant.AskError, "Today's free AI limit .* 2h 0m"):
            assistant.ask(QUESTION, outlook(), LIVE, RECORDS)

    def test_language(self):
        for text in ("Kaya ba ng battery yung aircon ko?", "Gaano tatagal ang battery ko"):
            self.assertIn("Tagalog", assistant.language(text))
        for text in ("Can I use the aircon tonight?", "How long will it last, po?"):
            self.assertEqual(assistant.language(text), "English")

    def test_answers_are_plain_text(self):
        self.assertEqual(assistant.plain("## Yes\n\n\n- **800\u202fW** spare  \n* 2 fans * 60 W"),
                         "Yes\n\n\u2022 800 W spare\n\u2022 2 fans * 60 W")

    def test_question_limit(self):
        self.post.side_effect = lambda *a, **k: reply("ok")
        o = outlook()
        for _ in range(assistant._RATE_MAX):
            assistant.ask(QUESTION, o, LIVE, RECORDS)
        with self.assertRaisesRegex(assistant.AskError, "a lot of questions"):
            assistant.ask(QUESTION, o, LIVE, RECORDS)

    def test_location_is_not_sent_to_the_ai(self):
        self.post.side_effect = [reply("ok")]
        with mock.patch.multiple(forecast, WEATHER_LAT=14.33, WEATHER_LON=120.94):
            assistant.ask(QUESTION, outlook(), LIVE, RECORDS)
        body = json.dumps(self.post.call_args.kwargs["json"])
        for private in ("14.33", "120.94", "Dasmari", "test-key"):
            self.assertNotIn(private, body)


class AskRouteTest(unittest.TestCase):
    def setUp(self):
        with mock.patch.object(api, "DEMO_MODE", True), mock.patch.object(api.modbus_layer, "start_poller"), \
                mock.patch.object(api.data_logger, "start_logger"), \
                mock.patch.object(access, "DASHBOARD_PASSWORD", "x"):
            self.client = api.create_app().test_client()

    def post(self, body, **headers):
        return self.client.post("/api/ask", base_url="http://localhost:8080", json=body, headers=headers)

    def test_visitors_and_other_sites_cannot_ask(self):
        with mock.patch.object(api, "_answer") as answer:
            self.assertEqual(self.client.post("/api/ask", base_url="https://x.ts.net", json={},
                                              headers={"X-Forwarded-For": "192.0.2.1"}).status_code, 401)
            self.assertEqual(self.post({}, Origin="https://evil.test").status_code, 403)
        answer.assert_not_called()

    def test_answer_error_and_off(self):
        with mock.patch.object(assistant, "AI_API_KEY", "k"):
            with mock.patch.object(api, "_answer", return_value={"answer": "Yes", "facts": []}):
                self.assertEqual(self.post({"messages": QUESTION}).get_json()["answer"], "Yes")
            with mock.patch.object(api, "_current_snapshot", return_value={}):
                r = self.post({"messages": QUESTION})
            self.assertEqual(r.status_code, 400)
            self.assertIn("isn't sending data", r.get_json()["error"])
            self.assertIn(b"ask-form", self.client.get("/ask", base_url="http://localhost:8080").data)
        with mock.patch.object(assistant, "AI_API_KEY", ""):
            self.assertEqual(self.post({"messages": QUESTION}).status_code, 503)
            self.assertNotIn(b"ask-form", self.client.get("/ask", base_url="http://localhost:8080").data)


if __name__ == "__main__":
    unittest.main()
