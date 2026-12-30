begin;
-- Exports are scoped conversion handles, not additional persistent artifacts.
-- The parent manifest provides TTL and deletion lifecycle.
create table morphy_private.result_exports (
  id uuid primary key default gen_random_uuid(),
  job_id uuid not null references morphy_private.result_manifests(job_id) on delete cascade,
  format text not null check(format in ('csv','parquet')),
  created_at timestamptz not null default clock_timestamp(),
  unique(job_id,format)
);
alter table morphy_private.result_exports enable row level security;
revoke all on morphy_private.result_exports from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.result_exports from service_role';
  end if;
end $$;
commit;
