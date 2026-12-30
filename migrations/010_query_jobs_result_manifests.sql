begin;
-- Internal durable jobs. No Data API access, no credentials or plaintext SQL.
create table morphy_private.query_jobs (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null,
  database_id uuid not null,
  actor_id uuid not null,
  idempotency_key_hash text not null check (idempotency_key_hash ~ '^[0-9a-f]{64}$'),
  request_hash text not null check (request_hash ~ '^[0-9a-f]{64}$'),
  request_ciphertext bytea not null check (octet_length(request_ciphertext) between 29 and 131072),
  key_version text not null check (length(key_version) between 1 and 64),
  plan_hash text not null check (plan_hash ~ '^[0-9a-f]{64}$'),
  policy_version text not null check (policy_version ~ '^[0-9a-f]{64}$'),
  schema_version text not null check (schema_version ~ '^[0-9a-f]{64}$'),
  state text not null default 'QUEUED' check (state in ('QUEUED','RUNNING','SUCCEEDED','FAILED','CANCELLED')),
  attempt integer not null default 0,
  max_attempts integer not null default 3 check (max_attempts between 1 and 3),
  lease_epoch bigint not null default 0 check (lease_epoch >= 0),
  worker_id uuid,
  lease_expires_at timestamptz,
  cancel_requested boolean not null default false,
  max_result_bytes integer not null default 10485760 check (max_result_bytes between 1 and 10485760),
  error_code text check (error_code in ('PLAN_STALE','POLICY_DENIED','ADAPTER_UNAVAILABLE','ADAPTER_ERROR','LIMIT_EXCEEDED','STORAGE_ERROR','LEASE_EXPIRED','CANCELLED')),
  created_at timestamptz not null default clock_timestamp(),
  available_at timestamptz not null default clock_timestamp(),
  updated_at timestamptz not null default clock_timestamp(),
  finished_at timestamptz,
  foreign key(org_id,database_id) references public.target_databases(org_id,id) on delete cascade,
  unique(org_id,actor_id,idempotency_key_hash),
  unique(org_id,id),
  check (attempt between 0 and max_attempts),
  check ((state='RUNNING') = (worker_id is not null and lease_expires_at is not null)),
  check (state='RUNNING' or (worker_id is null and lease_expires_at is null)),
  check ((state in ('SUCCEEDED','FAILED','CANCELLED')) = (finished_at is not null)),
  check ((state in ('FAILED','CANCELLED')) = (error_code is not null))
);
create index query_jobs_ready on morphy_private.query_jobs(available_at,created_at,id) where state='QUEUED';
create index query_jobs_dead on morphy_private.query_jobs(lease_expires_at,id) where state='RUNNING';
create index query_jobs_actor on morphy_private.query_jobs(org_id,actor_id,created_at desc);
create table morphy_private.result_manifests (
  job_id uuid primary key,
  org_id uuid not null,
  lease_epoch bigint not null check (lease_epoch > 0),
  object_key text not null unique check (object_key ~ '^results/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}[.]enc$'),
  plaintext_sha256 text not null check (plaintext_sha256 ~ '^[0-9a-f]{64}$'),
  ciphertext_sha256 text not null check (ciphertext_sha256 ~ '^[0-9a-f]{64}$'),
  plaintext_bytes integer not null check (plaintext_bytes between 0 and 10485760),
  ciphertext_bytes integer not null check (ciphertext_bytes between 28 and 10485788 and ciphertext_bytes=plaintext_bytes+28),
  content_type text not null check (content_type in ('application/json','text/csv','application/vnd.apache.parquet')),
  key_version text not null check (length(key_version) between 1 and 64),
  created_at timestamptz not null default clock_timestamp(),
  expires_at timestamptz not null,
  foreign key(org_id,job_id) references morphy_private.query_jobs(org_id,id) on delete cascade,
  check (expires_at>created_at and expires_at<=created_at+interval '24 hours')
);
create index result_manifests_expiry on morphy_private.result_manifests(expires_at);
alter table morphy_private.query_jobs enable row level security;
alter table morphy_private.result_manifests enable row level security;
revoke all on morphy_private.query_jobs,morphy_private.result_manifests from public,anon,authenticated;

