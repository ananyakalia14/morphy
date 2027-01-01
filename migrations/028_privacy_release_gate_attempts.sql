begin;
-- Durable single-use dry-run decision for an exact attested revision.
-- There is intentionally no released/authorized disposition.
create table morphy_private.privacy_release_gate_attempts (
  org_id uuid not null,
  job_id uuid not null,
  revision bigint not null check(revision>0),
  actor_id uuid not null references auth.users(id) on delete cascade,
  disposition text not null check(disposition in ('dry_run_passed','withheld')),
  evaluated_at timestamptz not null default clock_timestamp(),
  primary key(job_id,revision),
  foreign key(job_id,revision) references morphy_private.release_review_attestations(job_id,revision) on delete cascade,
  foreign key(org_id,job_id) references morphy_private.query_jobs(org_id,id) on delete cascade
);
alter table morphy_private.privacy_release_gate_attempts enable row level security;
revoke all on morphy_private.privacy_release_gate_attempts from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.privacy_release_gate_attempts from service_role';
  end if;
end $$;
commit;
