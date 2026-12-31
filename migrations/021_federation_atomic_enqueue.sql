begin;
-- Permit staged federation queue records, but keep the old SQL claim
-- procedure restricted to sql_v1. No federation claim entry point yet.
alter table morphy_private.query_jobs
  drop constraint query_jobs_sql_only_until_typed_dispatch,
  add constraint query_jobs_supported_kind check
    (job_kind='sql_v1' or (job_kind='federation_v1' and key_version='job-aesgcm-v2'));

-- An incomplete federation record may exist only within the same transaction
-- that inserts both sources and consumes the matching approval.
create function morphy_private.check_federation_enqueue_complete() returns trigger
language plpgsql set search_path='' as $$
begin
  if new.job_kind='federation_v1' and exists(
      select 1 from morphy_private.query_jobs j where j.id=new.id)
    and not exists(
      select 1 from morphy_private.federation_approvals a
      join morphy_private.federation_prepared_snapshots p on p.approval_id=a.id
      join morphy_private.job_sources l on l.job_id=new.id and l.org_id=new.org_id and l.source_role='left'
      join morphy_private.job_sources r on r.job_id=new.id and r.org_id=new.org_id and r.source_role='right'
      where a.consumed_job_id=new.id and a.org_id=new.org_id and a.actor_id=new.actor_id
        and a.approved_at is not null and a.consumed_at is not null
        and a.snapshot_hash=new.plan_hash and l.database_id=new.database_id
        and l.database_id=a.left_database_id and r.database_id=a.right_database_id
        and l.grant_revision=a.left_revision and r.grant_revision=a.right_revision
    ) then
    raise exception 'Incomplete federation enqueue' using errcode='23514';
  end if;
  return null;
end $$;
create constraint trigger federation_enqueue_complete after insert on morphy_private.query_jobs
  deferrable initially deferred for each row execute function morphy_private.check_federation_enqueue_complete();

-- Typed ciphertext and authorization metadata must never be updated in place.
create function morphy_private.guard_federation_payload() returns trigger
language plpgsql set search_path='' as $$
begin
  if old.job_kind='federation_v1' and
    (new.request_ciphertext,new.request_hash,new.idempotency_key_hash,new.key_version,new.plan_hash,
     new.policy_version,new.schema_version,new.max_result_bytes) is distinct from
    (old.request_ciphertext,old.request_hash,old.idempotency_key_hash,old.key_version,old.plan_hash,
     old.policy_version,old.schema_version,old.max_result_bytes) then
    raise exception 'Federation payload is immutable' using errcode='23514';
  end if;
  return new;
end $$;
create trigger federation_payload_immutable before update on morphy_private.query_jobs
  for each row execute function morphy_private.guard_federation_payload();
revoke all on function morphy_private.check_federation_enqueue_complete(),
  morphy_private.guard_federation_payload() from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on function morphy_private.check_federation_enqueue_complete(), morphy_private.guard_federation_payload() from service_role';
  end if;
end $$;
commit;
