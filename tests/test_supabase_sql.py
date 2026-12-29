"""Run the Supabase SQL files on a throwaway local Postgres.

Needs Docker and the postgres:17-alpine image (`docker pull postgres:17-alpine`);
skipped otherwise. The container has no network and is removed afterwards, so
the real Supabase project is never involved.
"""

import os
import subprocess
import time
import unittest
import uuid

IMAGE = "postgres:17-alpine"
SQL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "supabase")
SETUP = ("schema.sql", "rollup.sql", "relay.sql", "auth_lockdown.sql", "lifetime.sql")

# What Supabase provides: roles, auth, wide-open default grants, pg_cron.
SUPABASE_STUB = """
create role anon; create role authenticated; create role service_role bypassrls;
grant usage on schema public to anon, authenticated, service_role;
alter default privileges in schema public grant all on tables to anon, authenticated, service_role;
alter default privileges in schema public grant execute on functions to anon, authenticated, service_role;
create schema auth;
grant usage on schema auth to anon, authenticated, service_role;
create table auth.users (id uuid primary key, email text);
insert into auth.users values
  ('00000000-0000-0000-0000-000000000001', 'viewer@solis-monitor.local'),
  ('00000000-0000-0000-0000-000000000002', 'stranger@example.com');
create function auth.uid() returns uuid language sql stable as
  $$ select nullif(current_setting('test.uid', true), '')::uuid $$;
create schema cron;
create table cron.job (jobname text primary key, schedule text, command text);
create function cron.schedule(text, text, text) returns bigint language sql as
  $$ insert into cron.job values ($1, $2, $3)
     on conflict (jobname) do update set command = excluded.command;
     select 1::bigint $$;
"""

# The public access that older versions of the setup files created.
LEGACY_PUBLIC = """
create policy "readings public read" on public.readings for select using (true);
create policy relay_control_read on public.relay_control
  for select to anon, authenticated using (true);
create policy relay_control_write on public.relay_control
  for update to anon, authenticated using (true) with check (true);
create policy relay_config_write on public.relay_config
  for update to anon, authenticated using (true) with check (true);
grant select on public.readings to anon;
grant select, update on public.relay_control to anon;
grant update (on_soc, off_soc, enabled, requested_by) on public.relay_config to anon;
grant execute on function public.history_buckets(double precision, double precision, integer) to anon;
"""

VIEWER = ("set role authenticated; "
          "set test.uid = '00000000-0000-0000-0000-000000000001'; ")
STRANGER = ("set role authenticated; "
            "set test.uid = '00000000-0000-0000-0000-000000000002'; ")


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], capture_output=True, text=True, **kwargs)


