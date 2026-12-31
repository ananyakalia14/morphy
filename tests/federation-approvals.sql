-- Disposable control plane only. All fixtures and temporary DDL roll back.
begin;
do $$
declare
  a uuid:=gen_random_uuid(); b uuid:=gen_random_uuid(); o uuid; o2 uuid; l uuid; r uuid; d2 uuid; role_id0 uuid;
  p uuid; expired_p uuid; fresh uuid; j uuid:=gen_random_uuid();
  h text:=repeat('a',64); h2 text:=repeat('b',64); lr bigint; rr bigint;
  cipher bytea:=decode(repeat('ab',29),'hex');
begin
  if has_table_privilege('authenticated','morphy_private.federation_approvals','SELECT')
    or has_table_privilege('anon','morphy_private.federation_source_grants','INSERT')
    or has_function_privilege('authenticated','morphy_private.approve_federation_snapshot(uuid,uuid,text)','EXECUTE')
    or has_function_privilege('anon','morphy_private.consume_federation_approval(uuid,uuid,text,uuid)','EXECUTE') then
    raise exception 'Private approval grants leaked';
  end if;
  insert into auth.users(id) values(a),(b);
  insert into public.profiles(id,username,display_name) values
    (a,'appr_'||left(replace(a::text,'-',''),12),'Approval fixture'),
    (b,'outs_'||left(replace(b::text,'-',''),12),'Other fixture');
  perform set_config('request.jwt.claim.sub',a::text,true);
  o:=public.create_workspace('Approval fixture');
  o2:=public.create_workspace('Other workspace');
  l:=public.register_database(o,'Orders','postgres');
  r:=public.register_database(o,'Customers','sqlite');
  d2:=public.register_database(o2,'Other source','sqlite');
  select role_id into role_id0 from public.memberships where org_id=o and user_id=a;
  perform public.save_permission(o,l,role_id0,null,'QUERY_ONLY','{"orders":["id","customer_id","amount"]}','[]');
  perform public.save_permission(o,r,role_id0,null,'QUERY_ONLY','{"customers":["id","name"]}','[]');

  begin
    perform morphy_private.prepare_federation_approval(o,h,l,r,'orders','customer_id','customers','id',1,1);
    raise exception 'Prepare without grant accepted';
  exception when insufficient_privilege then null; end;
  begin
    perform morphy_private.set_federation_source_grant(o,d2,true,'{"customers":["id"]}');
    raise exception 'Cross-org grant accepted';
  exception when insufficient_privilege then null; end;
  begin
    perform morphy_private.set_federation_source_grant(o,l,true,'{"orders":["*"]}');
    raise exception 'Wildcard grant accepted';
  exception when invalid_parameter_value then null; end;
  begin
    perform morphy_private.set_federation_source_grant(o,l,true,'{"orders":["id","id"]}');
    raise exception 'Duplicate grant accepted';
  exception when invalid_parameter_value then null; end;
  lr:=morphy_private.set_federation_source_grant(o,l,true,'{"orders":["customer_id"]}');
  rr:=morphy_private.set_federation_source_grant(o,r,true,'{"customers":["id"]}');
  if lr<>1 or rr<>1 then raise exception 'Initial version invalid'; end if;
  begin
    perform morphy_private.prepare_federation_approval(o,h,l,r,'orders','amount','customers','id',lr,rr);
    raise exception 'Join outside explicit grant accepted';
  exception when insufficient_privilege then null; end;
  p:=morphy_private.prepare_federation_approval(o,h,l,r,'orders','customer_id','customers','id',lr,rr);
  if exists(select 1 from morphy_private.federation_approvals where id=p and approved_at is not null) then
    raise exception 'Preparation implicitly approved';
  end if;
  begin
    perform morphy_private.lock_federation_approval(o,p,h,true);
    raise exception 'Unapproved snapshot accepted';
  exception when insufficient_privilege then null; end;
  begin
    perform morphy_private.approve_federation_snapshot(o,p,h2);
    raise exception 'Wrong snapshot accepted';
  exception when insufficient_privilege then null; end;
  perform set_config('request.jwt.claim.sub',b::text,true);
  begin
    perform morphy_private.approve_federation_snapshot(o,p,h);
    raise exception 'Other actor approved';
  exception when insufficient_privilege then null; end;
  begin
    perform morphy_private.set_federation_source_grant(o,l,false,'{}');
    raise exception 'Outsider changed grant';
  exception when insufficient_privilege then null; end;
  perform set_config('request.jwt.claim.sub',a::text,true);
  perform morphy_private.approve_federation_snapshot(o,p,h);
  begin
    perform morphy_private.approve_federation_snapshot(o,p,h);
    raise exception 'Repeated approval accepted';
  exception when insufficient_privilege then null; end;
  begin
    perform morphy_private.consume_federation_approval(o,p,h,j);
    raise exception 'Consumed without durable typed job';
  exception when insufficient_privilege then null; end;

  -- Revocation is monotonic even after re-enable. An old approval cannot be recovered.
  if morphy_private.set_federation_source_grant(o,r,false,'{}')<>2 then raise exception 'Revision did not advance'; end if;
  rr:=morphy_private.set_federation_source_grant(o,r,true,'{"customers":["id"]}');
  if rr<>3 then raise exception 'Reenable reused grant revision'; end if;
  begin
    perform morphy_private.lock_federation_approval(o,p,h,true);
    raise exception 'Stale grant approval accepted';
  exception when insufficient_privilege then null; end;

  expired_p:=morphy_private.prepare_federation_approval(o,h,l,r,'orders','customer_id','customers','id',lr,rr);
  update morphy_private.federation_approvals set created_at=clock_timestamp()-interval '10 minutes',
    expires_at=clock_timestamp()-interval '9 minutes' where id=expired_p;
  begin
    perform morphy_private.approve_federation_snapshot(o,expired_p,h);
    raise exception 'Expired approval accepted';
  exception when insufficient_privilege then null; end;
  if morphy_private.prune_expired_federation_approvals(1)<>1 then
    raise exception 'Expired approval cleanup count failed';
  end if;
  if exists(select 1 from morphy_private.federation_approvals where id=expired_p) then
    raise exception 'Expired approval cleanup failed';
  end if;

  fresh:=morphy_private.prepare_federation_approval(o,h,l,r,'orders','customer_id','customers','id',lr,rr);
  perform morphy_private.approve_federation_snapshot(o,fresh,h);
  perform public.save_permission(o,r,role_id0,null,'QUERY_ONLY','{"customers":["name"]}','[]');
  begin
    perform morphy_private.lock_federation_approval(o,fresh,h,true);
    raise exception 'Revoked join permission accepted';
  exception when insufficient_privilege then null; end;
  perform public.save_permission(o,r,role_id0,null,'QUERY_ONLY','{"customers":["id","name"]}','[]');

  -- Simulate a future typed enqueue only in this rolled-back transaction.
  alter table morphy_private.query_jobs drop constraint query_jobs_sql_only_until_typed_dispatch;
  insert into morphy_private.query_jobs(id,org_id,database_id,actor_id,job_kind,idempotency_key_hash,
    request_hash,request_ciphertext,key_version,plan_hash,policy_version,schema_version)
    values(j,o,l,a,'federation_v1',repeat('1',64),h,cipher,'job-aesgcm-v2',h,h,h);
  insert into morphy_private.job_sources(org_id,job_id,source_role,database_id,dialect,source_schema,
    policy_digest,schema_digest,credential_fingerprint,compiled_plan_hash,compiler_version,grant_revision)
    values(o,j,'left',l,'postgres','public',h,h,h,h,'plan-v2',lr);
  begin
    perform morphy_private.consume_federation_approval(o,fresh,h,j);
    raise exception 'Consume with missing source accepted';
  exception when insufficient_privilege then null; end;
  insert into morphy_private.job_sources(org_id,job_id,source_role,database_id,dialect,source_schema,
    policy_digest,schema_digest,credential_fingerprint,compiled_plan_hash,compiler_version,grant_revision)
    values(o,j,'right',r,'sqlite',null,h,h,h,h,'plan-v2',rr);
  perform morphy_private.consume_federation_approval(o,fresh,h,j);
  if not exists(select 1 from morphy_private.federation_approvals where id=fresh
      and consumed_job_id=j and consumed_at is not null) then raise exception 'Consume failed'; end if;
  begin
    perform morphy_private.consume_federation_approval(o,fresh,h,j);
    raise exception 'Approval replay consumed twice';
  exception when insufficient_privilege then null; end;
  if exists(select 1 from morphy_private.claim_query_job(gen_random_uuid())) then
    raise exception 'Legacy worker claimed federation job';
  end if;
  delete from public.target_databases where org_id=o and id=r;
  if exists(select 1 from morphy_private.query_jobs where id=j)
    or exists(select 1 from morphy_private.federation_approvals where id=fresh)
    or exists(select 1 from morphy_private.federation_source_grants where org_id=o and database_id=r) then
    raise exception 'Source deletion left approval/grant/job metadata';
  end if;
end $$;
rollback;
