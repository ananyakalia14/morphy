begin;
-- Additive migration 034: durable, immutable, multi-replica privacy receipt
-- storage, SHA-256 nonce replay ledger, consumed-grant ledger, and revocations.
-- Raw nonces, raw secrets, and raw customer payloads are never stored.

create table morphy_private.privacy_receipts (
  receipt_id uuid primary key,
  org_id uuid not null references public.organizations(id) on delete cascade,
  actor_id uuid not null references auth.users(id) on delete cascade,
  timestamp_utc text not null,
  policy_version text not null check (length(policy_version) between 1 and 128),
  provider text not null check (length(provider) between 1 and 128),
  model text not null check (length(model) between 1 and 128),
  sanitized_question text not null check (length(sanitized_question) <= 2000),
  sanitized_outbound_content text not null check (length(sanitized_outbound_content) <= 8000),
  masked_categories jsonb not null default '[]'::jsonb check (jsonb_typeof(masked_categories) = 'array'),
  blocked_operations jsonb not null default '[]'::jsonb check (jsonb_typeof(blocked_operations) = 'array'),
  permission_decisions jsonb not null default '[]'::jsonb check (jsonb_typeof(permission_decisions) = 'array'),
  approval_decisions jsonb not null default '[]'::jsonb check (jsonb_typeof(approval_decisions) = 'array'),
  payload_sha256 text check (payload_sha256 is null or payload_sha256 ~ '^[0-9a-f]{64}$'),
  payload_bytes bigint not null default 0 check (payload_bytes >= 0),
  dispatch_status text not null check (
    dispatch_status in ('prepared', 'blocked', 'dispatch_attempted', 'http_response_received', 'withheld')
  ),
  disclaimer text not null check (length(disclaimer) between 1 and 512),
  created_at timestamptz not null default clock_timestamp(),
  check ((dispatch_status in ('blocked', 'withheld') and payload_sha256 is null and payload_bytes = 0)
      or (dispatch_status not in ('blocked', 'withheld') and payload_sha256 is not null))
);

create index privacy_receipts_org_actor on morphy_private.privacy_receipts(org_id, actor_id, created_at desc);

create table morphy_private.privacy_dispatch_nonces (
  nonce_sha256 text primary key check (nonce_sha256 ~ '^[0-9a-f]{64}$'),
  org_id uuid not null references public.organizations(id) on delete cascade,
  actor_id uuid not null references auth.users(id) on delete cascade,
  grant_id uuid not null,
  consumed_at timestamptz not null default clock_timestamp()
);

create table morphy_private.privacy_consumed_grants (
  grant_id uuid primary key,
  org_id uuid not null references public.organizations(id) on delete cascade,
  actor_id uuid not null references auth.users(id) on delete cascade,
  job_id uuid not null,
  purpose text not null check (length(purpose) between 3 and 64),
  policy_version text not null check (length(policy_version) between 1 and 64),
  consumed_at timestamptz not null default clock_timestamp()
);

create table morphy_private.privacy_revoked_grants (
  grant_id uuid primary key,
  org_id uuid not null references public.organizations(id) on delete cascade,
  revoked_by uuid not null references auth.users(id) on delete cascade,
  reason_code text not null default 'revoked' check (length(reason_code) between 1 and 64),
  revoked_at timestamptz not null default clock_timestamp()
);

create table morphy_private.privacy_revoked_policies (
  policy_version text primary key check (length(policy_version) between 1 and 64),
  revoked_by uuid not null references auth.users(id) on delete cascade,
  reason_code text not null default 'revoked' check (length(reason_code) between 1 and 64),
  revoked_at timestamptz not null default clock_timestamp()
);

create function morphy_private.guard_immutable_privacy_record() returns trigger
language plpgsql set search_path='' as $$
begin
  if tg_op = 'UPDATE' then
    raise exception 'Privacy ledger record is immutable' using errcode='23514';
  end if;
  if tg_op = 'DELETE' and exists (
    select 1 from public.organizations where id = old.org_id
  ) then
    raise exception 'Privacy ledger record cannot be deleted directly' using errcode='23514';
  end if;
  return old;
end $$;

create trigger privacy_receipts_immutable before update or delete
  on morphy_private.privacy_receipts for each row execute function morphy_private.guard_immutable_privacy_record();
create trigger privacy_nonces_immutable before update or delete
  on morphy_private.privacy_dispatch_nonces for each row execute function morphy_private.guard_immutable_privacy_record();
create trigger privacy_grants_immutable before update or delete
  on morphy_private.privacy_consumed_grants for each row execute function morphy_private.guard_immutable_privacy_record();

alter table morphy_private.privacy_receipts enable row level security;
alter table morphy_private.privacy_dispatch_nonces enable row level security;
alter table morphy_private.privacy_consumed_grants enable row level security;
alter table morphy_private.privacy_revoked_grants enable row level security;
alter table morphy_private.privacy_revoked_policies enable row level security;

revoke all on
  morphy_private.privacy_receipts,
  morphy_private.privacy_dispatch_nonces,
  morphy_private.privacy_consumed_grants,
  morphy_private.privacy_revoked_grants,
  morphy_private.privacy_revoked_policies
from public, anon, authenticated;
revoke all on function morphy_private.guard_immutable_privacy_record() from public, anon, authenticated;

do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.privacy_receipts, morphy_private.privacy_dispatch_nonces, morphy_private.privacy_consumed_grants, morphy_private.privacy_revoked_grants, morphy_private.privacy_revoked_policies from service_role';
    execute 'revoke all on function morphy_private.guard_immutable_privacy_record() from service_role';
  end if;
end $$;
commit;
