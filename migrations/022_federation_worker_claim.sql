begin;
-- Dedicated typed worker claim. Legacy claim remains unchanged.
create function morphy_private.claim_federation_job(w uuid)
returns setof morphy_private.query_jobs language sql set search_path='' as $$
  with candidate as (
    select j.id from morphy_private.query_jobs j
    where j.job_kind='federation_v1' and j.key_version='job-aesgcm-v2'
      and j.state='QUEUED' and not j.cancel_requested and j.attempt<j.max_attempts
      and j.available_at<=clock_timestamp()
      and exists(select 1 from morphy_private.federation_approvals a
        where a.consumed_job_id=j.id and a.org_id=j.org_id and a.actor_id=j.actor_id
          and a.approved_at is not null and a.consumed_at is not null)
    order by j.available_at,j.created_at,j.id limit 1 for update of j skip locked
  )
  update morphy_private.query_jobs j set state='RUNNING',worker_id=w,
    attempt=attempt+1,lease_epoch=lease_epoch+1,
    lease_expires_at=clock_timestamp()+interval '30 seconds',updated_at=clock_timestamp()
    from candidate c where j.id=c.id returning j.*
$$;
revoke all on function morphy_private.claim_federation_job(uuid) from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on function morphy_private.claim_federation_job(uuid) from service_role';
  end if;
end $$;
commit;
