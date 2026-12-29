-- ============================================================
-- solis-monitor: Supabase schema
-- Run this in the Supabase SQL Editor (Dashboard > SQL > New query).
-- It creates the tables the laptop syncs to and the website reads from.
--
-- PRIVATE BY DEFAULT: this file never gives the public (anon) key access.
-- auth_lockdown.sql then lets the signed-in PIN user read. Safe to re-run at
-- any time; it does not undo auth_lockdown.sql.
-- ============================================================

-- Readings table: one row per sync (~every 2 seconds).
create table if not exists public.readings (
    id bigint generated always as identity primary key,
    ts_unix double precision not null,
    ts_iso text not null,
    pv1_voltage double precision,
    pv1_current double precision,
    pv2_voltage double precision,
    pv2_current double precision,
    pv_power double precision,
    grid_voltage double precision,
    grid_frequency double precision,
    battery_voltage double precision,
    battery_current double precision,
    battery_power double precision,
    battery_soc double precision,
    battery_soh double precision,
    house_load double precision,
    backup_load double precision
);

-- Index for fast time-range queries (the History page).
create index if not exists readings_ts_idx on public.readings (ts_unix desc);

-- System identity table (single row, id=1): serial number, model, etc.
create table if not exists public.system_info (
    id integer primary key,
    serial_number text,
    inverter_model text,
    protocol_version integer,
    product_model integer,
    -- Battery pack capacity (kWh) measured by the laptop, used by the website
    -- for the "battery time left" estimate.
    battery_capacity_kwh double precision,
    updated_at timestamp with time zone default now()
);

-- Existing deployments: add the capacity column if it is missing.
alter table public.system_info add column if not exists battery_capacity_kwh double precision;

-- ============================================================
-- Row Level Security (RLS)
-- ============================================================
-- The laptop inserts with the service_role key (bypasses RLS).
-- The website reads as a signed-in user, allowed by auth_lockdown.sql.
-- With RLS on and no policy for anon, the public key can read nothing.

alter table public.readings enable row level security;
alter table public.system_info enable row level security;

-- Remove the public read policies that older versions of this file created.
drop policy if exists "readings public read" on public.readings;
drop policy if exists "system_info public read" on public.system_info;

-- Only the service role can write.
drop policy if exists "readings service write" on public.readings;
create policy "readings service write"
    on public.readings for insert to service_role
    with check (true);

drop policy if exists "system_info service write" on public.system_info;
create policy "system_info service write"
    on public.system_info for all to service_role
    using (true)
    with check (true);

-- ============================================================
-- Table grants
-- ============================================================
-- PostgREST requires the role to have table privileges in addition
-- to RLS policies. The laptop sync uses the service_role key, which
-- bypasses RLS but still needs explicit table grants to insert/update rows.
-- Supabase grants new tables to anon by default, so revoke that explicitly.

revoke all on public.readings from anon;
revoke all on public.system_info from anon;

grant usage on schema public to service_role;
grant select, insert, update, delete on public.readings to service_role;
grant select, insert, update, delete on public.system_info to service_role;

-- ============================================================
-- History bucketing function (full-history charts)
-- ============================================================
-- The raw table holds ~1.2M rows/month (one row every ~2s) and the
-- PostgREST API returns at most 1000 rows per request, so the History
-- page cannot page through the whole period. This function aggregates
-- the raw rows into a small, fixed number of time buckets in a single
-- request, while the raw data is kept in full.
--
-- Call with only p_buckets to bucket the entire dataset (earliest
-- record -> latest), or pass p_start/p_end for a specific range.
--
-- Example (Supabase REST):
--   POST /rest/v1/rpc/history_buckets   { "p_buckets": 480 }
--   POST /rest/v1/rpc/history_buckets   { "p_start": 0, "p_end": 1e12, "p_buckets": 168 }

-- Recreate from scratch: Postgres cannot change a function's OUT row type with
-- CREATE OR REPLACE, so a changed column list needs an explicit DROP first.
drop function if exists public.history_buckets(double precision, double precision, integer);

