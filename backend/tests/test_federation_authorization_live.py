"""Staging-only permission and quota checks on disposable migrated PostgreSQL."""
import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest

from app.engine.federation.authorization import (
    FederationAuthorizationDenied, authorize_attempt, prepare_for_approval,
)
from app.engine.federation.plan import parse_plan
from app.engine.security import encrypt_uri


def test_preparation_off_by_default(monkeypatch):
    monkeypatch.delenv("MORPHY_FEDERATION_STAGING", raising=False)
    with pytest.raises(FederationAuthorizationDenied):
        asyncio.run(prepare_for_approval(None, uuid4(), uuid4(), None))
    monkeypatch.setenv("MORPHY_FEDERATION_STAGING", "1")
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(FederationAuthorizationDenied):
        asyncio.run(prepare_for_approval(None, uuid4(), uuid4(), None))


@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"), reason="Disposable migrated PostgreSQL only")
def test_prepare_and_reauthorize_two_csv_sources(monkeypatch):
    monkeypatch.setenv("MORPHY_FEDERATION_STAGING", "1")
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("MORPHY_QUOTAS_ENABLED", raising=False)

    async def scenario():
        dsn = os.environ["MORPHY_INTEGRATION_DSN"]
        cfg = SimpleNamespace(control_dsn=dsn, encryption_key=os.urandom(32), target_hosts=frozenset())
        actor = uuid4()
        org = None
        admin = await asyncpg.connect(dsn)
        try:
            async with admin.transaction():
                await admin.execute("INSERT INTO auth.users(id) VALUES($1)", actor)
                await admin.execute(
                    "INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Federation fixture')",
                    actor, "fauth_" + actor.hex[:12],
                )
                await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                org = await admin.fetchval("SELECT public.create_workspace('Federation authorization fixture')")
                left = await admin.fetchval("SELECT public.register_database($1,'Orders','sqlite')", org)
                right = await admin.fetchval("SELECT public.register_database($1,'Customers','sqlite')", org)
                role = await admin.fetchval("SELECT role_id FROM public.memberships WHERE org_id=$1 AND user_id=$2", org, actor)
                for source, cols, csv in (
                    (left, '{"records":["cust_key","amount"]}', "cust_key,amount\nK1,10\n"),
                    (right, '{"records":["cust_key","name"]}', "cust_key,name\nK1,Alice\n"),
                ):
                    await admin.execute(
                        "SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,'[]'::jsonb)",
                        org, source, role, cols,
                    )
                    await admin.execute("INSERT INTO morphy_private.connection_secrets VALUES($1,$2,'csv-v1')",
                                        source, encrypt_uri(csv, cfg.encryption_key, source))
                    assert await admin.fetchval(
                        "SELECT morphy_private.set_federation_source_grant($1,$2,true,$3::jsonb)",
                        org, source, '{"records":["cust_key"]}',
                    ) == 1

            plan = parse_plan({
                "version":1, "left":{"database_id":str(left),"table":"records"},
                "right":{"database_id":str(right),"table":"records"},
                "join":{"left_column":"cust_key","right_column":"cust_key","key_type":"text"},
                "output":[{"side":"left","column":"amount","alias":"amount"},
                          {"side":"right","column":"name","alias":"customer_name"}],
                "limits":{"input_rows_per_source":50,"input_bytes_total":100000,
                          "output_rows":50,"output_bytes":100000,"timeout_seconds":10},
            })
            approved = await prepare_for_approval(cfg, org, actor, plan)
            row = await admin.fetchrow("SELECT * FROM morphy_private.federation_approvals WHERE id=$1", approved.approval_id)
            assert row and row["approved_at"] is None
            async with admin.transaction():
                await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                assert await admin.fetchval("SELECT morphy_private.approve_federation_snapshot($1,$2,$3)",
                    org, approved.approval_id, approved.snapshot.snapshot_digest()) == approved.approval_id
            authorized = await authorize_attempt(cfg, org, actor, approved.snapshot)
            assert authorized.snapshot.snapshot_digest() == approved.snapshot.snapshot_digest()
            assert authorized.left.lease.database_id == left and authorized.right.lease.database_id == right
            counts = await admin.fetch(
                "SELECT day_count FROM morphy_private.api_quota_counters WHERE org_id=$1 AND operation IN ('federation_prepare','federation_attempt')", org,
            )
            assert sorted(r["day_count"] for r in counts) == [2,2,2,2]

            def must_not_connect(_):
                raise AssertionError("Denied authorization must not construct an adapter")

            with pytest.raises(FederationAuthorizationDenied):
                await authorize_attempt(cfg, org, uuid4(), approved.snapshot, adapter_factory=must_not_connect)
            async with admin.transaction():
                await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                await admin.execute("SELECT morphy_private.set_federation_source_grant($1,$2,false,'{}'::jsonb)", org, right)
            with pytest.raises(FederationAuthorizationDenied):
                await authorize_attempt(cfg, org, actor, approved.snapshot, adapter_factory=must_not_connect)
            with pytest.raises(FederationAuthorizationDenied):
                await prepare_for_approval(cfg, org, actor, plan, adapter_factory=must_not_connect)
        finally:
            if org is not None:
                await admin.execute("DELETE FROM public.organizations WHERE id=$1", org)
            await admin.execute("DELETE FROM auth.users WHERE id=$1", actor)
            await admin.close()

    asyncio.run(scenario())
