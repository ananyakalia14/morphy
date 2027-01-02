-- Disposable control plane only. Verifies migration 033 MCP human approvals.
begin;
do $$
declare
  proposer uuid := gen_random_uuid();
  reviewer uuid := gen_random_uuid();
  o uuid;
  other_o uuid;
  db uuid;
  j morphy_private.query_jobs;
  h text := repeat('a', 64);
  cipher bytea := decode(repeat('ab', 29), 'hex');
  sql_aid uuid;
  res_aid uuid;
  exp_aid uuid;
begin
  insert into auth.users(id) values(proposer), (reviewer);
  insert into public.profiles(id, username, display_name) values
    (proposer, 'mcpp_' || left(replace(proposer::text, '-', ''), 12), 'Proposer'),
    (reviewer, 'mcpr_' || left(replace(reviewer::text, '-', ''), 12), 'Reviewer');
  perform set_config('request.jwt.claim.sub', proposer::text, true);
  o := public.create_workspace('MCP approval fixture');
  other_o := public.create_workspace('Other MCP org');
  db := public.register_database(o, 'MCP source', 'postgres');
  j := morphy_private.enqueue_query_job(o, db, proposer, repeat('1', 64), h, cipher, 'v1', h, h, h, 100);

  if has_table_privilege('authenticated', 'morphy_private.mcp_sql_approvals', 'SELECT')
     or has_table_privilege('anon', 'morphy_private.mcp_export_authorizations', 'SELECT')
     or has_table_privilege('authenticated', 'morphy_private.mcp_result_authorizations', 'INSERT') then
    raise exception 'MCP approval grants leaked';
  end if;
  if exists(select 1 from pg_roles where rolname='service_role') and
     has_table_privilege('service_role', 'morphy_private.mcp_sql_approvals', 'SELECT') then
    raise exception 'Service role has MCP approval access';
  end if;

  insert into morphy_private.mcp_sql_approvals(org_id, database_id, proposer_id, sql_sha256, policy_version, schema_version, expires_at)
  values(o, db, proposer, h, 'pol-1', 'sch-1', clock_timestamp() + interval '10 minutes')
  returning approval_id into sql_aid;

  -- Self-approval rejected by CHECK constraint.
  begin
    update morphy_private.mcp_sql_approvals set status='approved', approver_id=proposer, decided_at=clock_timestamp()
    where approval_id = sql_aid;
    raise exception 'Self-approval accepted on SQL approval';
  exception when check_violation then null; end;

  update morphy_private.mcp_sql_approvals set status='approved', approver_id=reviewer, decided_at=clock_timestamp()
  where approval_id = sql_aid;

  -- Result authorization must stay withheld_only=true.
  begin
    insert into morphy_private.mcp_result_authorizations(org_id, database_id, job_id, manifest_epoch, policy_version, proposer_id, withheld_only, expires_at)
    values(o, db, j.id, 1, 'pol-1', proposer, false, clock_timestamp() + interval '10 minutes');
    raise exception 'Raw-row result authorization accepted';
  exception when check_violation then null; end;

  insert into morphy_private.mcp_result_authorizations(org_id, database_id, job_id, manifest_epoch, policy_version, proposer_id, withheld_only, expires_at)
  values(o, db, j.id, 1, 'pol-1', proposer, true, clock_timestamp() + interval '10 minutes')
  returning approval_id into res_aid;

  -- Export authorization rejects remote_authorized=true while pending.
  begin
    insert into morphy_private.mcp_export_authorizations(org_id, database_id, job_id, manifest_epoch, format, proposer_id, remote_authorized, status, expires_at)
    values(o, db, j.id, 1, 'csv', proposer, true, 'pending', clock_timestamp() + interval '10 minutes');
    raise exception 'Pending remote export auth accepted';
  exception when check_violation then null; end;

  insert into morphy_private.mcp_export_authorizations(org_id, database_id, job_id, manifest_epoch, format, proposer_id, expires_at)
  values(o, db, j.id, 1, 'csv', proposer, clock_timestamp() + interval '10 minutes')
  returning approval_id into exp_aid;
  update morphy_private.mcp_export_authorizations set status='approved', approver_id=reviewer, remote_authorized=true, decided_at=clock_timestamp()
  where approval_id = exp_aid;

  -- Cross-tenant FK rejected.
  begin
    insert into morphy_private.mcp_sql_approvals(org_id, database_id, proposer_id, sql_sha256, policy_version, schema_version, expires_at)
    values(other_o, db, proposer, h, 'pol-1', 'sch-1', clock_timestamp() + interval '10 minutes');
    raise exception 'Cross-tenant SQL approval accepted';
  exception when foreign_key_violation then null; end;
end $$;
rollback;
