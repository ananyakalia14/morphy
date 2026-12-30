begin;

-- Fixed-window counters; one row per org/action/scope, reused on rollover.
-- NULL actor_id denotes the organization-wide bucket. The server is the only caller.
create table morphy_private.api_quota_counters (
  org_id uuid not null references public.organizations(id) on delete cascade,
  actor_id uuid references auth.users(id) on delete cascade,
  operation text not null check (operation in ('query','generate','job_submit','result_read','export')),
  minute_start timestamptz not null,
  minute_count integer not null check (minute_count >= 0),
  day_start timestamptz not null,
  day_count integer not null check (day_count >= 0),
  constraint api_quota_scope unique nulls not distinct (org_id, operation, actor_id)
);
create index api_quota_actor_idx on morphy_private.api_quota_counters(actor_id)
  where actor_id is not null;
alter table morphy_private.api_quota_counters enable row level security;
revoke all on morphy_private.api_quota_counters from public, anon, authenticated;

-- Return 0 when charged, positive Retry-After seconds when denied, -1 for nonmember.
-- Dedicated transaction-scoped advisory lock serializes only this org/operation.
-- No lock is held while a source query, model call, or result conversion executes.
create function morphy_private.consume_api_quota(p_org uuid, p_actor uuid, p_operation text)
returns integer language plpgsql security invoker set search_path = '' as $$
declare
  actor_min integer;
  org_min integer;
  actor_day integer;
  org_day integer;
  now_at timestamptz;
  minute_at timestamptz;
  day_at timestamptz;
  retry integer := 0;
  scope_actor uuid;
  prior morphy_private.api_quota_counters;
  minute_used integer;
  day_used integer;
begin
  if p_org is null or p_actor is null or p_operation is null then
    raise exception 'Invalid quota scope' using errcode = '22023';
  end if;
  case p_operation
    when 'query' then actor_min:=30; org_min:=120; actor_day:=500; org_day:=2000;
    when 'generate' then actor_min:=6; org_min:=24; actor_day:=100; org_day:=400;
    when 'job_submit' then actor_min:=10; org_min:=40; actor_day:=200; org_day:=800;
    when 'result_read' then actor_min:=40; org_min:=160; actor_day:=1000; org_day:=4000;
    when 'export' then actor_min:=10; org_min:=40; actor_day:=100; org_day:=400;
    else raise exception 'Unknown quota operation' using errcode = '22023';
  end case;

  -- Reject untrusted scope before taking any tenant quota lock.
  if not exists(select 1 from public.memberships where org_id=p_org and user_id=p_actor) then
    return -1;
  end if;
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
    'morphy.api_quota:' || p_org::text || ':' || p_operation, 0));
  if not exists(select 1 from public.memberships where org_id=p_org and user_id=p_actor) then
    return -1;
  end if;
  now_at := pg_catalog.clock_timestamp();
  minute_at := pg_catalog.date_trunc('minute', now_at, 'UTC');
  day_at := pg_catalog.date_trunc('day', now_at, 'UTC');

  -- Inspect BOTH scopes before charging either, so denied requests never
  -- consume capacity in the other scope. Advisory lock prevents counter races.
  foreach scope_actor in array array[null::uuid,p_actor] loop
    select * into prior from morphy_private.api_quota_counters
      where org_id=p_org and operation=p_operation and actor_id is not distinct from scope_actor;
    minute_used := case when found and prior.minute_start=minute_at then prior.minute_count else 0 end;
    day_used := case when found and prior.day_start=day_at then prior.day_count else 0 end;
    if minute_used >= (case when scope_actor is null then org_min else actor_min end) then
      retry := greatest(retry, ceil(extract(epoch from minute_at + interval '1 minute' - now_at))::integer);
    end if;
    if day_used >= (case when scope_actor is null then org_day else actor_day end) then
      retry := greatest(retry, ceil(extract(epoch from day_at + interval '24 hours' - now_at))::integer);
    end if;
  end loop;
  if retry > 0 then return retry; end if;

  foreach scope_actor in array array[null::uuid,p_actor] loop
    insert into morphy_private.api_quota_counters as c
      (org_id,actor_id,operation,minute_start,minute_count,day_start,day_count)
      values(p_org,scope_actor,p_operation,minute_at,1,day_at,1)
      on conflict on constraint api_quota_scope do update
      set minute_count=case when c.minute_start=excluded.minute_start then c.minute_count+1 else 1 end,
          day_count=case when c.day_start=excluded.day_start then c.day_count+1 else 1 end,
          minute_start=excluded.minute_start, day_start=excluded.day_start;
  end loop;
  return 0;
end
$$;
revoke all on function morphy_private.consume_api_quota(uuid,uuid,text) from public, anon, authenticated;
do $$
begin
  if exists(select 1 from pg_catalog.pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.api_quota_counters from service_role';
    execute 'revoke all on function morphy_private.consume_api_quota(uuid,uuid,text) from service_role';
  end if;
end $$;
commit;
