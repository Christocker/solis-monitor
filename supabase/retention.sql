-- ============================================================
-- Keep the cloud database under the Free plan's 500 MB
-- ============================================================
-- !! THIS PERMANENTLY DELETES ROWS FROM SUPABASE !!
--   deleted : raw readings older than 14 days
--   kept    : the last 14 days of raw readings, and the per-minute history
--             (readings_1m) for ALL dates, so long-range charts still work
-- The laptop's solis_history.db is not touched and keeps every raw reading.
--
-- Before running:
--   1. Deploy the current web/ (older versions would hide purged dates).
--   2. Run the current supabase/rollup.sql (this file checks that you did).
--
-- It refuses to delete anything the per-minute history does not fully cover.
-- Step 2 is all-or-nothing: on any error nothing is deleted. Uploads pause
-- while it runs. Safe to re-run.
-- ============================================================

set statement_timeout = '600s';

-- ------------------------------------------------------------
-- 1. Daily cleanup function (used by the schedule in step 3)
-- ------------------------------------------------------------
create or replace function public.purge_old_readings(p_days integer default 14)
returns bigint
language plpgsql
security definer
set search_path = public
as $$
declare
    cutoff double precision;
    removed bigint;
begin
    -- Charts read raw rows for windows up to 5 days, so never keep less.
    if p_days is null or p_days < 7 then
        raise exception 'purge_old_readings: keep at least 7 days';
    end if;
    -- A DELETE trigger would erase the per-minute history as well.
    if exists (select 1 from pg_trigger
                where tgrelid = 'public.readings'::regclass
                  and not tgisinternal and (tgtype & 8) <> 0) then
        raise exception 'run the current supabase/rollup.sql first';
    end if;

    cutoff := floor((extract(epoch from now()) - p_days * 86400.0) / 60) * 60;
    -- Only delete minutes that the per-minute history fully covers.
    with covered as (
        select r.minute
          from (select floor(ts_unix / 60) * 60 as minute, count(*) as n
                  from public.readings
                 where ts_unix < cutoff
                 group by 1) r
          join public.readings_1m m
            on m.bucket_ts = r.minute and m.samples = r.n
    )
    delete from public.readings d
     using covered c
     where d.ts_unix < cutoff
       and floor(d.ts_unix / 60) * 60 = c.minute;
    get diagnostics removed = row_count;
    return removed;
end;
$$;

revoke all on function public.purge_old_readings(integer)
    from public, anon, authenticated;

-- ------------------------------------------------------------
-- 2. One-time cleanup that also returns the disk space
-- ------------------------------------------------------------
-- A plain DELETE leaves the file its old size, so copy the recent rows aside,
-- TRUNCATE (frees the space immediately) and put them back.
do $$
declare
    cutoff double precision;
    m double precision;
    kept bigint;
    restored bigint;
begin
    if to_regclass('public.readings_1m') is null
       or exists (select 1 from pg_trigger
                   where tgrelid = 'public.readings'::regclass
                     and not tgisinternal and (tgtype & 8) <> 0)
       or not exists (select 1 from pg_trigger
                       where tgrelid = 'public.readings'::regclass
                         and tgname = 'readings_rollup_touch') then
        raise exception 'run the current supabase/rollup.sql first; nothing was deleted';
    end if;

    lock table public.readings in access exclusive mode;
    cutoff := floor((extract(epoch from now()) - 14 * 86400.0) / 60) * 60;
    if not exists (select 1 from public.readings where ts_unix < cutoff) then
        raise notice 'no raw readings older than 14 days; nothing to do';
        return;
    end if;

    -- Repair any minute the rollup is missing or has incomplete.
    for m in
        select r.minute
          from (select floor(ts_unix / 60) * 60 as minute, count(*) as n
                  from public.readings where ts_unix < cutoff group by 1) r
          left join public.readings_1m x on x.bucket_ts = r.minute
         where x.samples is distinct from r.n
    loop
        perform public.readings_rollup_refresh(m, m + 60);
    end loop;

    if exists (
        select 1
          from (select floor(ts_unix / 60) * 60 as minute, count(*) as n
                  from public.readings where ts_unix < cutoff group by 1) r
          left join public.readings_1m x on x.bucket_ts = r.minute
         where x.samples is distinct from r.n
    ) then
        raise exception 'per-minute history is incomplete; nothing was deleted';
    end if;

    create temp table _keep_readings on commit drop as
        select * from public.readings where ts_unix >= cutoff;
    select count(*) into kept from _keep_readings;

    truncate public.readings;

    -- The kept minutes are already in the rollup; skip rebuilding them.
    alter table public.readings disable trigger readings_rollup_touch;
    insert into public.readings overriding system value
        select * from _keep_readings order by ts_unix;
    get diagnostics restored = row_count;
    alter table public.readings enable trigger readings_rollup_touch;

    if restored <> kept then
        raise exception 'copy check failed; nothing was deleted';
    end if;
    raise notice 'kept % recent raw readings', kept;
end $$;

analyze public.readings;

-- ------------------------------------------------------------
-- 3. Repeat every day at 03:17 UTC
-- ------------------------------------------------------------
create extension if not exists pg_cron;
select cron.schedule('solis-purge-raw', '17 3 * * *',
                     'select public.purge_old_readings(14)');

notify pgrst, 'reload schema';

-- Check the result:
--   select pg_size_pretty(pg_database_size(current_database()));
--
-- If it is still large, compact the per-minute table. Run this line on its
-- own (it cannot run together with other statements):
--   vacuum full public.readings_1m;
--
-- Stop the daily cleanup:
--   select cron.unschedule('solis-purge-raw');
