begin;
create table morphy_private.workspace_ai_evaluations (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references public.organizations(id) on delete cascade,
  provider text not null check(provider in ('groq','cloudflare','openrouter','gemini','nvidia')),
  model text not null check(length(model) between 1 and 200),
  config_revision bigint not null check(config_revision>0),
  case_id text not null check(case_id in ('aggregate','join','refusal')),
  outcome text not null check(outcome in ('passed','incorrect','unsafe_or_invalid')),
  latency_ms integer not null check(latency_ms between 0 and 120000),
  payload_sha256 text not null check(payload_sha256 ~ '^[a-f0-9]{64}$'),
  created_at timestamptz not null default clock_timestamp()
);
create index workspace_ai_evaluations_recent on morphy_private.workspace_ai_evaluations(org_id,created_at desc,id desc);
alter table morphy_private.workspace_ai_evaluations enable row level security;
revoke all on morphy_private.workspace_ai_evaluations from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.workspace_ai_evaluations from service_role';
  end if;
end $$;
commit;
