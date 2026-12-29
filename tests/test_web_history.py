"""Hosted-site history helpers (web/js/common.js), run in Node with fake data."""

import os
import shutil
import subprocess
import unittest

COMMON_JS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "web", "js", "common.js")

SCRIPT = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");

function load(rollup) {
    const calls = [];
    const reply = (rows, status) => ({
        ok: !status, status: status || 200, json: async () => rows });
    const store = { getItem: () => null, setItem() {}, removeItem() {} };
    const el = { addEventListener() {}, classList: { toggle() {}, add() {}, remove() {} },
                 dataset: {}, style: {}, setAttribute() {} };
    const ctx = vm.createContext({
        console, setTimeout, clearTimeout, setInterval() {}, AbortController, URLSearchParams,
        SUPABASE_URL: "http://db", SUPABASE_ANON_KEY: "k",
        sessionStorage: store, localStorage: store, navigator: {},
        location: { protocol: "http:" },
        window: { addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) },
        document: { addEventListener() {}, getElementById: () => null, documentElement: el,
                    querySelector: () => null, querySelectorAll: () => [] },
    });
    vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
    ctx.supabaseHeaders = () => ({});
    ctx.supabaseFetch = async (url, opts) => {
        if (url.includes("/rpc/")) { calls.push(JSON.parse(opts.body)); return reply([]); }
        if (url.includes("readings_1m")) return rollup;
        return reply([{ ts_unix: url.includes("asc") ? 5000 : 9000 }]);
    };
    return { ctx, calls, reply };
}

(async () => {
    const r = load().reply;
    // History starts at the per-minute table, not at the trimmed raw rows.
    assert.strictEqual((await load(r([{ ts_first: 100 }])).ctx.fetchReadingsBounds()).min, 100);
    // Not installed or empty: use the raw rows.
    assert.strictEqual((await load(r(null, 404)).ctx.fetchReadingsBounds()).min, 5000);
    assert.strictEqual((await load(r([])).ctx.fetchReadingsBounds()).min, 5000);

    // Short windows get at least 30 s per bucket; long ones are unchanged.
    const t = load(r([]));
    await t.ctx.fetchHistoryBuckets(0, 3600, 480);
    await t.ctx.fetchHistoryBuckets(0, 86400, 480);
    await t.ctx.fetchHistoryBuckets(0, 10, 480);
    assert.deepStrictEqual(t.calls.map((c) => c.p_buckets), [120, 480, 1]);

    // A reading stays "online" through a few missed 10 s uploads.
    const online = (age) => t.ctx.buildSnapshot(
        { ts_unix: Date.now() / 1000 - age }, null).system.online;
    assert.strictEqual(online(35), true);
    assert.strictEqual(online(60), false);
})().catch((e) => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "Node.js not available")
class WebHistoryTest(unittest.TestCase):
    def test_common_js(self):
        res = subprocess.run(["node", "-e", SCRIPT, COMMON_JS],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
