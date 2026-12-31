-- Disposable control plane only; synthetic weighted quota counters roll back.
begin;
do $$
declare a uuid:=gen_random_uuid(); b uuid:=gen_random_uuid(); o uuid; o2 uuid; n integer;
begin
  insert into auth.users(id) values(a),(b);
  insert into public.profiles(id,username,display_name) values
    (a,'fq_'||left(replace(a::text,'-',''),12),'Quota fixture'),
    (b,'fq_'||left(replace(b::text,'-',''),12),'Other quota fixture');
  perform set_config('request.jwt.claim.sub',a::text,true);
  o:=public.create_workspace('Weighted quota fixture');
  o2:=public.create_workspace('Other quota fixture');
  if morphy_private.consume_api_quota(o,b,'federation_prepare')<>-1 then
    raise exception 'Outsider charged or authorized';
  end if;
  if exists(select 1 from morphy_private.api_quota_counters where org_id=o) then
    raise exception 'Unauthorized operation recorded';
  end if;
  if morphy_private.consume_api_quota(o,a,'federation_prepare')<>0 then raise exception 'Prepare charge failed'; end if;
  if (select count(*) from morphy_private.api_quota_counters where org_id=o
       and operation='federation_prepare' and day_count=2 and minute_count=2)<>2 then
    raise exception 'Prepare must charge two units to both scopes';
  end if;
  update morphy_private.api_quota_counters set day_count=99 where org_id=o and actor_id=a and operation='federation_prepare';
  if morphy_private.consume_api_quota(o,a,'federation_prepare')<=0 then raise exception 'Actor 99+2 exceeded limit'; end if;
  if (select day_count from morphy_private.api_quota_counters where org_id=o and actor_id is null and operation='federation_prepare')<>2
    or (select day_count from morphy_private.api_quota_counters where org_id=o and actor_id=a and operation='federation_prepare')<>99 then
    raise exception 'Denied actor charge partially consumed budget';
  end if;
  update morphy_private.api_quota_counters set day_count=case when actor_id is null then 399 else 0 end
    where org_id=o and operation='federation_prepare';
  if morphy_private.consume_api_quota(o,a,'federation_prepare')<=0 then raise exception 'Org 399+2 exceeded limit'; end if;
  if (select day_count from morphy_private.api_quota_counters where org_id=o and actor_id=a and operation='federation_prepare')<>0 then
    raise exception 'Denied org charge consumed actor budget';
  end if;
  if morphy_private.consume_api_quota(o,a,'federation_attempt')<>0
    or morphy_private.consume_api_quota(o2,a,'federation_prepare')<>0
    or morphy_private.consume_api_quota(o,a,'federation_approval')<>0
    or morphy_private.consume_api_quota(o,a,'federation_submit')<>0
    or morphy_private.consume_api_quota(o,a,'query')<>0 then raise exception 'Independent categories failed'; end if;
  if (select count(*) from morphy_private.api_quota_counters where org_id=o2 and operation='federation_prepare' and day_count=2)<>2
    or (select count(*) from morphy_private.api_quota_counters where org_id=o and operation='federation_attempt' and day_count=2)<>2
    or (select count(*) from morphy_private.api_quota_counters where org_id=o and operation in ('federation_approval','federation_submit','query') and day_count=1)<>6 then
    raise exception 'Weighted or legacy charge units incorrect';
  end if;
end $$;
rollback;
