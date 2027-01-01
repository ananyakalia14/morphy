begin;
-- A review proposal, never an active grant. Bound to one actor and manifest.
create table morphy_private.privacy_release_reviews (
  org_id uuid not null,
  job_id uuid primary key references morphy_private.result_manifests(job_id) on delete cascade,
  actor_id uuid not null references auth.users(id) on delete cascade,
  manifest_epoch bigint not null check(manifest_epoch>0),
  binding_hmac text not null check(binding_hmac ~ '^[0-9a-f]{64}$'),
  output_positions smallint[] not null check(cardinality(output_positions) between 1 and 256
    and array_ndims(output_positions)=1 and array_position(output_positions,null) is null
    and 0 <= all(output_positions) and 255 >= all(output_positions)),
  request_row_cardinality boolean not null,
  status text not null check(status in ('proposed','revoked')),
  revision bigint not null check(revision>0),
  updated_at timestamptz not null default clock_timestamp(),
  foreign key(org_id,job_id) references morphy_private.query_jobs(org_id,id) on delete cascade
);
alter table morphy_private.privacy_release_reviews enable row level security;
revoke all on morphy_private.privacy_release_reviews from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.privacy_release_reviews from service_role';
  end if;
end $$;
commit;
