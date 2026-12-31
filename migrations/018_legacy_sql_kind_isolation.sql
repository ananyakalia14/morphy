begin;
-- Keep legacy SQL idempotency replay disjoint from future job kinds.
create or replace function morphy_private.enqueue_query_job(
  o uuid,d uuid,a uuid, idem text, req text, payload bytea, kv text,
  plan text, policy text, schema_hash text, byte_limit integer default 10485760
) returns morphy_private.query_jobs language plpgsql set search_path='' as $$
declare j morphy_private.query_jobs;
begin
  if not exists(select 1 from public.memberships m where m.org_id=o and m.user_id=a) then
    raise exception 'Membership required' using errcode='42501';
  end if;
  insert into morphy_private.query_jobs(org_id,database_id,actor_id,idempotency_key_hash,request_hash,
    request_ciphertext,key_version,plan_hash,policy_version,schema_version,max_result_bytes)
    values(o,d,a,idem,req,payload,kv,plan,policy,schema_hash,byte_limit)
    on conflict(org_id,actor_id,idempotency_key_hash) do nothing returning * into j;
  if found then
    insert into public.audit_events(org_id,actor_id,action,subject_id) values(o,a,'job.enqueued',j.id);
  else
    select * into strict j from morphy_private.query_jobs
      where org_id=o and actor_id=a and idempotency_key_hash=idem;
    if j.job_kind<>'sql_v1' or j.request_hash<>req or j.database_id<>d then
      raise exception 'Idempotency conflict' using errcode='23505';
    end if;
  end if;
  return j;
end $$;

revoke all on function morphy_private.enqueue_query_job(uuid,uuid,uuid,text,text,bytea,text,text,text,text,integer) from public,anon,authenticated;
do $$
begin
  if exists(select 1 from pg_roles where rolname='service_role') then
    execute 'revoke all on function morphy_private.enqueue_query_job(uuid,uuid,uuid,text,text,bytea,text,text,text,text,integer) from service_role';
  end if;
end $$;
commit;
