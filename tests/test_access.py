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


class InternetVisitorTest(unittest.TestCase):
    """Tailscale Funnel connects from this machine but is not this machine."""

    PUBLIC = "https://laptop.example.ts.net:8443"

    def setUp(self):
        access._failures.clear()
        self.addCleanup(access._failures.clear)
        patch = mock.patch.object(access, "DASHBOARD_PASSWORD", "correct horse")
        patch.start()
        self.addCleanup(patch.stop)
        with mock.patch.dict(os.environ, {"SECRET_KEY": "test"}):
            app = Flask("dashboard_app", root_path=os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dashboard_app"))
            access.init_app(app)
        app.add_url_rule("/", "home", lambda: "private")
        app.add_url_rule("/api/status", "status", lambda: "private")
        app.add_url_rule("/api/sonoff/toggle", "toggle", lambda: "switched", methods=["POST"])
        self.app = app

    def headers(self, ip="203.0.113.5", **more):
        return {"X-Forwarded-For": ip, "X-Forwarded-Proto": "https", **more}

    def login(self, client, password, ip="203.0.113.5", nxt="/"):
        return client.post("/login", base_url=self.PUBLIC, data={"password": password, "next": nxt},
                           headers=self.headers(ip, Origin=self.PUBLIC))

    def test_no_access_without_the_password(self):
        c = self.app.test_client()
        for headers in (self.headers(), {}, {"Tailscale-Funnel-Request": "?1"}):
            self.assertEqual(c.get("/api/status", base_url=self.PUBLIC, headers=headers).status_code, 401)
            self.assertEqual(c.get("/", base_url=self.PUBLIC, headers=headers).status_code, 302)
            self.assertEqual(c.post("/api/sonoff/toggle", base_url=self.PUBLIC, headers=headers).status_code, 401)
        # A visitor who fakes a local name or address is still a visitor.
        for host in ("http://localhost:8080", "http://127.0.0.1:8080"):
            for ip in ("127.0.0.1", "192.168.1.103", "203.0.113.5"):
                self.assertEqual(c.get("/api/status", base_url=host, headers=self.headers(ip)).status_code, 401)

    def test_the_laptop_itself_needs_no_password(self):
        c = self.app.test_client()
        for host in ("http://localhost:8080", "http://127.0.0.1:8080", "http://192.168.1.103:8080"):
            self.assertEqual(c.get("/api/status", base_url=host).status_code, 200)

    def test_password_opens_it_with_a_safe_cookie(self):
        c = self.app.test_client()
        res = self.login(c, "correct horse")
        self.assertEqual(res.status_code, 302)
        cookie = res.headers["Set-Cookie"]
        for part in ("solis_session=", "Secure", "HttpOnly", "SameSite=Lax"):
            self.assertIn(part, cookie)
        self.assertEqual(c.get("/api/status", base_url=self.PUBLIC, headers=self.headers()).status_code, 200)
        self.assertEqual(c.post("/api/sonoff/toggle", base_url=self.PUBLIC,
                                headers=self.headers(Origin="https://evil.example")).status_code, 403)

    def test_guessing_is_limited_per_visitor_and_in_total(self):
        c = self.app.test_client()
        for _ in range(5):
            self.login(c, "wr\u00f6ng")
        self.assertIn(b"Too many attempts", self.login(c, "correct horse").data)
        self.assertEqual(self.login(c, "correct horse", "203.0.113.6").status_code, 302)
        for n in range(20):
            self.login(c, "wrong", f"198.51.100.{n}")
        locked = self.login(c, "correct horse", "192.0.2.1").data
        self.assertIn(b"tries from the internet today", locked)

    def test_internet_lock_lasts_a_day_and_spares_the_home_network(self):
        now = access.time.time()
        access._failures[access._PUBLIC] = [now - 3600] * 20
        c = self.app.test_client()
        self.assertEqual(self.login(c, "correct horse").status_code, 200)
        home = c.post("/login", base_url="http://192.168.1.103:8080", data={"password": "correct horse"},
                      environ_base={"REMOTE_ADDR": "192.168.1.77"})
        self.assertEqual(home.status_code, 302)
        access._failures[access._PUBLIC] = [now - 86401] * 20
        self.assertEqual(self.login(c, "correct horse").status_code, 302)

    def test_digits_are_asked_for_as_a_pin(self):
        c = self.app.test_client()
        page = lambda: c.get("/login", base_url=self.PUBLIC, headers=self.headers()).data
        self.assertNotIn(b"PIN", page())
        with mock.patch.object(access, "DASHBOARD_PASSWORD", "0000"):
            self.assertIn(b'inputmode="numeric"', page())
            self.assertIn(b"Wrong PIN.", self.login(c, "1111").data)
            self.assertEqual(self.login(c, "0000").status_code, 302)

    def test_login_page_gives_nothing_away(self):
        page = self.app.test_client().get("/login", base_url=self.PUBLIC, headers=self.headers())
        self.assertNotIn(b"DASHBOARD_ALLOWED_MACS", page.data)
        self.assertEqual(page.headers["X-Frame-Options"], "SAMEORIGIN")

    def test_login_only_returns_to_this_site(self):
        for bad in ("//evil.example", "/\\evil.example", "https://evil.example", "/\t/evil.example"):
            self.assertEqual(access._safe_next(bad), "/")
        self.assertEqual(access._safe_next("/history"), "/history")


if __name__ == "__main__":
    unittest.main()
