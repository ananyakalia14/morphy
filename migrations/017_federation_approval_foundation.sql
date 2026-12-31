begin;
-- Private, disabled federation control plane. No public RPC/API or typed claim.
-- Grant changes and approval transitions serialize under the existing org lock.
create table morphy_private.federation_source_grants (
  org_id uuid not null,
  database_id uuid not null,
  enabled boolean not null default false,
  join_columns jsonb not null default '{}'::jsonb check (jsonb_typeof(join_columns)='object'),
  revision bigint not null default 1 check(revision>0),
  updated_at timestamptz not null default clock_timestamp(),
  primary key(org_id,database_id),
  foreign key(org_id,database_id) references public.target_databases(org_id,id) on delete cascade
);
create table morphy_private.federation_approvals (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null,
  actor_id uuid not null,
  snapshot_hash text not null check(snapshot_hash ~ '^[0-9a-f]{64}$'),
  left_database_id uuid not null,
  right_database_id uuid not null,
  left_table text not null check(left_table ~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$'),
  left_column text not null check(left_column ~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$'),
  right_table text not null check(right_table ~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$'),
  right_column text not null check(right_column ~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$'),
  left_revision bigint not null check(left_revision>0),
  right_revision bigint not null check(right_revision>0),
  created_at timestamptz not null,
  expires_at timestamptz not null,
  approved_at timestamptz,
  consumed_at timestamptz,
  consumed_job_id uuid unique,
  foreign key(org_id,actor_id) references public.memberships(org_id,user_id) on delete cascade,
  foreign key(org_id,left_database_id) references public.target_databases(org_id,id) on delete cascade,
  foreign key(org_id,right_database_id) references public.target_databases(org_id,id) on delete cascade,
  foreign key(org_id,consumed_job_id) references morphy_private.query_jobs(org_id,id) on delete cascade,
  check(left_database_id<>right_database_id),
  check(expires_at>created_at and expires_at<=created_at+interval '5 minutes'),
  check(approved_at is null or (approved_at>=created_at and approved_at<expires_at)),
  check((consumed_at is null)=(consumed_job_id is null)),
  check(consumed_at is null or (approved_at is not null and consumed_at>=approved_at and consumed_at<expires_at))
);
create index federation_approval_actor on morphy_private.federation_approvals(org_id,actor_id,expires_at);
create index federation_approval_expiry on morphy_private.federation_approvals(expires_at) where consumed_at is null;
alter table morphy_private.federation_source_grants enable row level security;
alter table morphy_private.federation_approvals enable row level security;
revoke all on morphy_private.federation_source_grants,morphy_private.federation_approvals from public,anon,authenticated;

-- Only the trusted server calls private routines after setting the identity
-- from authenticated claims. No caller-supplied actor parameter or client grant.
create function morphy_private.set_federation_source_grant(o uuid,d uuid,allow_source boolean,cols jsonb)
returns bigint language plpgsql set search_path='' as $$
declare entry record; n bigint; new_revision bigint;
begin
  perform morphy_private.require_admin(o);
  if not exists(select 1 from public.target_databases t where t.org_id=o and t.id=d and t.dialect in ('postgres','sqlite')) then
    raise exception 'Federation source unavailable' using errcode='42501';
  end if;
  if allow_source is null or jsonb_typeof(cols) is distinct from 'object'
    or octet_length(cols::text)>16384 then raise exception 'Invalid federation grant' using errcode='22023'; end if;
  select count(*) into n from jsonb_each(cols);
  if n>32 or (allow_source and n=0) or (not allow_source and n<>0) then
    raise exception 'Invalid federation grant' using errcode='22023';
  end if;
  for entry in select * from jsonb_each(cols) loop
    if entry.key !~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$' or jsonb_typeof(entry.value)<>'array' then
      raise exception 'Invalid federation grant' using errcode='22023';
    end if;
    n:=jsonb_array_length(entry.value);
    if n<1 or n>64 or exists(select 1 from jsonb_array_elements(entry.value) c
        where jsonb_typeof(c)<>'string' or (c#>>'{}') !~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$')
      or (select count(distinct c) from jsonb_array_elements(entry.value) c)<>n then
      raise exception 'Invalid federation grant' using errcode='22023';
    end if;
  end loop;
  insert into morphy_private.federation_source_grants(org_id,database_id,enabled,join_columns)
    values(o,d,allow_source,cols)
    on conflict(org_id,database_id) do update set enabled=excluded.enabled,join_columns=excluded.join_columns,
      revision=morphy_private.federation_source_grants.revision+1,updated_at=clock_timestamp()
    returning revision into new_revision;
  perform morphy_private.log(o,'federation.grant_changed',d);
  return new_revision;
end $$;

-- Local metadata gates only. The service must independently compare all
-- current policy/credential/schema/compiled-plan digests under the org lock.
create function morphy_private.check_federation_source(o uuid,d uuid,t text,c text,rev bigint)
returns void language plpgsql set search_path='' as $$
declare policy jsonb;
begin
  if auth.uid() is null or t is null or c is null or rev is null
    or not exists(select 1 from public.memberships m where m.org_id=o and m.user_id=auth.uid())
    or not exists(select 1 from morphy_private.federation_source_grants g
      join public.target_databases td on (td.org_id,td.id)=(g.org_id,g.database_id)
      where g.org_id=o and g.database_id=d and g.enabled and g.revision=rev
      and td.dialect in ('postgres','sqlite') and (g.join_columns->t) ? c) then
      raise exception 'Federation approval unavailable' using errcode='42501';
  end if;
  policy:=public.effective_permission(d);
  if coalesce(policy->>'mode','NONE') not in ('QUERY_ONLY','SCHEMA_EDIT')
    or not coalesce(((policy->'table_columns')->t) ? c,false) then
    raise exception 'Federation approval unavailable' using errcode='42501';
  end if;
end $$;

-- Record only a server-prepared hash and grant-bound join metadata. No SQL,
-- credentials, source rows or plan are persisted here. Preparation is NOT approval.
create function morphy_private.prepare_federation_approval(
  o uuid,snapshot text,l uuid,r uuid,lt text,lc text,rt text,rc text,lr bigint,rr bigint)
returns uuid language plpgsql set search_path='' as $$
declare approval uuid; now_at timestamptz;
begin
  perform 1 from public.organizations where id=o for update;
  if not found or l is null or r is null or l=r or snapshot is null or snapshot !~ '^[0-9a-f]{64}$' then
    raise exception 'Federation approval unavailable' using errcode='42501';
  end if;
  perform morphy_private.check_federation_source(o,l,lt,lc,lr);
  perform morphy_private.check_federation_source(o,r,rt,rc,rr);
  now_at:=clock_timestamp();
  -- Bound active preparations per actor; a server must also rate-limit
  -- preparation before reflection/network work.
  if (select count(*) from morphy_private.federation_approvals p
      where p.org_id=o and p.actor_id=auth.uid() and p.consumed_at is null and p.expires_at>now_at)>=20 then
    raise exception 'Federation approval limit reached' using errcode='54000';
  end if;
  insert into morphy_private.federation_approvals(org_id,actor_id,snapshot_hash,left_database_id,right_database_id,
      left_table,left_column,right_table,right_column,left_revision,right_revision,created_at,expires_at)
    values(o,auth.uid(),snapshot,l,r,lt,lc,rt,rc,lr,rr,now_at,now_at+interval '5 minutes')
    returning id into approval;
  perform morphy_private.log(o,'federation.prepared',approval);
  return approval;
end $$;

-- Lock ordering matches policy mutations. All failures of identity, grant,
-- expiry, and snapshot binding share one public-safe error.
create function morphy_private.lock_federation_approval(o uuid,pid uuid,snapshot text,need_approved boolean)
returns morphy_private.federation_approvals language plpgsql set search_path='' as $$
declare p morphy_private.federation_approvals;
begin
  perform 1 from public.organizations where id=o for update;
  if not found then raise exception 'Federation approval unavailable' using errcode='42501'; end if;
  select * into p from morphy_private.federation_approvals ap
    where ap.id=pid and ap.org_id=o and ap.actor_id=auth.uid() for update;
  if not found or snapshot is null or p.snapshot_hash<>snapshot or p.expires_at<=clock_timestamp()
    or p.consumed_at is not null or need_approved is null
    or (need_approved and p.approved_at is null) then
    raise exception 'Federation approval unavailable' using errcode='42501';
  end if;
  perform morphy_private.check_federation_source(o,p.left_database_id,p.left_table,p.left_column,p.left_revision);
  perform morphy_private.check_federation_source(o,p.right_database_id,p.right_table,p.right_column,p.right_revision);
  return p;
end $$;

create function morphy_private.approve_federation_snapshot(o uuid,pid uuid,snapshot text)
returns uuid language plpgsql set search_path='' as $$
declare p morphy_private.federation_approvals; now_at timestamptz;
begin
  p:=morphy_private.lock_federation_approval(o,pid,snapshot,false);
  now_at:=clock_timestamp();
  if p.approved_at is not null or p.expires_at<=now_at then
    raise exception 'Federation approval unavailable' using errcode='42501';
  end if;
  update morphy_private.federation_approvals set approved_at=now_at where id=pid;
  perform morphy_private.log(o,'federation.approved',pid);
  return pid;
end $$;

-- Internal atomic-enqueue primitive. Currently cannot succeed because
-- migration 016 forbids all new job kinds. A future server transaction must:
-- lock approved snapshot, recheck complete metadata, handle authorized exact
-- idempotency replay, insert the sealed typed job + exactly two source rows,
-- then call this function before commit; any failure rolls everything back.
create function morphy_private.consume_federation_approval(o uuid,pid uuid,snapshot text,jid uuid)
returns void language plpgsql set search_path='' as $$
declare p morphy_private.federation_approvals; now_at timestamptz;
begin
  p:=morphy_private.lock_federation_approval(o,pid,snapshot,true);
  if not exists(select 1 from morphy_private.query_jobs j where j.id=jid and j.org_id=o
      and j.actor_id=auth.uid() and j.job_kind='federation_v1' and j.key_version='job-aesgcm-v2'
      and j.plan_hash=snapshot and j.database_id=p.left_database_id and j.state='QUEUED')
    or (select count(*) from morphy_private.job_sources s where s.org_id=o and s.job_id=jid)<>2
    or not exists(select 1 from morphy_private.job_sources s where s.org_id=o and s.job_id=jid
      and s.source_role='left' and s.database_id=p.left_database_id and s.grant_revision=p.left_revision)
    or not exists(select 1 from morphy_private.job_sources s where s.org_id=o and s.job_id=jid
      and s.source_role='right' and s.database_id=p.right_database_id and s.grant_revision=p.right_revision) then
    raise exception 'Federation approval unavailable' using errcode='42501';
  end if;
  now_at:=clock_timestamp();
  if p.expires_at<=now_at then raise exception 'Federation approval unavailable' using errcode='42501'; end if;
  update morphy_private.federation_approvals set consumed_at=now_at,consumed_job_id=jid where id=pid;
  perform morphy_private.log(o,'federation.approval_consumed',pid);
end $$;

-- Bounded cleanup for unused expired approvals; no live approval or consumed
-- job history is removed. No scheduled invocation until persistent rollout.
create function morphy_private.prune_expired_federation_approvals(batch_size integer default 100)
returns integer language plpgsql set search_path='' as $$
declare n integer;
begin
  if batch_size is null or batch_size<1 or batch_size>1000 then
    raise exception 'Invalid cleanup batch' using errcode='22023'; end if;
  with expired as (
    select id from morphy_private.federation_approvals
      where consumed_at is null and expires_at<=clock_timestamp()
      order by expires_at,id limit batch_size for update skip locked
  )
  delete from morphy_private.federation_approvals a using expired e where a.id=e.id;
  get diagnostics n=row_count;
  return n;
end $$;

do $$
declare fn regprocedure;
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.federation_source_grants,morphy_private.federation_approvals from service_role';
  end if;
  for fn in select p.oid::regprocedure from pg_proc p join pg_namespace n on n.oid=p.pronamespace
    where n.nspname='morphy_private' and p.proname in (
      'set_federation_source_grant','check_federation_source','prepare_federation_approval',
      'lock_federation_approval','approve_federation_snapshot','consume_federation_approval',
      'prune_expired_federation_approvals')
  loop
    execute format('revoke all on function %s from public,anon,authenticated',fn);
    if exists(select 1 from pg_roles where rolname='service_role') then
      execute format('revoke all on function %s from service_role',fn);
    end if;
  end loop;
end $$;
commit;