-- All routines are internal SECURITY INVOKER, available to DB owner only.
-- Identity and policy must be verified by trusted server at every submission.
create function morphy_private.enqueue_query_job(
  o uuid,d uuid,a uuid, idem text, req text, payload bytea, kv text,
  plan text, policy text, schema_hash text, byte_limit integer default 10485760
) returns morphy_private.query_jobs language plpgsql set search_path='' as $$
declare j morphy_private.query_jobs;
begin
  if not exists(select 1 from public.memberships m where m.org_id=o and m.user_id=a) then
    raise exception 'Membership required' using errcode='42501';
  end if;
  insert into morphy_private.query_jobs(org_id,database_id,actor_id,idempotency_key_hash,request_hash,
    request_ciphertext,key_version,plan_hash,policy_version,schema_version,max_result_bytes)
    values(o,d,a,idem,req,payload,kv,plan,policy,schema_hash,byte_limit)
    on conflict(org_id,actor_id,idempotency_key_hash) do nothing returning * into j;
  if found then
    insert into public.audit_events(org_id,actor_id,action,subject_id) values(o,a,'job.enqueued',j.id);
  else
    select * into strict j from morphy_private.query_jobs
      where org_id=o and actor_id=a and idempotency_key_hash=idem;
    if j.request_hash<>req or j.database_id<>d then
      raise exception 'Idempotency conflict' using errcode='23505';
    end if;
  end if;
  return j;
end $$;

create function morphy_private.claim_query_job(w uuid) returns setof morphy_private.query_jobs
language sql set search_path='' as $$
  with candidate as (
    select id from morphy_private.query_jobs
    where state='QUEUED' and not cancel_requested and attempt<max_attempts
      and available_at<=clock_timestamp()
    order by available_at,created_at,id limit 1 for update skip locked
  )
  update morphy_private.query_jobs j set state='RUNNING',worker_id=w,
    attempt=attempt+1,lease_epoch=lease_epoch+1,
    lease_expires_at=clock_timestamp()+interval '30 seconds',updated_at=clock_timestamp()
    from candidate c where j.id=c.id returning j.*
$$;

create function morphy_private.heartbeat_query_job(jid uuid,w uuid,epoch bigint) returns boolean
language plpgsql set search_path='' as $$
begin
  update morphy_private.query_jobs set lease_expires_at=clock_timestamp()+interval '30 seconds',
    updated_at=clock_timestamp()
    where id=jid and state='RUNNING' and worker_id=w and lease_epoch=epoch
      and lease_expires_at>clock_timestamp() and not cancel_requested;
  return found;
end $$;

-- Cancellation is scoped to original actor and org. API must reauthorize first.
create function morphy_private.cancel_query_job(jid uuid,o uuid,a uuid) returns boolean
language plpgsql set search_path='' as $$
begin
  update morphy_private.query_jobs set cancel_requested=true,
    state=case when state='QUEUED' then 'CANCELLED' else state end,
    error_code=case when state='QUEUED' then 'CANCELLED' else null end,
    finished_at=case when state='QUEUED' then clock_timestamp() else null end,
    updated_at=clock_timestamp()
    where id=jid and org_id=o and actor_id=a and state in ('QUEUED','RUNNING');
  return found;
end $$;

