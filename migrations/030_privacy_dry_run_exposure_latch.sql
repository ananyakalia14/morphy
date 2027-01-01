begin;
-- Workspace-wide, irreversible staging latch. No job/source/actor foreign keys:
-- job, artifact, reviewer, and source deletion must not reset exposure state.
create table morphy_private.privacy_dry_run_exposure_latch (
    org_id uuid primary key references public.organizations(id) on delete cascade,
    consumed_at timestamptz not null default clock_timestamp()
);
-- Treat any already recorded evaluation as a consumed allowance.
insert into morphy_private.privacy_dry_run_exposure_latch(org_id,consumed_at)
select org_id,min(evaluated_at) from morphy_private.privacy_release_gate_attempts
group by org_id on conflict(org_id) do nothing;
alter table morphy_private.privacy_dry_run_exposure_latch enable row level security;
revoke all on morphy_private.privacy_dry_run_exposure_latch from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.privacy_dry_run_exposure_latch from service_role';
  end if;
end $$;
commit;