def image_available():
    try:
        return docker("image", "inspect", IMAGE, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@unittest.skipUnless(image_available(), f"Docker image {IMAGE} not available")
class SupabaseSqlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = "solis-sql-test-" + uuid.uuid4().hex[:8]
        res = docker("run", "-d", "--rm", "--pull", "never", "--network", "none",
                     "--name", cls.name, "--memory", "384m",
                     "--memory-swap", "384m", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", IMAGE)
        if res.returncode:
            raise RuntimeError(res.stderr)
        cls.addClassCleanup(docker, "rm", "-f", "-v", cls.name)
        # TCP answers only once the image's own setup phase has finished.
        for _ in range(120):
            if docker("exec", cls.name, "psql", "-h", "127.0.0.1", "-U", "postgres",
                      "-c", "select 1").returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Postgres did not start")

    def setUp(self):
        self.db = "t" + uuid.uuid4().hex[:8]
        docker("exec", self.name, "psql", "-U", "postgres", "-c",
               "drop role if exists anon, authenticated, service_role")
        self.run_sql(f"create database {self.db}", db="postgres")
        self.addCleanup(self.drop_db)
        self.run_sql(SUPABASE_STUB)

    def drop_db(self):
        self.run_sql(f"drop database {self.db}", db="postgres")
        self.run_sql("drop role anon, authenticated, service_role", db="postgres")

    def psql(self, sql, db=None):
        return docker("exec", "-i", self.name, "psql", "-U", "postgres", "-qAtX",
                      "-v", "ON_ERROR_STOP=1", "-d", db or self.db, input=sql)

    def run_sql(self, sql, db=None):
        res = self.psql(sql, db)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout.strip()

    def load(self, *files):
        for name in files:
            with open(os.path.join(SQL_DIR, name), encoding="utf-8") as fh:
                sql = fh.read()
            # pg_cron is stubbed above.
            self.run_sql(sql.replace("create extension if not exists pg_cron;", ""))

    def denied(self, sql):
        res = self.psql(sql)
        self.assertNotEqual(res.returncode, 0, f"allowed: {sql}")
        self.assertIn("permission denied", res.stderr)

    def add_readings(self, days, step):
        """`days` of readings ending now, one every `step` seconds."""
        self.run_sql(f"""
            insert into public.readings (ts_unix, ts_iso, pv_power, grid_voltage)
            select t, 'x', 100, 230 from generate_series(
                extract(epoch from now()) - {days} * 86400,
                extract(epoch from now()), {step}) t""")

    # ---- access --------------------------------------------------------
    def assert_private(self):
        tables = self.run_sql("select tablename from pg_tables "
                              "where schemaname = 'public'").split()
        self.assertGreater(len(tables), 5)
        for table in tables:
            self.denied(f"set role anon; select * from public.{table}")
        self.denied("set role anon; update public.relay_control set desired_state = 'on'")
        self.denied("set role anon; update public.relay_config set enabled = false")
        for fn in ("history_buckets", "history_buckets_fast"):
            self.denied(f"set role anon; select * from public.{fn}(0, 1, 1)")
        for role in ("anon", "authenticated"):
            self.denied(f"set role {role}; select public.readings_rollup_refresh(0, 1)")

    def assert_viewer_works(self):
        count = "select count(*) from public.readings"
        self.assertNotEqual(self.run_sql(VIEWER + count), "0")
        self.assertEqual(self.run_sql(STRANGER + count), "0")
        change = ("update public.relay_control set desired_state = 'off' "
                  "returning desired_state")
        self.assertEqual(self.run_sql(VIEWER + change), "off")
        self.assertEqual(self.run_sql(STRANGER + change), "")
        self.assertEqual(self.run_sql(
            VIEWER + "update public.relay_config set on_soc = 9 returning on_soc"), "9")
        self.run_sql(VIEWER + "select * from public.history_buckets_fast(null, null, 10)")
        self.denied(VIEWER + "delete from public.readings")

    def test_rerunning_setup_files_keeps_the_lock(self):
        self.load(*SETUP)
        self.add_readings(1, 600)
        self.assert_private()
        self.assert_viewer_works()
        for name in SETUP:
            with self.subTest(rerun=name):
                self.load(name)
                self.assert_private()
                self.assert_viewer_works()

    def test_private_even_before_the_lockdown_file(self):
        self.load("schema.sql", "rollup.sql", "relay.sql")
        self.assert_private()
        self.run_sql("set role service_role; "
                     "insert into public.readings (ts_unix, ts_iso) values (1, 'x')")

    def test_setup_files_close_access_opened_by_old_versions(self):
        self.load("schema.sql", "rollup.sql", "relay.sql")
        self.run_sql(LEGACY_PUBLIC)
        self.load("schema.sql", "rollup.sql", "relay.sql")
        self.assert_private()

    # ---- retention -----------------------------------------------------
    HISTORY = ("select count(*), sum(samples), sum(pv_power_sum) "
               "from public.readings_1m")

    def test_retention_trims_raw_rows_but_keeps_history(self):
        self.load(*SETUP)
        self.add_readings(30, 60)
        before = self.run_sql(self.HISTORY)
        recent = ("select count(*), min(id), max(id) from public.readings where "
                  "ts_unix >= extract(epoch from now()) - 13.9 * 86400")
        recent_before = self.run_sql(recent)

        self.load("retention.sql")
        self.assertEqual(self.run_sql(self.HISTORY), before)
        self.assertEqual(self.run_sql(recent), recent_before)
        age = float(self.run_sql("select (extract(epoch from now()) - min(ts_unix)) "
                                 "/ 86400 from public.readings"))
        self.assertAlmostEqual(age, 14, delta=0.01)
        self.assertEqual(self.run_sql("select count(*) from cron.job"), "1")
        self.assert_private()
        self.assert_viewer_works()

        # Uploads continue and still reach the per-minute history.
        self.run_sql("insert into public.readings (ts_unix, ts_iso) "
                     "values (extract(epoch from now()) + 120, 'x')")
        self.assertEqual(self.run_sql("select samples from public.readings_1m "
                                      "order by bucket_ts desc limit 1"), "1")
        # Re-running either file changes nothing.
        after = self.run_sql(self.HISTORY)
        self.load("retention.sql", "rollup.sql")
        self.assertEqual(self.run_sql(self.HISTORY), after)

    def test_charts_still_cover_trimmed_dates(self):
        self.load(*SETUP)
        self.add_readings(30, 60)
        self.load("retention.sql")
        ago = "extract(epoch from now())::float8 - {} * 86400"
        for name, start, end, buckets in (
                ("one old day", ago.format(25), ago.format(24), 480),
                ("15 old minutes", ago.format(25), ago.format(25) + " + 900", 480),
                ("across the cutoff", ago.format(15), ago.format(13), 480),
                ("last 30 days", ago.format(30), ago.format(0), 480),
                ("everything", "null", "null", 900)):
            with self.subTest(name):
                rows, samples = self.run_sql(
                    "select count(*), sum(samples) from public.history_buckets_fast("
                    f"{start}, {end}, {buckets})").split("|")
                span = {"one old day": 1440, "15 old minutes": 15,
                        "across the cutoff": 2880}.get(name, 43200)
                self.assertAlmostEqual(int(samples), span, delta=3)
                self.assertGreaterEqual(int(rows), min(buckets, 15) - 1)

    def test_daily_purge(self):
        self.load(*SETUP)
        self.load("retention.sql")
        self.add_readings(16, 60)
        before = self.run_sql(self.HISTORY)
        # One minute that the history does not fully cover must survive.
        self.run_sql("update public.readings_1m set samples = 99 where bucket_ts = "
                     "(select min(bucket_ts) + 600 from public.readings_1m)")
        removed = int(self.run_sql("select public.purge_old_readings(14)"))
        self.assertAlmostEqual(removed, 2 * 1440 - 1, delta=2)
        self.assertEqual(self.run_sql(
            "select count(*) from public.readings "
            "where ts_unix < extract(epoch from now()) - 15 * 86400"), "1")
        self.assertEqual(self.run_sql(self.HISTORY).split("|")[0], before.split("|")[0])
        self.assertNotEqual(self.psql("select public.purge_old_readings(1)").returncode, 0)
        for role in ("anon", "authenticated"):
            self.denied(f"set role {role}; select public.purge_old_readings(14)")

    def test_retention_repairs_missing_history_first(self):
        self.load(*SETUP)
        self.add_readings(20, 60)
        before = self.run_sql(self.HISTORY)
        self.run_sql("delete from public.readings_1m where bucket_ts < "
                     "extract(epoch from now()) - 18 * 86400")
        self.load("retention.sql")
        self.assertEqual(self.run_sql(self.HISTORY), before)

    def test_retention_refuses_with_the_old_delete_trigger(self):
        self.load(*SETUP)
        self.add_readings(20, 600)
        self.run_sql("""
            drop trigger readings_rollup_touch on public.readings;
            create trigger readings_rollup_touch
              after insert or update or delete on public.readings
              for each row execute function public.readings_rollup_touch();""")
        count = "select count(*) from public.readings"
        before = self.run_sql(count)
        with open(os.path.join(SQL_DIR, "retention.sql"), encoding="utf-8") as fh:
            res = self.psql(fh.read())
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("rollup.sql first", res.stderr)
        self.assertEqual(self.run_sql(count), before)


if __name__ == "__main__":
    unittest.main()