create or replace function public.history_buckets(
    p_start double precision default null,
    p_end double precision default null,
    p_buckets integer default 240
)
returns table (
    bucket_ts double precision,
    samples bigint,
    grid_seconds double precision,
    pv_power double precision,
    pv1_voltage double precision,
    pv1_current double precision,
    pv2_voltage double precision,
    pv2_current double precision,
    grid_voltage double precision,
    grid_frequency double precision,
    battery_voltage double precision,
    battery_current double precision,
    battery_power double precision,
    battery_soc double precision,
    battery_soh double precision,
    house_load double precision,
    backup_load double precision,
    pv_power_max double precision
)
language sql
stable
as $$
    with bounds as (
        select
            coalesce(p_start, (select min(ts_unix) from public.readings)) as s,
            coalesce(p_end,   (select max(ts_unix) from public.readings)) as e,
            greatest(coalesce(p_buckets, 240), 1)::double precision as n
    ),
    b as (
        select
            least(
                floor((r.ts_unix - bounds.s)
                      / ((bounds.e - bounds.s) / bounds.n)),
                bounds.n - 1
            ) as bucket,
            r.ts_unix,
            r.pv_power, r.pv1_voltage, r.pv1_current,
            r.pv2_voltage, r.pv2_current,
            r.grid_voltage, r.grid_frequency,
            r.battery_voltage, r.battery_current, r.battery_power,
            r.battery_soc, r.battery_soh,
            r.house_load, r.backup_load
        from public.readings r, bounds
        where bounds.e > bounds.s
          and r.ts_unix >= bounds.s
          and r.ts_unix <= bounds.e
    )
    select
        min(b.ts_unix)                                    as bucket_ts,
        count(*)::bigint                                  as samples,
        -- grid-connected fraction x the time actually covered by this
        -- bucket's samples (span + one sample interval), so a sparse or
        -- partial bucket is not credited a full nominal width.
        avg(case when b.grid_voltage >= 50
                 then 1.0::double precision else 0.0::double precision end)
            * (max(b.ts_unix) - min(b.ts_unix))
            * (case when count(*) > 1
                    then count(*)::double precision / (count(*) - 1)
                    else 0 end)                           as grid_seconds,
        avg(b.pv_power)                                   as pv_power,
        avg(b.pv1_voltage)                                as pv1_voltage,
        avg(b.pv1_current)                                as pv1_current,
        avg(b.pv2_voltage)                                as pv2_voltage,
        avg(b.pv2_current)                                as pv2_current,
        avg(b.grid_voltage)                               as grid_voltage,
        avg(b.grid_frequency)                             as grid_frequency,
        avg(b.battery_voltage)                            as battery_voltage,
        avg(b.battery_current)                            as battery_current,
        avg(b.battery_power)                              as battery_power,
        avg(b.battery_soc)                                as battery_soc,
        avg(b.battery_soh)                                as battery_soh,
        avg(b.house_load)                                 as house_load,
        avg(b.backup_load)                                as backup_load,
        max(b.pv_power)                                   as pv_power_max
    from b
    group by b.bucket
    order by b.bucket;
$$;

-- The function was just recreated, so its default PUBLIC/anon EXECUTE is back.
revoke execute on function
    public.history_buckets(double precision, double precision, integer)
    from public, anon;
grant execute on function
    public.history_buckets(double precision, double precision, integer)
    to authenticated, service_role;

-- A full-month aggregation scans ~1.2M rows, which can exceed the default
-- 3s API statement timeout. Give this function a longer budget (it only
-- runs on demand when a large History range is opened) and allow parallel
-- aggregation workers.
alter function public.history_buckets(double precision, double precision, integer)
    set statement_timeout = '25s';
alter function public.history_buckets(double precision, double precision, integer)
    set max_parallel_workers_per_gather = 4;

-- Reload the PostgREST schema cache so the new function is callable
-- immediately from the website.
notify pgrst, 'reload schema';


-- ============================================================
-- Sync heartbeat + daily energy rollups
-- ============================================================
-- Written by the laptop (service_role), read by the signed-in website.

-- Single-row heartbeat: lets the site tell "inverter offline" from
-- "laptop/cloud sync dead".
create table if not exists public.sync_status (
    id integer primary key,
    laptop_host text,
    last_sync_unix double precision,
    last_sync_iso text,
    last_error text,
    error_count integer default 0,
    active_alerts jsonb default '[]'::jsonb,
    updated_at timestamp with time zone default now()
);

-- One row per day: powers fast period summaries and long-range charts.
create table if not exists public.daily_energy (
    day date primary key,
    solar_kwh double precision,
    consumption_kwh double precision,
    battery_charge_kwh double precision,
    battery_discharge_kwh double precision,
    grid_import_kwh double precision,
    grid_export_kwh double precision,
    samples bigint,
    updated_at timestamp with time zone default now()
);

alter table public.sync_status  enable row level security;
alter table public.daily_energy enable row level security;

drop policy if exists "sync_status public read" on public.sync_status;
drop policy if exists "sync_status service write" on public.sync_status;
create policy "sync_status service write"
    on public.sync_status for all to service_role using (true) with check (true);

drop policy if exists "daily_energy public read" on public.daily_energy;
drop policy if exists "daily_energy service write" on public.daily_energy;
create policy "daily_energy service write"
    on public.daily_energy for all to service_role using (true) with check (true);

revoke all on public.sync_status  from anon;
revoke all on public.daily_energy from anon;

grant select, insert, update, delete on public.sync_status  to service_role;
grant select, insert, update, delete on public.daily_energy to service_role;

notify pgrst, 'reload schema';
