"""Other websites must not be able to switch the relay."""

import os
import unittest
from unittest import mock

from flask import Flask

from dashboard_app import access

HOST = "192.168.1.10:5000"


class CrossSiteTest(unittest.TestCase):
    def setUp(self):
        with mock.patch.dict(os.environ, {"SECRET_KEY": "test"}):
            app = Flask(__name__)
            access.init_app(app)
        self.switched = 0

        @app.route("/api/sonoff/toggle", methods=["GET", "POST"])
        def toggle():
            self.switched += 1
            return "ok"

        self.client = app.test_client()     # loopback: exempt from login

    def post(self, path="/api/sonoff/toggle", **headers):
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        return self.client.post(path, base_url=f"http://{HOST}", headers=headers)

    def test_other_origins_are_blocked(self):
        for origin in ("http://evil.example", "null", "", "http://[bad",
                       "http://192.168.1.10:8123",      # other port, same machine
                       f"http://{HOST}.evil.example"):
            self.assertEqual(self.post(Origin=origin).status_code, 403, origin)
        self.assertEqual(self.post(Sec_Fetch_Site="cross-site").status_code, 403)
        self.assertEqual(self.switched, 0)

    def test_the_dashboard_itself_works(self):
        self.assertEqual(self.post(Origin=f"http://{HOST}").status_code, 200)
        self.assertEqual(self.post(Sec_Fetch_Site="same-origin").status_code, 200)

    def test_scripts_without_browser_headers_work(self):
        self.assertEqual(self.post().status_code, 200)

    def test_login_is_covered(self):
        res = self.post("/login", Origin="http://evil.example")
        self.assertEqual(res.status_code, 403)

    def test_reading_is_not_affected(self):
        res = self.client.get("/api/sonoff/toggle", base_url=f"http://{HOST}",
                              headers={"Origin": "http://evil.example"})
        self.assertEqual(res.status_code, 200)


if __name__ == "__main__":
    unittest.main()
