begin;
-- Metadata only, bound to the authorized result and its current artifact epoch.
-- Deleting the result manifest or job automatically removes the receipt.
create table morphy_private.result_privacy_receipts (
  id uuid primary key default gen_random_uuid(),
  job_id uuid not null references morphy_private.result_manifests(job_id) on delete cascade,
  org_id uuid not null,
  actor_id uuid not null references auth.users(id) on delete cascade,
  manifest_epoch bigint not null check(manifest_epoch>0),
  policy_version text not null check(length(policy_version) between 1 and 64),
  response_sha256 text not null check(response_sha256 ~ '^[0-9a-f]{64}$'),
  disposition text not null check(disposition='withheld'),
  prepared_at timestamptz not null default clock_timestamp(),
  foreign key(org_id,job_id) references morphy_private.query_jobs(org_id,id) on delete cascade,
  unique(job_id,actor_id,manifest_epoch,policy_version,response_sha256)
);
alter table morphy_private.result_privacy_receipts enable row level security;
revoke all on morphy_private.result_privacy_receipts from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.result_privacy_receipts from service_role';
  end if;
end $$;
commit;
