"""
CLOUD SYNCER — STANDALONE MODE.

Reads the live inverter snapshot (via its OWN Modbus reader) and pushes
it to a Supabase cloud database every ~10 seconds.

NOTE: The S2-WL-ST logger allows only ONE Modbus TCP connection at a
time. Run EITHER this standalone script OR the web dashboard, not both.
The dashboard already runs an integrated cloud sync, so prefer:
    python run_dashboard.py
Use this standalone script only when the dashboard is not running.

Data flow:
    Inverter -> S2-WL-ST -> [this laptop: Modbus reader] -> Supabase
    -> Vercel website -> anyone online

Requirements:
    pip install -r requirements.txt

Configuration (environment variables, read from .env):
    SUPABASE_URL            e.g. https://abcdefgh.supabase.co
    SUPABASE_SERVICE_KEY    the "service_role" key (server-side only,
                            never expose to the website)

Run:
    python cloud_sync.py
"""

import time

from dashboard_app.config import CONFIG
from dashboard_app.modbus_layer import ModbusReader
from dashboard_app import cloud_sync as cs
from dashboard_app import normalize


def main():
    cs.load_env()
    url, key = cs.get_credentials()

    if not url or not key:
        print("=" * 56)
        print(" ERROR: Missing Supabase credentials.")
        print(" Create a .env file in this folder with:")
        print("   SUPABASE_URL=https://<project>.supabase.co")
        print("   SUPABASE_SERVICE_KEY=<your service_role key>")
        print("=" * 56)
        raise SystemExit(1)

    print("=" * 56)
    print(" SOLIS MONITOR — CLOUD SYNCER (STANDALONE)")
    print("=" * 56)
    print(f" Inverter:  {CONFIG['host']}:{CONFIG['port']}")
    print(f" Supabase:  {url}")
    print(f" Sync every {cs.SYNC_INTERVAL}s")
    print(" Press Ctrl+C to stop.")
    print()

    reader = ModbusReader()
    reader.start()

    sync_started = False
    last_read = None
    next_tick = time.monotonic()
    while True:
        try:
            raw, errors, read_at = reader.get_timed_snapshot()
            identification = reader.get_identification()
            snapshot = normalize.build_snapshot(raw, errors, identification)

            if not sync_started:
                cs.sync_system_info(snapshot, url, key)
                sync_started = True
                print(" System identity synced.")

            row = (None if read_at == last_read
                   else cs.build_upload_row(snapshot, read_at))
            if row is None:
                print("  inverter offline - nothing to upload")
            else:
                cs.supabase_post("readings", [row], url, key)
                last_read = read_at
                print(f"  [{row['ts_iso']}] pv={row['pv_power']} "
                      f"soc={row['battery_soc']} grid={row['grid_voltage']} "
                      f"load={row['house_load'] or row['backup_load']}")

        except KeyboardInterrupt:
            break
        except Exception as exc:
            print(f"  ! error: {type(exc).__name__}: {exc}")

        next_tick = cs.next_deadline(
            next_tick, cs.SYNC_INTERVAL, time.monotonic())
        delay = next_tick - time.monotonic()
        if delay > 0:
            time.sleep(delay)


if __name__ == "__main__":
    main()
