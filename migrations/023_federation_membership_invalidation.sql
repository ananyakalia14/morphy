begin;
-- Membership deletion cascades to approvals. Delete the associated typed job
-- as well, so removing a membership cannot leave unclaimable jobs or results.
-- When the approval itself is removed by the job FK cascade the job row is
-- already absent; this callback is then a no-op.
create function morphy_private.invalidate_federation_job_on_approval_delete()
returns trigger language plpgsql security definer set search_path='' as $$
begin
  if old.consumed_job_id is not null then
    delete from morphy_private.query_jobs
      where id=old.consumed_job_id and org_id=old.org_id and actor_id=old.actor_id
        and job_kind='federation_v1';
  end if;
  return old;
end $$;
create trigger federation_approval_job_invalidation after delete on morphy_private.federation_approvals
  for each row execute function morphy_private.invalidate_federation_job_on_approval_delete();
revoke all on function morphy_private.invalidate_federation_job_on_approval_delete() from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on function morphy_private.invalidate_federation_job_on_approval_delete() from service_role';
  end if;
end $$;
commit;
