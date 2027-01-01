begin;
-- Structural foundation only: legacy SQL remains the ONLY enqueueable job kind.
-- No existing SQL ciphertext, key version, idempotency or result data is changed.
alter table morphy_private.query_jobs
  add column job_kind text not null default 'sql_v1',
  add constraint query_jobs_sql_only_until_typed_dispatch check (job_kind = 'sql_v1'),
  add constraint query_jobs_org_id_kind_unique unique(org_id,id,job_kind);

-- The kind-bound FK means no rows can attach to current SQL jobs. A future
-- reviewed migration must introduce atomic federation approval/enqueue and
-- exact two-source validation before relaxing the SQL-only constraint.
create table morphy_private.job_sources (
  org_id uuid not null,
  job_id uuid not null,
  job_kind text not null default 'federation_v1' check (job_kind = 'federation_v1'),
  source_role text not null check (source_role in ('left','right')),
  database_id uuid not null,
  dialect text not null check (dialect in ('postgres','sqlite')),
  source_schema text,
  policy_digest text not null check (policy_digest ~ '^[0-9a-f]{64}$'),
  schema_digest text not null check (schema_digest ~ '^[0-9a-f]{64}$'),
  credential_fingerprint text not null check (credential_fingerprint ~ '^[0-9a-f]{64}$'),
  compiled_plan_hash text not null check (compiled_plan_hash ~ '^[0-9a-f]{64}$'),
  compiler_version text not null check (compiler_version = 'plan-v2'),
  grant_revision bigint not null check (grant_revision > 0),
  primary key(org_id,job_id,source_role),
  unique(org_id,job_id,database_id),
  foreign key(org_id,job_id,job_kind)
    references morphy_private.query_jobs(org_id,id,job_kind) on delete cascade,
  foreign key(org_id,database_id) references public.target_databases(org_id,id),
  check ((dialect='postgres' and source_schema is not null and source_schema ~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$')
      or (dialect='sqlite' and source_schema is null))
);
create index job_sources_source_lookup on morphy_private.job_sources(org_id,database_id);
alter table morphy_private.job_sources enable row level security;
revoke all on morphy_private.job_sources from public,anon,authenticated;

-- Guard immutable identity fields and reject role/primary substitution.
create function morphy_private.guard_job_source() returns trigger
language plpgsql set search_path='' as $$
declare primary_id uuid;
begin
  if tg_op='UPDATE' then
    raise exception 'Job source is immutable' using errcode='23514';
  elsif tg_op='DELETE' then
    if exists(select 1 from morphy_private.query_jobs j
                where j.org_id=old.org_id and j.id=old.job_id) then
      raise exception 'Delete the entire job, not a source row' using errcode='23514';
    end if;
    return old;
  end if;
  select j.database_id into primary_id from morphy_private.query_jobs j
    where j.org_id=new.org_id and j.id=new.job_id and j.job_kind=new.job_kind;
  if not found or ((new.source_role='left') <> (new.database_id=primary_id)) then
    raise exception 'Job source binding invalid' using errcode='23514';
  end if;
  return new;
end $$;
create trigger job_sources_immutable before insert or update or delete
  on morphy_private.job_sources for each row execute function morphy_private.guard_job_source();

create function morphy_private.guard_typed_job_identity() returns trigger
language plpgsql set search_path='' as $$
begin
  if new.job_kind is distinct from old.job_kind or
     (old.job_kind <> 'sql_v1' and
       (new.id,new.org_id,new.actor_id,new.database_id) is distinct from
       (old.id,old.org_id,old.actor_id,old.database_id)) then
    raise exception 'Typed job identity is immutable' using errcode='23514';
  end if;
  return new;
end $$;
create trigger query_jobs_kind_immutable before update of job_kind,id,org_id,actor_id,database_id
  on morphy_private.query_jobs for each row execute function morphy_private.guard_typed_job_identity();

-- The source FK intentionally does not cascade a single source row. Instead,
-- deleting either source deletes the entire job first, retaining existing
-- result manifest deletion / reservation reclamation semantics. Invoked only
-- by the target-database delete; no public execute grant.
create function morphy_private.invalidate_jobs_for_deleted_source() returns trigger
language plpgsql security definer set search_path='' as $$
begin
  delete from morphy_private.query_jobs j using morphy_private.job_sources s
    where (j.org_id,j.id)=(s.org_id,s.job_id)
      and s.org_id=old.org_id and s.database_id=old.id;
  return old;
end $$;
create trigger target_database_typed_job_invalidation before delete on public.target_databases
  for each row execute function morphy_private.invalidate_jobs_for_deleted_source();

-- Old worker entry point must never claim a new-kind job, even during a future
-- rolling deploy. No new worker claim or enqueue entry point exists yet.
create or replace function morphy_private.claim_query_job(w uuid)
returns setof morphy_private.query_jobs language sql set search_path='' as $$
  with candidate as (
    select id from morphy_private.query_jobs
    where job_kind='sql_v1' and state='QUEUED' and not cancel_requested and attempt<max_attempts
      and available_at<=clock_timestamp()
    order by available_at,created_at,id limit 1 for update skip locked
  )
  update morphy_private.query_jobs j set state='RUNNING',worker_id=w,
    attempt=attempt+1,lease_epoch=lease_epoch+1,
    lease_expires_at=clock_timestamp()+interval '30 seconds',updated_at=clock_timestamp()
    from candidate c where j.id=c.id returning j.*
$$;

revoke all on function morphy_private.guard_job_source(),
  morphy_private.guard_typed_job_identity(),
  morphy_private.invalidate_jobs_for_deleted_source(),
  morphy_private.claim_query_job(uuid) from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.job_sources from service_role';
    execute 'revoke all on function morphy_private.guard_job_source(),
      morphy_private.guard_typed_job_identity(),
      morphy_private.invalidate_jobs_for_deleted_source(),
      morphy_private.claim_query_job(uuid) from service_role';
  end if;
end $$;
commit;
