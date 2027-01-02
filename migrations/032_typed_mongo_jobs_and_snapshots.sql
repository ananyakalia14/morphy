begin;
-- Additive migration 032: typed mongo_read_v1 job isolation, dedicated worker
-- claim function, payload immutability, and server-owned MongoDB schema snapshots.
-- Does not alter existing sql_v1 or federation_v1 records or claims.

alter table morphy_private.query_jobs
  drop constraint query_jobs_supported_kind,
  add constraint query_jobs_supported_kind check (
    job_kind = 'sql_v1'
    or (job_kind = 'federation_v1' and key_version = 'job-aesgcm-v2')
    or (job_kind = 'mongo_read_v1' and key_version = 'mongo-job-aesgcm-v1')
  );

-- Typed MongoDB ciphertext and authorization bindings must never mutate in place.
create function morphy_private.guard_mongo_payload() returns trigger
language plpgsql set search_path='' as $$
begin
  if old.job_kind = 'mongo_read_v1' and
    (new.request_ciphertext, new.request_hash, new.idempotency_key_hash, new.key_version,
     new.plan_hash, new.policy_version, new.schema_version, new.max_result_bytes) is distinct from
    (old.request_ciphertext, old.request_hash, old.idempotency_key_hash, old.key_version,
     old.plan_hash, old.policy_version, old.schema_version, old.max_result_bytes) then
    raise exception 'MongoDB job payload is immutable' using errcode='23514';
  end if;
  return new;
end $$;

create trigger mongo_payload_immutable before update on morphy_private.query_jobs
  for each row execute function morphy_private.guard_mongo_payload();

-- Dedicated typed worker claim: strictly isolated from sql_v1 and federation_v1.
create function morphy_private.claim_mongo_job(w uuid)
returns setof morphy_private.query_jobs language sql set search_path='' as $$
  with candidate as (
    select j.id from morphy_private.query_jobs j
    where j.job_kind = 'mongo_read_v1'
      and j.key_version = 'mongo-job-aesgcm-v1'
      and j.state = 'QUEUED'
      and not j.cancel_requested
      and j.attempt < j.max_attempts
      and j.available_at <= clock_timestamp()
    order by j.available_at, j.created_at, j.id
    limit 1 for update of j skip locked
  )
  update morphy_private.query_jobs j
    set state = 'RUNNING',
        worker_id = w,
        attempt = attempt + 1,
        lease_epoch = lease_epoch + 1,
        lease_expires_at = clock_timestamp() + interval '30 seconds',
        updated_at = clock_timestamp()
  from candidate c
  where j.id = c.id
  returning j.*
$$;

-- Server-owned MongoDB schema snapshots (no client-supplied schemas at query time).
create table morphy_private.mongo_schema_snapshots (
  org_id uuid not null,
  database_id uuid not null,
  database_name text not null check (database_name ~ '^[A-Za-z_][A-Za-z0-9_]{0,63}$'),
  collections jsonb not null,
  snapshot_digest text not null check (snapshot_digest ~ '^[0-9a-f]{64}$'),
  revision bigint not null default 1 check (revision > 0),
  updated_by uuid not null references auth.users(id) on delete cascade,
  updated_at timestamptz not null default clock_timestamp(),
  primary key (org_id, database_id),
  foreign key (org_id, database_id) references public.target_databases(org_id, id) on delete cascade
);

create function morphy_private.guard_mongo_snapshot() returns trigger
language plpgsql set search_path='' as $$
declare
  col_key text;
  col_val jsonb;
  fld_key text;
  fld_val jsonb;
  col_count integer := 0;
  fld_count integer;
begin
  if jsonb_typeof(new.collections) <> 'object' then
    raise exception 'MongoDB snapshot collections must be a JSON object' using errcode='23514';
  end if;
  if lower(new.database_name) = 'system' or lower(new.database_name) like 'system.%' then
    raise exception 'System database names are forbidden' using errcode='23514';
  end if;
  for col_key, col_val in select key, value from jsonb_each(new.collections) loop
    col_count := col_count + 1;
    if col_count > 128 or col_key !~ '^[A-Za-z_][A-Za-z0-9_]{0,63}$'
       or lower(col_key) = 'system' or lower(col_key) like 'system.%' then
      raise exception 'Invalid MongoDB snapshot collection name' using errcode='23514';
    end if;
    if jsonb_typeof(col_val) <> 'object'
       or (col_val ->> 'type') is distinct from 'collection'
       or jsonb_typeof(col_val -> 'fields') <> 'object' then
      raise exception 'MongoDB snapshot entries must be physical collections with fields' using errcode='23514';
    end if;
    if exists (select 1 from jsonb_object_keys(col_val) k where k not in ('type', 'fields')) then
      raise exception 'Unknown MongoDB snapshot collection key' using errcode='23514';
    end if;
    fld_count := 0;
    for fld_key, fld_val in select key, value from jsonb_each(col_val -> 'fields') loop
      fld_count := fld_count + 1;
      if fld_count > 256 or fld_key !~ '^[A-Za-z_][A-Za-z0-9_]{0,63}$'
         or lower(fld_key) = 'system' or lower(fld_key) like 'system.%' then
        raise exception 'Invalid MongoDB snapshot field name' using errcode='23514';
      end if;
      if jsonb_typeof(fld_val) <> 'string'
         or (fld_val #>> '{}') not in ('string', 'bool', 'int', 'long') then
        raise exception 'Unsupported MongoDB snapshot BSON type' using errcode='23514';
      end if;
    end loop;
    if fld_count = 0 then
      raise exception 'MongoDB snapshot collection must declare at least one field' using errcode='23514';
    end if;
  end loop;
  if col_count = 0 then
    raise exception 'MongoDB snapshot must declare at least one collection' using errcode='23514';
  end if;
  return new;
end $$;

create trigger mongo_schema_snapshots_validate before insert or update
  on morphy_private.mongo_schema_snapshots
  for each row execute function morphy_private.guard_mongo_snapshot();

alter table morphy_private.mongo_schema_snapshots enable row level security;

revoke all on morphy_private.mongo_schema_snapshots from public, anon, authenticated;
revoke all on function
  morphy_private.guard_mongo_payload(),
  morphy_private.claim_mongo_job(uuid),
  morphy_private.guard_mongo_snapshot()
from public, anon, authenticated;

do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.mongo_schema_snapshots from service_role';
    execute 'revoke all on function morphy_private.guard_mongo_payload(), morphy_private.claim_mongo_job(uuid), morphy_private.guard_mongo_snapshot() from service_role';
  end if;
end $$;
commit;
