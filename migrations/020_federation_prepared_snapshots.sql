begin;
-- Encrypt the exact preparation snapshot in the trusted service. Existing
-- hash-only approvals remain unusable by the durable service (fail closed).
create table morphy_private.federation_prepared_snapshots (
  approval_id uuid primary key references morphy_private.federation_approvals(id) on delete cascade,
  ciphertext bytea not null check(octet_length(ciphertext) between 29 and 131072),
  key_version text not null check(key_version='approval-aesgcm-v1')
);
alter table morphy_private.federation_prepared_snapshots enable row level security;
revoke all on morphy_private.federation_prepared_snapshots from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.federation_prepared_snapshots from service_role';
  end if;
end $$;
commit;
