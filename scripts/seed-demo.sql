-- Idempotent synthetic-only seed data for the zero-cost MORPHY local demo.
-- Contains ZERO real personal data, credentials, or production identifiers.
begin;

create schema if not exists demo_data;

create table if not exists demo_data.customers (
  id integer primary key,
  name text not null,
  region text not null,
  plan text not null,
  email text not null
);

create table if not exists demo_data.orders (
  id integer primary key,
  customer_id integer not null references demo_data.customers(id),
  product text not null,
  amount numeric(10, 2) not null,
  region text not null,
  status text not null,
  ordered_at date not null
);

insert into demo_data.customers(id, name, region, plan, email) values
  (1, 'Studio Koto (Synthetic)', 'APAC', 'enterprise', 'demo1@example.test'),
  (2, 'Northstar Labs (Synthetic)', 'APAC', 'growth', 'demo2@example.test'),
  (3, 'Orbit Systems (Synthetic)', 'EMEA', 'enterprise', 'demo3@example.test'),
  (4, 'Paper & Pixels (Synthetic)', 'APAC', 'starter', 'demo4@example.test'),
  (5, 'Westward Co. (Synthetic)', 'AMER', 'growth', 'demo5@example.test')
on conflict (id) do nothing;

insert into demo_data.orders(id, customer_id, product, amount, region, status, ordered_at) values
  (101, 1, 'Analytics', 2400.00, 'APAC', 'paid', '2026-08-10'),
  (102, 2, 'Workspace', 960.00, 'APAC', 'paid', '2026-08-17'),
  (103, 3, 'Analytics', 7800.00, 'EMEA', 'paid', '2026-08-22'),
  (104, 1, 'Connectors', 1250.00, 'APAC', 'paid', '2026-09-05'),
  (105, 4, 'Workspace', 320.00, 'APAC', 'pending', '2026-09-13'),
  (106, 2, 'Analytics', 1850.00, 'APAC', 'paid', '2026-09-18'),
  (107, 5, 'Connectors', 4200.00, 'AMER', 'paid', '2026-10-01'),
  (108, 1, 'Workspace', 1100.00, 'APAC', 'paid', '2026-10-06')
on conflict (id) do nothing;

-- Deterministic synthetic workspace & reviewer personas (local demo only).
do $$
declare
  v_owner_id uuid := '11111111-1111-4111-8111-111111111111';
  v_reviewer_id uuid := '22222222-2222-4222-8222-222222222222';
  v_org_id uuid;
  v_pg_db_id uuid;
  v_mongo_db_id uuid;
  v_receipt_id uuid := '33333333-3333-4333-8333-333333333333';
begin
  insert into auth.users(id) values (v_owner_id), (v_reviewer_id) on conflict (id) do nothing;
  insert into public.profiles(id, username, display_name) values
    (v_owner_id, 'demo_owner', 'Demo Owner (Synthetic)'),
    (v_reviewer_id, 'demo_reviewer', 'Demo Reviewer (Synthetic)')
  on conflict (id) do nothing;

  if not exists (select 1 from public.organizations where name = 'MORPHY Local Demo Lab') then
    perform set_config('request.jwt.claim.sub', v_owner_id::text, true);
    v_org_id := public.create_workspace('MORPHY Local Demo Lab');
    v_pg_db_id := public.register_database(v_org_id, 'Demo Commerce PG', 'postgres');
    v_mongo_db_id := public.register_database(v_org_id, 'Demo Orders Mongo', 'mongodb');

    insert into morphy_private.mongo_schema_snapshots(
      org_id, database_id, database_name, collections, snapshot_digest, updated_by
    ) values (
      v_org_id,
      v_mongo_db_id,
      'morphy_fixture',
      '{"orders":{"type":"collection","fields":{"amount":"int","order_id":"string","paid":"bool","region":"string","seq":"long","tenant_id":"string"}}}'::jsonb,
      '238f7e4383aab8ff32b6b68fc82b825760c34023344db63f93a5674ddb149523',
      v_owner_id
    ) on conflict (org_id, database_id) do nothing;

    insert into morphy_private.privacy_receipts(
      receipt_id, org_id, actor_id, timestamp_utc, policy_version, provider, model,
      sanitized_question, sanitized_outbound_content, masked_categories,
      payload_sha256, payload_bytes, dispatch_status, disclaimer
    ) values (
      v_receipt_id, v_org_id, v_owner_id, '2027-01-02T12:00:00+00:00',
      'egress-alpha-3', 'dry-run', 'synthetic-demo',
      'Show APAC revenue by product (no PII)', '[REDACTED:email]',
      '["email"]'::jsonb, null, 0, 'blocked',
      'Heuristic masking and pattern inspection provide defense in depth only; they are not formal differential privacy and do not prove complete PII detection.'
    ) on conflict (receipt_id) do nothing;
  end if;
end $$;

commit;
