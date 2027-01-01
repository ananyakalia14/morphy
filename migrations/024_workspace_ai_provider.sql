begin;
-- Private workspace-owned provider secret settings. No inference dispatch.
create table morphy_private.workspace_ai_provider (
  org_id uuid primary key references public.organizations(id) on delete cascade,
  provider text not null check(provider in ('groq','cloudflare','openrouter')),
  model text not null check(length(model) between 1 and 200),
  account_id text,
  encrypted_key bytea not null check(octet_length(encrypted_key) between 29 and 4124),
  key_version text not null check(key_version='workspace-provider-aesgcm-v1'),
  revision bigint not null default 1 check(revision>0),
  updated_at timestamptz not null default clock_timestamp(),
  check((provider='cloudflare' and account_id is not null and account_id ~ '^[a-fA-F0-9]{32}$')
     or (provider<>'cloudflare' and account_id is null))
);
alter table morphy_private.workspace_ai_provider enable row level security;
revoke all on morphy_private.workspace_ai_provider from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.workspace_ai_provider from service_role';
  end if;
end $$;
commit;