-- Only ADAPTER_UNAVAILABLE retries; cancelled takes precedence.
create function morphy_private.fail_query_job(jid uuid,w uuid,epoch bigint,code text) returns boolean
language plpgsql set search_path='' as $$
declare j morphy_private.query_jobs; next_state text;
begin
  select * into j from morphy_private.query_jobs where id=jid for update;
  if not found or j.state<>'RUNNING' or j.worker_id<>w or j.lease_epoch<>epoch
      or j.lease_expires_at<=clock_timestamp() then return false; end if;
  if j.cancel_requested or code='CANCELLED' then next_state='CANCELLED';
  elsif code='ADAPTER_UNAVAILABLE' and j.attempt<j.max_attempts then next_state='QUEUED';
  else next_state='FAILED'; end if;
  update morphy_private.query_jobs set state=next_state,worker_id=null,lease_expires_at=null,
    error_code=case when next_state='QUEUED' then null when next_state='CANCELLED' then 'CANCELLED' else code end,
    available_at=case when next_state='QUEUED' then clock_timestamp()+make_interval(secs=>power(2,j.attempt)::integer) else available_at end,
    finished_at=case when next_state='QUEUED' then null else clock_timestamp() end,
    updated_at=clock_timestamp() where id=jid;
  insert into public.audit_events(org_id,actor_id,action,subject_id)
    values(j.org_id,(select id from public.profiles where id=j.actor_id),'job.'||lower(next_state),jid);
  return true;
end $$;

-- Each publication is transactionally fenced. Worker must independently
-- delete its own uncommitted object if this returns false; never another key.
create function morphy_private.publish_query_result(
  jid uuid,w uuid,epoch bigint,obj text,plain_sha text,cipher_sha text,
  plain_bytes integer,cipher_bytes integer,mime text,kv text,expiry timestamptz
) returns boolean language plpgsql set search_path='' as $$
declare j morphy_private.query_jobs;
begin
  select * into j from morphy_private.query_jobs where id=jid for update;
  if not found or j.state<>'RUNNING' or j.worker_id<>w or j.lease_epoch<>epoch
      or j.lease_expires_at<=clock_timestamp() or j.cancel_requested then return false; end if;
  if plain_bytes>j.max_result_bytes then raise exception 'Result exceeds limit'; end if;
  insert into morphy_private.result_manifests(job_id,org_id,lease_epoch,object_key,
      plaintext_sha256,ciphertext_sha256,plaintext_bytes,ciphertext_bytes,content_type,key_version,expires_at)
    values(jid,j.org_id,epoch,obj,plain_sha,cipher_sha,plain_bytes,cipher_bytes,mime,kv,expiry);
  update morphy_private.query_jobs set state='SUCCEEDED',worker_id=null,lease_expires_at=null,
    finished_at=clock_timestamp(),updated_at=clock_timestamp() where id=jid;
  insert into public.audit_events(org_id,actor_id,action,subject_id)
    values(j.org_id,(select id from public.profiles where id=j.actor_id),'job.succeeded',jid);
  return true;
end $$;

create function morphy_private.reclaim_query_jobs() returns integer language plpgsql set search_path='' as $$
declare count_rows integer;
begin
  with expired as (
    select id from morphy_private.query_jobs where state='RUNNING' and lease_expires_at<=clock_timestamp()
    order by lease_expires_at,id limit 100 for update skip locked
  )
  update morphy_private.query_jobs j set
    state=case when cancel_requested then 'CANCELLED' when attempt>=max_attempts then 'FAILED' else 'QUEUED' end,
    error_code=case when cancel_requested then 'CANCELLED' when attempt>=max_attempts then 'LEASE_EXPIRED' else null end,
    finished_at=case when cancel_requested or attempt>=max_attempts then clock_timestamp() else null end,
    available_at=clock_timestamp(),updated_at=clock_timestamp(),worker_id=null,lease_expires_at=null
    from expired e where j.id=e.id;
  get diagnostics count_rows=row_count;
  return count_rows;
end $$;

do $$
declare fn regprocedure;
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.query_jobs,morphy_private.result_manifests from service_role';
  end if;
  for fn in select p.oid::regprocedure from pg_proc p join pg_namespace n on n.oid=p.pronamespace
    where n.nspname='morphy_private' and p.proname in ('enqueue_query_job','claim_query_job',
      'heartbeat_query_job','cancel_query_job','fail_query_job','publish_query_result','reclaim_query_jobs')
  loop
    execute format('revoke all on function %s from public,anon,authenticated',fn);
    if exists(select 1 from pg_roles where rolname='service_role') then
      execute format('revoke all on function %s from service_role',fn);
    end if;
  end loop;
end $$;
commit;


