begin;
-- Durable cross-worker reservations for uncommitted encrypted result objects.
-- Deliberately omits a cascading FK to query_jobs/organizations so cleanup
-- protection and deletion intent survive tenant, source, or job cascades.
create table morphy_private.result_artifact_reservations (
  object_key text primary key check (object_key ~ '^results/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}[.]enc$'),
  job_id uuid not null,
  worker_id uuid not null,
  lease_epoch bigint not null check (lease_epoch > 0),
  state text not null default 'RESERVED' check (state in ('RESERVED', 'PUBLISHED', 'CLEANUP_PENDING')),
  reserved_at timestamptz not null default clock_timestamp(),
  updated_at timestamptz not null default clock_timestamp(),
  unique (job_id, lease_epoch)
);
create index result_artifact_reservations_active
  on morphy_private.result_artifact_reservations(job_id, worker_id, lease_epoch)
  where state = 'RESERVED';
alter table morphy_private.result_artifact_reservations enable row level security;
revoke all on morphy_private.result_artifact_reservations from public, anon, authenticated;

-- Reserve a unique canonical object key strictly for the active lease holder.
create function morphy_private.reserve_result_artifact(
  obj text, jid uuid, w uuid, epoch bigint
) returns boolean language plpgsql set search_path='' as $$
declare j morphy_private.query_jobs;
begin
  select * into j from morphy_private.query_jobs where id = jid for update;
  if not found or j.state <> 'RUNNING' or j.worker_id <> w
      or j.lease_epoch <> epoch or j.lease_expires_at <= clock_timestamp()
      or j.cancel_requested then
    return false;
  end if;
  insert into morphy_private.result_artifact_reservations(object_key, job_id, worker_id, lease_epoch, state)
    values (obj, jid, w, epoch, 'RESERVED');
  return true;
exception when unique_violation then
  return false;
end $$;

-- Atomically bind result publication to the matching RESERVED row.
-- Stale or cancelled publications transition the reservation to CLEANUP_PENDING
-- and enqueue durable cleanup intent in result_cleanup_queue.
create function morphy_private.publish_reserved_result(
  jid uuid, w uuid, epoch bigint, obj text, plain_sha text, cipher_sha text,
  plain_bytes integer, cipher_bytes integer, mime text, kv text, expiry timestamptz
) returns boolean language plpgsql set search_path='' as $$
declare r morphy_private.result_artifact_reservations; ok boolean;
begin
  select * into r from morphy_private.result_artifact_reservations
    where object_key = obj for update;
  if not found or r.job_id <> jid or r.worker_id <> w
      or r.lease_epoch <> epoch or r.state <> 'RESERVED' then
    return false;
  end if;
  ok := morphy_private.publish_query_result(
    jid, w, epoch, obj, plain_sha, cipher_sha,
    plain_bytes, cipher_bytes, mime, kv, expiry
  );
  if ok then
    update morphy_private.result_artifact_reservations
      set state = 'PUBLISHED', updated_at = clock_timestamp()
      where object_key = obj;
    return true;
  end if;
  update morphy_private.result_artifact_reservations
    set state = 'CLEANUP_PENDING', updated_at = clock_timestamp()
    where object_key = obj;
  insert into morphy_private.result_cleanup_queue(object_key, job_id)
    values (obj, jid) on conflict (object_key) do nothing;
  return false;
end $$;

-- Explicitly release an uncommitted attempt reservation so the retention daemon
-- deletes its artifact reliably even if the worker crashes before unlink().
create function morphy_private.release_reserved_artifact(
  obj text, jid uuid, w uuid, epoch bigint
) returns boolean language plpgsql set search_path='' as $$
begin
  update morphy_private.result_artifact_reservations
    set state = 'CLEANUP_PENDING', updated_at = clock_timestamp()
    where object_key = obj and job_id = jid and worker_id = w
      and lease_epoch = epoch and state = 'RESERVED';
  if not found then
    return false;
  end if;
  insert into morphy_private.result_cleanup_queue(object_key, job_id)
    values (obj, jid) on conflict (object_key) do nothing;
  return true;
end $$;

-- Reclaim ONLY provably stopped uncommitted reservations (never age-only):
--   1. Parent job no longer exists (tenant/source/job cascade), OR
--   2. Parent job is no longer RUNNING on that exact (worker_id, lease_epoch), OR
--   3. Parent job's lease_expires_at <= clock_timestamp().
-- Active RESERVED uploads and PUBLISHED rows are never touched.
create function morphy_private.reclaim_stale_reservations(
  limit_rows integer default 50
) returns integer language plpgsql set search_path='' as $$
declare moved integer;
begin
  with stale as (
    select r.object_key, r.job_id
    from morphy_private.result_artifact_reservations r
    left join morphy_private.query_jobs j on j.id = r.job_id
    where r.state = 'RESERVED'
      and not exists (
        select 1 from morphy_private.result_manifests m
        where m.object_key = r.object_key
      )
      and (
        j.id is null
        or j.state <> 'RUNNING'
        or j.worker_id is distinct from r.worker_id
        or j.lease_epoch is distinct from r.lease_epoch
        or j.lease_expires_at <= clock_timestamp()
      )
    order by r.reserved_at, r.object_key
    limit greatest(1, least(coalesce(limit_rows, 50), 100))
    for update of r skip locked
  ), marked as (
    update morphy_private.result_artifact_reservations r
      set state = 'CLEANUP_PENDING', updated_at = clock_timestamp()
      from stale s
      where r.object_key = s.object_key
      returning r.object_key, r.job_id
  ), queued as (
    insert into morphy_private.result_cleanup_queue(object_key, job_id)
      select object_key, job_id from marked
      on conflict (object_key) do nothing
      returning 1
  )
  select count(*) into moved from marked;
  return moved;
end $$;

do $$
declare fn regprocedure;
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.result_artifact_reservations from service_role';
  end if;
  for fn in select p.oid::regprocedure from pg_proc p join pg_namespace n on n.oid=p.pronamespace
    where n.nspname='morphy_private' and p.proname in (
      'reserve_result_artifact',
      'publish_reserved_result',
      'release_reserved_artifact',
      'reclaim_stale_reservations'
    )
  loop
    execute format('revoke all on function %s from public,anon,authenticated', fn);
    if exists(select 1 from pg_roles where rolname='service_role') then
      execute format('revoke all on function %s from service_role', fn);
    end if;
  end loop;
end $$;
commit;
