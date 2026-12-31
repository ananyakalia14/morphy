-- Disposable PostgreSQL only. The temporary gate relaxation and all
-- synthetic fixture rows are rolled back, including the DDL.
begin;
do $$
declare
  a uuid := gen_random_uuid(); o uuid; other_o uuid; l uuid; r uuid; other_d uuid;
  sql_j morphy_private.query_jobs; claimed morphy_private.query_jobs;
  fed_id uuid := gen_random_uuid(); fed_id2 uuid := gen_random_uuid();
  h text := repeat('a',64); cipher bytea := decode(repeat('ab',29),'hex');
  artifact_key text := 'results/'||gen_random_uuid()::text||'.enc';
begin
  insert into auth.users(id) values(a);
  insert into public.profiles(id,username,display_name)
    values(a,'typed_'||left(replace(a::text,'-',''),12),'Typed fixture');
  perform set_config('request.jwt.claim.sub',a::text,true);
  o:=public.create_workspace('Typed fixture');
  other_o:=public.create_workspace('Other typed fixture');
  l:=public.register_database(o,'Left fixture','postgres');
  r:=public.register_database(o,'Right fixture','sqlite');
  other_d:=public.register_database(other_o,'Other source','sqlite');

  if has_table_privilege('authenticated','morphy_private.job_sources','SELECT')
    or has_table_privilege('anon','morphy_private.job_sources','INSERT')
    or has_function_privilege('authenticated','morphy_private.invalidate_jobs_for_deleted_source()','EXECUTE')
    or has_function_privilege('anon','morphy_private.claim_query_job(uuid)','EXECUTE') then
    raise exception 'Private typed grants leaked';
  end if;
  if exists(select 1 from pg_roles where rolname='service_role') and
    has_table_privilege('service_role','morphy_private.job_sources','SELECT') then
    raise exception 'Service role has typed source access';
  end if;

  sql_j:=morphy_private.enqueue_query_job(o,l,a,repeat('1',64),h,cipher,'v1',h,h,h,100);
  if sql_j.job_kind<>'sql_v1' then raise exception 'Legacy job kind changed'; end if;
  begin
    insert into morphy_private.query_jobs(id,org_id,database_id,actor_id,job_kind,
        idempotency_key_hash,request_hash,request_ciphertext,key_version,plan_hash,policy_version,schema_version)
      values(fed_id,o,l,a,'federation_v1',repeat('2',64),h,cipher,'job-aesgcm-v2',h,h,h);
    raise exception 'Federation accepted before typed dispatch';
  exception when check_violation then null; end;
  begin
    insert into morphy_private.job_sources(org_id,job_id,source_role,database_id,dialect,source_schema,
      policy_digest,schema_digest,credential_fingerprint,compiled_plan_hash,compiler_version,grant_revision)
      values(o,sql_j.id,'left',l,'postgres','public',h,h,h,h,'plan-v2',1);
    raise exception 'Source attached to legacy SQL job';
  exception when check_violation or foreign_key_violation then null; end;

  -- Simulate a future reviewed migration ONLY in this rolled-back test.
  alter table morphy_private.query_jobs drop constraint query_jobs_sql_only_until_typed_dispatch;
  insert into morphy_private.query_jobs(id,org_id,database_id,actor_id,job_kind,
      idempotency_key_hash,request_hash,request_ciphertext,key_version,plan_hash,policy_version,schema_version)
    values(fed_id,o,l,a,'federation_v1',repeat('2',64),h,cipher,'job-aesgcm-v2',h,h,h);
  -- Even queued typed jobs older than SQL cannot be claimed by the legacy worker.
  update morphy_private.query_jobs set available_at=clock_timestamp()-interval '1 hour' where id=fed_id;
  select * into strict claimed from morphy_private.claim_query_job(gen_random_uuid());
  if claimed.id<>sql_j.id or claimed.job_kind<>'sql_v1' then raise exception 'Old worker claimed typed job'; end if;
  if exists(select 1 from morphy_private.claim_query_job(gen_random_uuid())) then
    raise exception 'Legacy worker can claim non-SQL jobs';
  end if;

  begin
    insert into morphy_private.job_sources(org_id,job_id,source_role,database_id,dialect,source_schema,
      policy_digest,schema_digest,credential_fingerprint,compiled_plan_hash,compiler_version,grant_revision)
      values(o,fed_id,'right',other_d,'sqlite',null,h,h,h,h,'plan-v2',1);
    raise exception 'Cross-tenant source accepted';
  exception when foreign_key_violation then null; end;
  begin
    insert into morphy_private.job_sources(org_id,job_id,source_role,database_id,dialect,source_schema,
      policy_digest,schema_digest,credential_fingerprint,compiled_plan_hash,compiler_version,grant_revision)
      values(o,fed_id,'left',r,'sqlite',null,h,h,h,h,'plan-v2',1);
    raise exception 'Primary source substitution accepted';
  exception when check_violation then null; end;

  insert into morphy_private.job_sources(org_id,job_id,source_role,database_id,dialect,source_schema,
    policy_digest,schema_digest,credential_fingerprint,compiled_plan_hash,compiler_version,grant_revision)
    values(o,fed_id,'left',l,'postgres','public',h,h,h,h,'plan-v2',1),
          (o,fed_id,'right',r,'sqlite',null,h,h,h,h,'plan-v2',1);
  begin
    update morphy_private.job_sources set grant_revision=2 where job_id=fed_id;
    raise exception 'Mutable source snapshot accepted';
  exception when check_violation then null; end;
  begin
    delete from morphy_private.job_sources where job_id=fed_id and source_role='right';
    raise exception 'Source row removed without deleting job';
  exception when check_violation then null; end;
  begin
    update morphy_private.query_jobs set job_kind='sql_v1' where id=fed_id;
    raise exception 'Job kind mutation accepted';
  exception when check_violation then null; end;

  -- Synthetic final manifest: secondary-source deletion must invalidate the
  -- entire job and queue its artifact through the existing retention trigger.
  update morphy_private.query_jobs set state='SUCCEEDED',attempt=1,lease_epoch=1,
    finished_at=clock_timestamp() where id=fed_id;
  insert into morphy_private.result_manifests(job_id,org_id,lease_epoch,object_key,
    plaintext_sha256,ciphertext_sha256,plaintext_bytes,ciphertext_bytes,content_type,key_version,expires_at)
    values(fed_id,o,1,artifact_key,h,h,10,38,'application/json','v1',clock_timestamp()+interval '1 hour');
  delete from public.target_databases where id=r and org_id=o;
  if exists(select 1 from morphy_private.query_jobs where id=fed_id)
    or exists(select 1 from morphy_private.job_sources where job_id=fed_id)
    or exists(select 1 from morphy_private.result_manifests where job_id=fed_id)
    or not exists(select 1 from morphy_private.result_cleanup_queue q where q.object_key=artifact_key and q.job_id=fed_id) then
    raise exception 'Secondary-source deletion did not fully invalidate job and queue result cleanup';
  end if;

  -- Primary-source deletion follows the same invariant.
  r:=public.register_database(o,'Second right fixture','sqlite');
  insert into morphy_private.query_jobs(id,org_id,database_id,actor_id,job_kind,
      idempotency_key_hash,request_hash,request_ciphertext,key_version,plan_hash,policy_version,schema_version)
    values(fed_id2,o,l,a,'federation_v1',repeat('3',64),h,cipher,'job-aesgcm-v2',h,h,h);
  insert into morphy_private.job_sources(org_id,job_id,source_role,database_id,dialect,source_schema,
    policy_digest,schema_digest,credential_fingerprint,compiled_plan_hash,compiler_version,grant_revision)
    values(o,fed_id2,'left',l,'postgres','public',h,h,h,h,'plan-v2',1),
          (o,fed_id2,'right',r,'sqlite',null,h,h,h,h,'plan-v2',1);
  delete from public.target_databases where id=l and org_id=o;
  if exists(select 1 from morphy_private.query_jobs where id=fed_id2)
    or exists(select 1 from morphy_private.job_sources where job_id=fed_id2) then
    raise exception 'Primary-source deletion did not invalidate typed job';
  end if;
end $$;
rollback;
