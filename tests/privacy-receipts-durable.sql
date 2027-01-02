-- Disposable control plane only. Verifies migration 034 durable privacy receipts & nonces.
begin;
do $$
declare
  a uuid := gen_random_uuid();
  o uuid;
  rid uuid := gen_random_uuid();
  gid uuid := gen_random_uuid();
  h text := repeat('a', 64);
  nh text := repeat('b', 64);
begin
  insert into auth.users(id) values(a);
  insert into public.profiles(id, username, display_name)
    values(a, 'priv_' || left(replace(a::text, '-', ''), 12), 'Privacy fixture');
  perform set_config('request.jwt.claim.sub', a::text, true);
  o := public.create_workspace('Privacy fixture');

  if has_table_privilege('authenticated', 'morphy_private.privacy_receipts', 'SELECT')
     or has_table_privilege('anon', 'morphy_private.privacy_dispatch_nonces', 'INSERT')
     or has_table_privilege('authenticated', 'morphy_private.privacy_consumed_grants', 'SELECT') then
    raise exception 'Durable privacy grants leaked';
  end if;
  if exists(select 1 from pg_roles where rolname='service_role') and
     has_table_privilege('service_role', 'morphy_private.privacy_receipts', 'SELECT') then
    raise exception 'Service role has durable privacy receipt access';
  end if;

  insert into morphy_private.privacy_receipts(
    receipt_id, org_id, actor_id, timestamp_utc, policy_version, provider, model,
    sanitized_question, sanitized_outbound_content, payload_sha256, payload_bytes,
    dispatch_status, disclaimer
  ) values (
    rid, o, a, '2027-01-02T12:00:00+00:00', 'egress-alpha-3', 'dry-run', 'none',
    'count orders', '', h, 42, 'prepared', 'Defense in depth only.'
  );

  -- Immutability enforced on UPDATE and direct DELETE.
  begin
    update morphy_private.privacy_receipts set provider = 'evil' where receipt_id = rid;
    raise exception 'Mutable privacy receipt accepted';
  exception when check_violation then null; end;
  begin
    delete from morphy_private.privacy_receipts where receipt_id = rid;
    raise exception 'Direct privacy receipt deletion accepted';
  exception when check_violation then null; end;

  -- Nonce and grant uniqueness enforced globally.
  insert into morphy_private.privacy_dispatch_nonces(nonce_sha256, org_id, actor_id, grant_id)
  values(nh, o, a, gid);
  begin
    insert into morphy_private.privacy_dispatch_nonces(nonce_sha256, org_id, actor_id, grant_id)
    values(nh, o, a, gen_random_uuid());
    raise exception 'Replayed nonce accepted';
  exception when unique_violation then null; end;

  insert into morphy_private.privacy_consumed_grants(grant_id, org_id, actor_id, job_id, purpose, policy_version)
  values(gid, o, a, gen_random_uuid(), 'synthetic_benchmark', 'egress-alpha-3');
  begin
    insert into morphy_private.privacy_consumed_grants(grant_id, org_id, actor_id, job_id, purpose, policy_version)
    values(gid, o, a, gen_random_uuid(), 'synthetic_benchmark', 'egress-alpha-3');
    raise exception 'Replayed grant accepted';
  exception when unique_violation then null; end;
end $$;
rollback;
