begin;
-- Evidence only; no active release state or authorization capability.
create table morphy_private.release_review_attestations (
  job_id uuid not null references morphy_private.privacy_release_reviews(job_id) on delete cascade,
  org_id uuid not null,
  revision bigint not null check(revision>0),
  proposer_id uuid not null references auth.users(id) on delete cascade,
  reviewer_id uuid not null references auth.users(id) on delete cascade,
  challenge bytea not null check(octet_length(challenge) between 1 and 8192),
  signature bytea not null check(octet_length(signature)=64),
  reviewer_public_key bytea not null check(octet_length(reviewer_public_key)=32),
  attested_at timestamptz not null default clock_timestamp(),
  check(proposer_id<>reviewer_id),
  primary key(job_id,revision),
  foreign key(org_id,job_id) references morphy_private.query_jobs(org_id,id) on delete cascade
);
alter table morphy_private.release_review_attestations enable row level security;
revoke all on morphy_private.release_review_attestations from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.release_review_attestations from service_role';
  end if;
end $$;
commit;
