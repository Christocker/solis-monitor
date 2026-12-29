"""Design files, page delivery, energy-flow logic and session renewal."""

import glob
import gzip
import json
import os
import re
import shutil
import subprocess
import unittest

from flask import Flask

from dashboard_app import delivery

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "web")
LOCAL = os.path.join(ROOT, "dashboard_app", "static")


def read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as fh:
        return fh.read()


def node(test, script, *args):
    res = subprocess.run(["node", "-e", script, *args],
                         capture_output=True, text=True, timeout=30)
    test.assertEqual(res.returncode, 0, res.stderr)


FLOW = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const ctx = vm.createContext({ setText() {}, rollNumber() {} });
const F = vm.runInContext(fs.readFileSync(process.argv[1], "utf8") + ";EnergyFlow", ctx);
const s = (p) => Object.values(F.shares(p)).map((v) => Math.round(v * 100));
assert.deepStrictEqual(s({ solar: 1500, battery: -500, load: 900, grid: 0 }), [100, 0, 0]);
assert.deepStrictEqual(s({ solar: 300, battery: 700, load: 1000, grid: 0 }), [30, 70, 0]);
assert.deepStrictEqual(s({ solar: 0, battery: 0, load: 1000, grid: 1000 }), [0, 0, 100]);
assert.deepStrictEqual(s({ solar: null, battery: null, load: null, grid: null }), [0, 0, 0]);
assert.strictEqual(F.summary({ solar: 1500, battery: -500, load: 900, grid: 0 }),
    "Solar is powering the house and charging the battery");
assert.strictEqual(F.summary({ solar: 300, battery: 700, load: 1000, grid: 0 }),
    "Solar and the battery are powering the house");
assert.strictEqual(F.summary({ solar: 0, battery: 400, load: 390, grid: null }), "The battery is powering the house");
assert.strictEqual(F.summary({ solar: null, battery: null, load: null, grid: null }), "Waiting for data");
assert(F.speed(100) < F.speed(3000) && F.speed(1e6) <= 2.4);
"""

AUTH = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const src = fs.readFileSync(process.argv[1], "utf8");
async function run(expiresIn, reply) {
    const store = { "solis:auth": JSON.stringify({ access_token: "old", refresh_token: "r", expires_at: Date.now() + expiresIn }) };
    let left = null;
    const ctx = vm.createContext({ AbortController, setTimeout, clearTimeout, SUPABASE_URL: "", SUPABASE_ANON_KEY: "", JSON, Date,
        localStorage: { getItem: (k) => store[k] || null, setItem: (k, v) => { store[k] = v; }, removeItem: (k) => { delete store[k]; } },
        location: { pathname: "/", search: "", hash: "", replace: (u) => { left = u; } },
        document: { addEventListener() {} }, fetch: reply });
    vm.runInContext(src, ctx);
    let token, error = null;
    try { token = await ctx.authToken(); } catch (e) { error = e; }
    await ctx.authReady();
    return { token, error, kept: "solis:auth" in store, left };
}
const answer = (status, body) => async () => ({ ok: status < 300, status, json: async () => body });
(async () => {
    const offline = async () => { throw new Error("offline"); };
    let r = await run(-1000, offline);               // no connection: stay signed in
    assert(r.error && r.kept && !r.left);
    r = await run(30000, offline);                   // token still good for a moment
    assert.strictEqual(r.token, "old");
    r = await run(-1000, answer(503, null));         // server fault: stay signed in
    assert(r.error && r.kept && !r.left);
    r = await run(-1000, answer(400, { error: "invalid_grant" }));   // really signed out
    assert(!r.token && !r.kept && r.left);
    r = await run(-1000, answer(200, { access_token: "new", refresh_token: "r2", expires_in: 3600 }));
    assert.strictEqual(r.token, "new");
})().catch((e) => { console.error(e); process.exit(1); });
"""


WORKER = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const src = fs.readFileSync(process.argv[1], "utf8"), on = {}, store = new Map();
let online = true, fetched = [];
const key = (r) => new URL(typeof r === "string" ? r : r.url, "https://site.test/").href;
const match = async (r, o) => {
    const bare = (u) => (o && o.ignoreSearch ? u.split("?")[0] : u);
    for (const [k, v] of store) if (bare(k) === bare(key(r))) return v;
};
const fetch = async (r) => {
    if (!online) throw new Error("offline");
    fetched.push(key(r));
    const res = { ok: true, status: 200, type: "basic", body: key(r) }; res.clone = () => res; return res;
};
const cache = { match, put: async (r, v) => { store.set(key(r), v); },
    add: async (r) => { store.set(key(r), await fetch(r)); }, addAll: async (l) => { for (const r of l) await cache.add(r); } };
class Request { constructor(u) { this.url = key(u); this.method = "GET"; } }
const self = { addEventListener: (t, f) => { on[t] = f; }, skipWaiting: async () => {}, clients: { claim: async () => {} } };
const V = vm.runInNewContext(src + ";VERSION", { self, fetch, Request, URL, Promise,
    location: { origin: "https://site.test" }, clients: self.clients,
    caches: { match, open: async () => cache, keys: async () => [], delete: async () => true } });
