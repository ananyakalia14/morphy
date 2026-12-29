-- Disposable control plane only. Roll back all fixtures.
begin;
do $$
declare
  a uuid := gen_random_uuid(); b uuid := gen_random_uuid();
  o uuid; d uuid; w1 uuid := gen_random_uuid(); w2 uuid := gen_random_uuid();
  j morphy_private.query_jobs; replay morphy_private.query_jobs;
  claimed morphy_private.query_jobs; jid uuid; key1 text;
  h text := repeat('a',64); h2 text := repeat('b',64);
  payload bytea := decode(repeat('ab',29),'hex');
begin
  insert into auth.users(id) values(a),(b);
  insert into public.profiles(id,username,display_name) values
    (a,'jobs_'||left(replace(a::text,'-',''),12),'Jobs fixture'),
    (b,'jobs_'||left(replace(b::text,'-',''),12),'Other fixture');
  perform set_config('request.jwt.claim.sub',a::text,true);
  o:=public.create_workspace('Jobs fixture');
  d:=public.register_database(o,'Jobs source','postgres');
  if has_table_privilege('authenticated','morphy_private.query_jobs','SELECT')
     or has_table_privilege('anon','morphy_private.result_manifests','SELECT')
     or has_function_privilege('authenticated','morphy_private.claim_query_job(uuid)','EXECUTE')
     or has_function_privilege('anon','morphy_private.cancel_query_job(uuid,uuid,uuid)','EXECUTE') then
    raise exception 'Private grants leaked';
  end if;
  begin
    perform morphy_private.enqueue_query_job(o,d,b,h,h,payload,'v1',h,h,h,100);
    raise exception 'Outsider enqueue accepted';
  exception when insufficient_privilege then null; end;
  j:=morphy_private.enqueue_query_job(o,d,a,h,h,payload,'v1',h,h,h,100);
  jid:=j.id;
  replay:=morphy_private.enqueue_query_job(o,d,a,h,h,payload,'v1',h,h,h,100);
  if replay.id<>jid then raise exception 'Duplicate idempotency key'; end if;
  begin
    perform morphy_private.enqueue_query_job(o,d,a,h,h2,payload,'v1',h,h,h,100);
    raise exception 'Idempotency conflict accepted';
  exception when unique_violation then null; end;
  if morphy_private.cancel_query_job(jid,o,b) then raise exception 'Cross-actor cancellation'; end if;
  select * into strict claimed from morphy_private.claim_query_job(w1);
  if claimed.id<>jid or claimed.attempt<>1 or claimed.lease_epoch<>1 then raise exception 'Claim broken'; end if;
  if exists(select from morphy_private.claim_query_job(w2)) then raise exception 'Duplicate claim'; end if;
  if not morphy_private.heartbeat_query_job(jid,w1,1) then raise exception 'Heartbeat failed'; end if;
  if morphy_private.heartbeat_query_job(jid,w2,1) then raise exception 'Wrong worker heartbeat'; end if;
  update morphy_private.query_jobs set lease_expires_at=clock_timestamp()-interval '1 second' where id=jid;
  key1:='results/'||gen_random_uuid()::text||'.enc';
  if morphy_private.heartbeat_query_job(jid,w1,1)
    or morphy_private.publish_query_result(jid,w1,1,key1,h,h,10,38,'application/json','v1',clock_timestamp()+interval '1 hour') then
      raise exception 'Expired worker resurrected';
  end if;
  if morphy_private.reclaim_query_jobs()<>1 then raise exception 'Reclaim failed'; end if;
  select * into strict claimed from morphy_private.claim_query_job(w2);
  if claimed.id<>jid or claimed.attempt<>2 or claimed.lease_epoch<>2 then raise exception 'Fence failed'; end if;
  if morphy_private.publish_query_result(jid,w1,1,key1,h,h,10,38,'application/json','v1',clock_timestamp()+interval '1 hour') then
    raise exception 'Stale publication';
  end if;
  begin
    perform morphy_private.publish_query_result(jid,w2,2,key1,h,h,101,129,'application/json','v1',clock_timestamp()+interval '1 hour');
    raise exception 'Oversized publish accepted';
  exception when raise_exception then
    if sqlerrm<>'Result exceeds limit' then raise; end if;
  end;
  if not morphy_private.publish_query_result(jid,w2,2,key1,h,h,10,38,'application/json','v1',clock_timestamp()+interval '1 hour') then
    raise exception 'Publish failed';
  end if;
  if (select state from morphy_private.query_jobs where id=jid)<>'SUCCEEDED' or
     (select count(*) from morphy_private.result_manifests where job_id=jid and lease_epoch=2)<>1 then
    raise exception 'Atomic publication failed';
  end if;
  if morphy_private.cancel_query_job(jid,o,a) then raise exception 'Terminal state changed'; end if;
  j:=morphy_private.enqueue_query_job(o,d,a,h2,h,payload,'v1',h,h,h,100);
  jid:=j.id;
  select * into strict claimed from morphy_private.claim_query_job(w1);
  if not morphy_private.cancel_query_job(jid,o,a) or morphy_private.heartbeat_query_job(jid,w1,1) then raise exception 'Cancel failed'; end if;
  if morphy_private.publish_query_result(jid,w1,1,'results/'||gen_random_uuid()::text||'.enc',h,h,10,38,'application/json','v1',clock_timestamp()+interval '1 hour') then
    raise exception 'Cancelled publication accepted';
  end if;
  if not morphy_private.fail_query_job(jid,w1,1,'ADAPTER_UNAVAILABLE') then raise exception 'Cancel acknowledgement failed'; end if;
  if (select state from morphy_private.query_jobs where id=jid)<>'CANCELLED' then
    raise exception 'Cancel did not win retry';
  end if;
  j:=morphy_private.enqueue_query_job(o,d,a,repeat('c',64),h,payload,'v1',h,h,h,100);
  jid:=j.id;
  select * into strict claimed from morphy_private.claim_query_job(w1);
  if not morphy_private.fail_query_job(jid,w1,1,'ADAPTER_UNAVAILABLE') then raise exception 'Retry acknowledgement failed'; end if;
  if (select state from morphy_private.query_jobs where id=jid)<>'QUEUED' then raise exception 'Retry failed'; end if;
  if exists(select from morphy_private.claim_query_job(w2)) then raise exception 'Backoff ignored'; end if;
  update morphy_private.query_jobs set available_at=clock_timestamp()-interval '1 second' where id=jid;
  select * into strict claimed from morphy_private.claim_query_job(w2);
  if not morphy_private.fail_query_job(jid,w2,2,'POLICY_DENIED') then raise exception 'Failure acknowledgement failed'; end if;
  if (select state from morphy_private.query_jobs where id=jid)<>'FAILED' then raise exception 'Permanent failure retried'; end if;
end $$;
rollback;

