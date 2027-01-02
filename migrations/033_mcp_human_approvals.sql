begin;
-- Additive migration 033: backend human-approval contracts for governed MCP
-- SQL execution, result retrieval (withheld-only), and export authorization.
-- Enforces strict separation of duties (approver_id <> proposer_id), bounded
-- expiry, revocation, and zero raw SQL/row storage. Default-off in API layer.

create table morphy_private.mcp_sql_approvals (
  approval_id uuid primary key default gen_random_uuid(),
  org_id uuid not null,
  database_id uuid not null,
  proposer_id uuid not null references auth.users(id) on delete cascade,
  approver_id uuid references auth.users(id) on delete cascade,
  sql_sha256 text not null check (sql_sha256 ~ '^[0-9a-f]{64}$'),
  policy_version text not null check (length(policy_version) between 1 and 128),
  schema_version text not null check (length(schema_version) between 1 and 128),
  status text not null default 'pending'
    check (status in ('pending', 'approved', 'rejected', 'revoked', 'consumed')),
  expires_at timestamptz not null,
  created_at timestamptz not null default clock_timestamp(),
  decided_at timestamptz,
  consumed_job_id uuid references morphy_private.query_jobs(id) on delete set null,
  foreign key (org_id, database_id) references public.target_databases(org_id, id) on delete cascade,
  check (approver_id is null or approver_id <> proposer_id),
  check (expires_at > created_at and expires_at <= created_at + interval '1 hour'),
  check ((status = 'pending' and approver_id is null and decided_at is null)
      or (status <> 'pending' and (status = 'revoked' or (approver_id is not null and decided_at is not null))))
);

create table morphy_private.mcp_result_authorizations (
  approval_id uuid primary key default gen_random_uuid(),
  org_id uuid not null,
  database_id uuid not null,
  job_id uuid not null,
  manifest_epoch bigint not null check (manifest_epoch > 0),
  policy_version text not null check (length(policy_version) between 1 and 128),
  proposer_id uuid not null references auth.users(id) on delete cascade,
  approver_id uuid references auth.users(id) on delete cascade,
  withheld_only boolean not null default true check (withheld_only is true),
  status text not null default 'pending'
    check (status in ('pending', 'approved', 'rejected', 'revoked')),
  expires_at timestamptz not null,
  created_at timestamptz not null default clock_timestamp(),
  decided_at timestamptz,
  foreign key (org_id, database_id) references public.target_databases(org_id, id) on delete cascade,
  foreign key (org_id, job_id) references morphy_private.query_jobs(org_id, id) on delete cascade,
  check (approver_id is null or approver_id <> proposer_id),
  check (expires_at > created_at and expires_at <= created_at + interval '1 hour'),
  check ((status = 'pending' and approver_id is null and decided_at is null)
      or (status <> 'pending' and (status = 'revoked' or (approver_id is not null and decided_at is not null))))
);

create table morphy_private.mcp_export_authorizations (
  approval_id uuid primary key default gen_random_uuid(),
  org_id uuid not null,
  database_id uuid not null,
  job_id uuid not null,
  manifest_epoch bigint not null check (manifest_epoch > 0),
  format text not null check (format in ('csv', 'parquet')),
  proposer_id uuid not null references auth.users(id) on delete cascade,
  approver_id uuid references auth.users(id) on delete cascade,
  remote_authorized boolean not null default false,
  status text not null default 'pending'
    check (status in ('pending', 'approved', 'rejected', 'revoked', 'consumed')),
  expires_at timestamptz not null,
  created_at timestamptz not null default clock_timestamp(),
  decided_at timestamptz,
  consumed_export_id uuid references morphy_private.result_exports(id) on delete set null,
  foreign key (org_id, database_id) references public.target_databases(org_id, id) on delete cascade,
  foreign key (org_id, job_id) references morphy_private.query_jobs(org_id, id) on delete cascade,
  check (approver_id is null or approver_id <> proposer_id),
  check (expires_at > created_at and expires_at <= created_at + interval '1 hour'),
  check (not remote_authorized or status = 'approved'),
  check ((status = 'pending' and approver_id is null and decided_at is null)
      or (status <> 'pending' and (status = 'revoked' or (approver_id is not null and decided_at is not null))))
);

create index mcp_sql_approvals_lookup on morphy_private.mcp_sql_approvals(org_id, database_id, status);
create index mcp_result_auth_lookup on morphy_private.mcp_result_authorizations(org_id, job_id, status);
create index mcp_export_auth_lookup on morphy_private.mcp_export_authorizations(org_id, job_id, status);

alter table morphy_private.mcp_sql_approvals enable row level security;
alter table morphy_private.mcp_result_authorizations enable row level security;
alter table morphy_private.mcp_export_authorizations enable row level security;

revoke all on morphy_private.mcp_sql_approvals from public, anon, authenticated;
revoke all on morphy_private.mcp_result_authorizations from public, anon, authenticated;
revoke all on morphy_private.mcp_export_authorizations from public, anon, authenticated;

do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.mcp_sql_approvals from service_role';
    execute 'revoke all on morphy_private.mcp_result_authorizations from service_role';
    execute 'revoke all on morphy_private.mcp_export_authorizations from service_role';
  end if;
end $$;
commit;
