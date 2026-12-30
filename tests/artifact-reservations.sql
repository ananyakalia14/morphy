-- Disposable control plane only. Roll back all fixtures.
begin;
do $$
declare
  a uuid := gen_random_uuid();
  o uuid; d uuid; w1 uuid := gen_random_uuid(); w2 uuid := gen_random_uuid();
  j morphy_private.query_jobs; claimed morphy_private.query_jobs;
  h text := repeat('a',64);
  payload bytea := decode(repeat('ab',29),'hex');
  obj1 text := 'results/'||gen_random_uuid()::text||'.enc';
  obj2 text := 'results/'||gen_random_uuid()::text||'.enc';
  obj3 text := 'results/'||gen_random_uuid()::text||'.enc';
begin
  if has_table_privilege('authenticated','morphy_private.result_artifact_reservations','SELECT')
     or has_table_privilege('anon','morphy_private.result_artifact_reservations','SELECT')
     or has_function_privilege('authenticated','morphy_private.reserve_result_artifact(text,uuid,uuid,bigint)','EXECUTE')
     or has_function_privilege('anon','morphy_private.reclaim_stale_reservations(integer)','EXECUTE') then
    raise exception 'Reservation private grants leaked';
  end if;

  insert into auth.users(id) values(a);
  insert into public.profiles(id,username,display_name) values(a,'res_'||left(replace(a::text,'-',''),12),'Res fixture');
  perform set_config('request.jwt.claim.sub',a::text,true);
  o := public.create_workspace('Res fixture');
  d := public.register_database(o,'Res source','postgres');

  -- 1) Active reservation cannot be reclaimed even when old (never age-only).
  j := morphy_private.enqueue_query_job(o,d,a,repeat('1',64),h,payload,'v1',h,h,h,100);
  select * into strict claimed from morphy_private.claim_query_job(w1);
  if morphy_private.reserve_result_artifact(obj1,claimed.id,w2,1) then
    raise exception 'Wrong worker reserved artifact';
  end if;
  if not morphy_private.reserve_result_artifact(obj1,claimed.id,w1,1) then
    raise exception 'Valid reservation failed';
  end if;
  -- Duplicate reservation for same (job_id, lease_epoch) denied.
  if morphy_private.reserve_result_artifact(obj2,claimed.id,w1,1) then
    raise exception 'Duplicate attempt reservation allowed';
  end if;
  update morphy_private.result_artifact_reservations
    set reserved_at = clock_timestamp() - interval '10 days' where object_key = obj1;
  if morphy_private.reclaim_stale_reservations(50) <> 0 then
    raise exception 'Active reservation was reclaimed solely by age';
  end if;

  -- 2) Unreserved publication must fail.
  if morphy_private.publish_reserved_result(claimed.id,w1,1,obj2,h,h,10,38,'application/json','v1',clock_timestamp()+interval '1 hour') then
    raise exception 'Unreserved publish succeeded';
  end if;

  -- 3) Valid reserved publication marks PUBLISHED atomically.
  if not morphy_private.publish_reserved_result(claimed.id,w1,1,obj1,h,h,10,38,'application/json','v1',clock_timestamp()+interval '1 hour') then
    raise exception 'Reserved publish failed';
  end if;
  if (select state from morphy_private.result_artifact_reservations where object_key=obj1) <> 'PUBLISHED' then
    raise exception 'Reservation not marked PUBLISHED';
  end if;

  -- 4) Expired worker lease transitions RESERVED -> CLEANUP_PENDING and queues cleanup.
  j := morphy_private.enqueue_query_job(o,d,a,repeat('2',64),h,payload,'v1',h,h,h,100);
  select * into strict claimed from morphy_private.claim_query_job(w1);
  perform morphy_private.reserve_result_artifact(obj2,claimed.id,w1,1);
  update morphy_private.query_jobs set lease_expires_at = clock_timestamp() - interval '1 second' where id = claimed.id;
  if morphy_private.reclaim_stale_reservations(50) <> 1 then
    raise exception 'Expired reservation not reclaimed';
  end if;
  if (select state from morphy_private.result_artifact_reservations where object_key=obj2) <> 'CLEANUP_PENDING'
     or not exists(select 1 from morphy_private.result_cleanup_queue where object_key=obj2) then
    raise exception 'Reclaimed reservation not queued for durable cleanup';
  end if;

  -- 5) Cascade deletion of parent org leaves uncommitted reservation reclaimable.
  j := morphy_private.enqueue_query_job(o,d,a,repeat('3',64),h,payload,'v1',h,h,h,100);
  select * into strict claimed from morphy_private.claim_query_job(w2);
  perform morphy_private.reserve_result_artifact(obj3,claimed.id,w2,1);
  delete from public.organizations where id = o;
  if morphy_private.reclaim_stale_reservations(50) <> 1 then
    raise exception 'Cascaded uncommitted reservation not reclaimed';
  end if;
  if not exists(select 1 from morphy_private.result_cleanup_queue where object_key=obj3) then
    raise exception 'Cascaded reservation missing from cleanup queue';
  end if;
end $$;
rollback;