const get = async (path) => {
    let answer; fetched = [];
    on.fetch({ request: new Request(path), respondWith: (p) => { answer = p; }, waitUntil() {} });
    return answer && { res: await answer, asked: fetched.length };
};
(async () => {
    let work; on.install({ waitUntil: (p) => { work = p; } }); await work;
    assert.strictEqual((await get("/js/live.js?v=" + V)).asked, 0);      // stored copy
    assert.strictEqual((await get("/js/live.js?v=next")).asked, 1);      // newer version
    assert.strictEqual((await get("/config.js?v=" + V)).asked, 1);       // edited by hand
    assert.strictEqual((await get("/history")).asked, 1);
    assert.strictEqual(await get("https://cloud.test/rest/v1/readings"), undefined);
    online = false;
    for (const p of ["/", "/history?period=month", "/system", "/config.js?v=" + V, "/css/style.css?v=" + V])
        assert((await get(p)).res, "offline " + p);
})().catch((e) => { console.error(e); process.exit(1); });
"""


class SiteTest(unittest.TestCase):
    def test_shared_files_are_identical(self):
        for name in ("css/style.css", "css/history.css", "js/ui.js", "js/live.js",
                     "js/history.js", "js/chart.umd.min.js"):
            self.assertEqual(read(WEB, name), read(LOCAL, name), name)

    def test_both_dashboards_have_the_same_content(self):
        local = read(ROOT, "dashboard_app", "templates", "dashboard.html")
        local = local.split("{% block content %}")[1].split("{% endblock %}")[0]
        hosted = read(WEB, "index.html").split('<main class="main">')[1].split("</main>")[0]
        lines = [[x.strip() for x in s.splitlines() if x.strip()] for s in (local, hosted)]
        self.assertEqual(*lines)

    def test_one_version_everywhere(self):
        version = re.search(r'VERSION = "(\w+)"', read(WEB, "sw.js"))[1]
        for page in glob.glob(os.path.join(WEB, "*.html")):
            html = read(page)
            self.assertEqual(set(re.findall(r"\?v=(\w+)", html)), {version}, page)
            for ref in re.findall(r'(?:src|href)="((?:css|js)/[^"?]+)', html):
                self.assertTrue(os.path.exists(os.path.join(WEB, ref)), ref)

    def test_every_icon_exists(self):
        base = read(ROOT, "dashboard_app", "templates", "base.html")
        pages = {p: read(p) for p in glob.glob(os.path.join(WEB, "*.html"))}
        pages["local"] = base + read(ROOT, "dashboard_app", "templates", "dashboard.html")
        for name, html in pages.items():
            used = set(re.findall(r'href="#(i-\w+)"', html))
            self.assertLessEqual(used, set(re.findall(r'<symbol id="(i-\w+)"', html)), name)

    def test_both_vercel_configs_agree(self):
        # Vercel reads the one in the project root; web/ has its own for
        # deploying that folder by itself.
        root = json.loads(read(ROOT, "vercel.json"))
        self.assertEqual(root.pop("outputDirectory"), "web")
        self.assertEqual(root, json.loads(read(WEB, "vercel.json")))

    def test_offline_files_exist(self):
        clean = {"": "index.html", "history": "history.html", "system": "system.html", "login": "login.html"}
        for ref in re.findall(r'^\s+(.*"\./.*)$', read(WEB, "sw.js").split("];")[0], re.M):
            for name in re.findall(r'"\./([^"?]*)', ref):
                self.assertTrue(os.path.isfile(os.path.join(WEB, clean.get(name, name))), name)

    @unittest.skipUnless(shutil.which("node"), "Node.js not available")
    def test_service_worker(self):
        node(self, WORKER, os.path.join(WEB, "sw.js"))

    @unittest.skipUnless(shutil.which("node"), "Node.js not available")
    def test_energy_flow(self):
        node(self, FLOW, os.path.join(WEB, "js", "live.js"))

    @unittest.skipUnless(shutil.which("node"), "Node.js not available")
    def test_session_survives_a_dropped_connection(self):
        node(self, AUTH, os.path.join(WEB, "js", "auth.js"))


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        app = Flask("dashboard_app", root_path=os.path.join(ROOT, "dashboard_app"))
        delivery.init_app(app)
        app.add_url_rule("/big", "big", lambda: {"rows": ["reading"] * 1000})
        app.add_url_rule("/small", "small", lambda: {"ok": True})
        self.app, self.client = app, app.test_client()
        self.gz = {"Accept-Encoding": "gzip"}

    def test_json_is_compressed_only_when_wanted(self):
        r = self.client.get("/big", headers=self.gz)
        self.assertEqual(r.headers["Content-Encoding"], "gzip")
        self.assertIn(b"reading", gzip.decompress(r.data))
        self.assertEqual(int(r.headers["Content-Length"]), len(r.data))
        self.assertNotIn("Content-Encoding", self.client.get("/big").headers)
        self.assertNotIn("Content-Encoding", self.client.get("/small", headers=self.gz).headers)

    def test_static_files(self):
        with self.app.test_request_context():
            from flask import url_for
            url = url_for("static", filename="css/style.css")
        self.assertRegex(url, r"\?v=[0-9a-f]+$")
        for _ in range(2):                       # second time from the cache
            r = self.client.get(url, headers=self.gz)
            self.assertEqual(gzip.decompress(r.data).decode(), read(LOCAL, "css/style.css"))
            self.assertIn("immutable", r.headers["Cache-Control"])
        again = self.client.get(url, headers={**self.gz, "If-None-Match": r.headers["ETag"]})
        self.assertEqual(again.status_code, 304)
        self.assertNotIn("immutable", self.client.get("/static/css/style.css").headers.get("Cache-Control", ""))
        font = self.client.get("/static/fonts/inter.woff2", headers=self.gz)
        self.assertNotIn("Content-Encoding", font.headers)


if __name__ == "__main__":
    unittest.main()
