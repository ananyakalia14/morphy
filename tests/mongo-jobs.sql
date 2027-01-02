-- Disposable control plane only. Verifies migration 032 isolation and snapshots.
begin;
do $$
declare
  a uuid := gen_random_uuid();
  o uuid;
  other_o uuid;
  pg_db uuid;
  mongo_db uuid;
  other_mongo uuid;
  sql_j morphy_private.query_jobs;
  mongo_id uuid := gen_random_uuid();
  claimed morphy_private.query_jobs;
  h text := repeat('a', 64);
  h2 text := repeat('b', 64);
  cipher bytea := decode(repeat('ab', 29), 'hex');
  valid_cols jsonb := '{"orders":{"type":"collection","fields":{"order_id":"string","amount":"int"}}}'::jsonb;
begin
  insert into auth.users(id) values(a);
  insert into public.profiles(id, username, display_name)
    values(a, 'mongo_' || left(replace(a::text, '-', ''), 12), 'Mongo fixture');
  perform set_config('request.jwt.claim.sub', a::text, true);
  o := public.create_workspace('Mongo fixture');
  other_o := public.create_workspace('Other mongo fixture');
  pg_db := public.register_database(o, 'PG source', 'postgres');
  mongo_db := public.register_database(o, 'Mongo source', 'mongodb');
  other_mongo := public.register_database(other_o, 'Other mongo', 'mongodb');

  if has_table_privilege('authenticated', 'morphy_private.mongo_schema_snapshots', 'SELECT')
     or has_table_privilege('anon', 'morphy_private.mongo_schema_snapshots', 'INSERT')
     or has_function_privilege('authenticated', 'morphy_private.claim_mongo_job(uuid)', 'EXECUTE')
     or has_function_privilege('anon', 'morphy_private.claim_mongo_job(uuid)', 'EXECUTE') then
    raise exception 'Private MongoDB grants leaked';
  end if;
  if exists(select 1 from pg_roles where rolname='service_role') and (
     has_table_privilege('service_role', 'morphy_private.mongo_schema_snapshots', 'SELECT')
     or has_function_privilege('service_role', 'morphy_private.claim_mongo_job(uuid)', 'EXECUTE')) then
    raise exception 'Service role has private MongoDB access';
  end if;

  -- Mismatched key_version rejected.
  begin
    insert into morphy_private.query_jobs(id, org_id, database_id, actor_id, job_kind,
      idempotency_key_hash, request_hash, request_ciphertext, key_version, plan_hash, policy_version, schema_version)
    values(gen_random_uuid(), o, mongo_db, a, 'mongo_read_v1', repeat('1', 64), h, cipher, 'job-aesgcm-v1', h, h, h);
    raise exception 'Mismatched mongo key_version accepted';
  exception when check_violation then null; end;

  -- Valid mongo_read_v1 and sql_v1 records coexist with strict claim isolation.
  sql_j := morphy_private.enqueue_query_job(o, pg_db, a, repeat('2', 64), h, cipher, 'v1', h, h, h, 100);
  insert into morphy_private.query_jobs(id, org_id, database_id, actor_id, job_kind,
    idempotency_key_hash, request_hash, request_ciphertext, key_version, plan_hash, policy_version, schema_version)
  values(mongo_id, o, mongo_db, a, 'mongo_read_v1', repeat('3', 64), h, cipher, 'mongo-job-aesgcm-v1', h, h, h);
  update morphy_private.query_jobs set available_at = clock_timestamp() - interval '1 hour' where id = mongo_id;

  -- Legacy SQL worker MUST NOT claim mongo_read_v1; claims only sql_v1.
  select * into strict claimed from morphy_private.claim_query_job(gen_random_uuid());
  if claimed.id <> sql_j.id or claimed.job_kind <> 'sql_v1' then
    raise exception 'Legacy worker claimed mongo_read_v1 job';
  end if;
  if exists(select 1 from morphy_private.claim_query_job(gen_random_uuid())) then
    raise exception 'Legacy worker saw mongo_read_v1 job';
  end if;
  if exists(select 1 from morphy_private.claim_federation_job(gen_random_uuid())) then
    raise exception 'Federation worker saw mongo_read_v1 job';
  end if;

  -- MongoDB worker claims ONLY mongo_read_v1.
  select * into strict claimed from morphy_private.claim_mongo_job(gen_random_uuid());
  if claimed.id <> mongo_id or claimed.job_kind <> 'mongo_read_v1' then
    raise exception 'MongoDB worker failed to claim mongo_read_v1 job';
  end if;

  -- Payload immutability enforced.
  begin
    update morphy_private.query_jobs set plan_hash = h2 where id = mongo_id;
    raise exception 'Mutable mongo payload accepted';
  exception when check_violation then null; end;

  -- Schema snapshot validation rejects views, unsupported types, and cross-tenant rows.
  begin
    insert into morphy_private.mongo_schema_snapshots(org_id, database_id, database_name, collections, snapshot_digest, updated_by)
    values(o, mongo_db, 'morphy_fixture', '{"orders":{"type":"view","fields":{"id":"string"}}}'::jsonb, h, a);
    raise exception 'View snapshot accepted';
  exception when check_violation then null; end;
  begin
    insert into morphy_private.mongo_schema_snapshots(org_id, database_id, database_name, collections, snapshot_digest, updated_by)
    values(o, mongo_db, 'morphy_fixture', '{"orders":{"type":"collection","fields":{"id":"object"}}}'::jsonb, h, a);
    raise exception 'Unsupported BSON type accepted';
  exception when check_violation then null; end;
  begin
    insert into morphy_private.mongo_schema_snapshots(org_id, database_id, database_name, collections, snapshot_digest, updated_by)
    values(o, other_mongo, 'morphy_fixture', valid_cols, h, a);
    raise exception 'Cross-tenant snapshot accepted';
  exception when foreign_key_violation then null; end;

  insert into morphy_private.mongo_schema_snapshots(org_id, database_id, database_name, collections, snapshot_digest, updated_by)
  values(o, mongo_db, 'morphy_fixture', valid_cols, h, a);

  -- Deleting source cascades snapshot.
  delete from public.target_databases where id = mongo_db and org_id = o;
  if exists(select 1 from morphy_private.mongo_schema_snapshots where database_id = mongo_db) then
    raise exception 'MongoDB snapshot did not cascade on source deletion';
  end if;
end $$;
rollback;
