begin;
-- Durable cleanup intent survives parent/org/source/account deletion.
-- Only previously committed object keys are eligible. Uncommitted writes
-- require a separate cross-worker reservation protocol, not directory scans.
create table morphy_private.result_cleanup_queue (
  object_key text primary key check (object_key ~ '^results/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}[.]enc$'),
  job_id uuid not null,
  queued_at timestamptz not null default clock_timestamp(),
  next_attempt_at timestamptz not null default clock_timestamp(),
  attempts integer not null default 0 check(attempts between 0 and 1000000),
  last_error text check(last_error is null or last_error='STORAGE_DELETE_FAILED')
);
create index result_cleanup_ready on morphy_private.result_cleanup_queue(next_attempt_at,queued_at,object_key);
create index result_cleanup_job on morphy_private.result_cleanup_queue(job_id);
alter table morphy_private.result_cleanup_queue enable row level security;
revoke all on morphy_private.result_cleanup_queue from public,anon,authenticated;

create function morphy_private.remember_deleted_result() returns trigger
language plpgsql set search_path='' as $$
begin
  insert into morphy_private.result_cleanup_queue(object_key,job_id)
    values(old.object_key,old.job_id) on conflict(object_key) do nothing;
  return old;
end $$;
revoke all on function morphy_private.remember_deleted_result() from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on morphy_private.result_cleanup_queue from service_role';
    execute 'revoke all on function morphy_private.remember_deleted_result() from service_role';
  end if;
end $$;
create trigger remember_deleted_result before delete on morphy_private.result_manifests
for each row execute function morphy_private.remember_deleted_result();
commit;
