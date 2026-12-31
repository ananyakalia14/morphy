"""Live disposable PostgreSQL approval races; no federation jobs are enabled."""
from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import asyncpg
import pytest


@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"), reason="Disposable migrated PostgreSQL only")
def test_approval_race_and_grant_revocation():
    async def scenario():
        dsn = os.environ["MORPHY_INTEGRATION_DSN"]
        actor = uuid4()
        org = None
        admin = await asyncpg.connect(dsn)
        h = "a" * 64
        try:
            async with admin.transaction():
                await admin.execute("INSERT INTO auth.users(id) VALUES($1)", actor)
                await admin.execute(
                    "INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Race fixture')",
                    actor, "frace_" + actor.hex[:12],
                )
                await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                org = await admin.fetchval("SELECT public.create_workspace('Approval race fixture')")
                left = await admin.fetchval("SELECT public.register_database($1,'Orders','postgres')", org)
                right = await admin.fetchval("SELECT public.register_database($1,'Customers','sqlite')", org)
                role = await admin.fetchval("SELECT role_id FROM public.memberships WHERE org_id=$1 AND user_id=$2", org, actor)
                for source, cols in ((left, '{"orders":["customer_id"]}'), (right, '{"customers":["id"]}')):
                    await admin.execute(
                        "SELECT public.save_permission($1,$2,$3,NULL,'QUERY_ONLY',$4::jsonb,'[]'::jsonb)",
                        org, source, role, cols,
                    )
                    assert await admin.fetchval(
                        "SELECT morphy_private.set_federation_source_grant($1,$2,true,$3::jsonb)",
                        org, source, cols,
                    ) == 1

            async def prepare():
                async with admin.transaction():
                    await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                    return await admin.fetchval(
                        "SELECT morphy_private.prepare_federation_approval($1,$2,$3,$4,'orders','customer_id','customers','id',1,1)",
                        org, h, left, right,
                    )

            approval = await prepare()
            ready = asyncio.Event()
            entered = 0

            async def approve(pid, *, barrier=False):
                nonlocal entered
                conn = await asyncpg.connect(dsn)
                try:
                    async with conn.transaction():
                        await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                        if barrier:
                            entered += 1
                            if entered == 2:
                                ready.set()
                            await asyncio.wait_for(ready.wait(), timeout=5)
                        return await conn.fetchval(
                            "SELECT morphy_private.approve_federation_snapshot($1,$2,$3)", org, pid, h,
                        )
                except asyncpg.InsufficientPrivilegeError:
                    return None
                finally:
                    await conn.close()

            results = await asyncio.wait_for(
                asyncio.gather(approve(approval, barrier=True), approve(approval, barrier=True)), timeout=15
            )
            assert results.count(approval) == 1 and results.count(None) == 1
            assert await admin.fetchval(
                "SELECT count(*) FROM public.audit_events WHERE org_id=$1 AND action='federation.approved' AND subject_id=$2",
                org, approval,
            ) == 1

            pending = await prepare()
            # Revoke while holding the org lock. A competing approval can only
            # proceed after commit, at which point the grant revision is stale.
            async with admin.transaction():
                await admin.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
                assert await admin.fetchval(
                    "SELECT morphy_private.set_federation_source_grant($1,$2,false,'{}'::jsonb)", org, right,
                ) == 2
                contender = asyncio.create_task(approve(pending))
                await asyncio.sleep(0.1)
                assert not contender.done()
            assert await asyncio.wait_for(contender, timeout=10) is None
            assert not await admin.fetchval(
                "SELECT approved_at IS NOT NULL FROM morphy_private.federation_approvals WHERE id=$1", pending,
            )
        finally:
            if org is not None:
                await admin.execute("DELETE FROM public.organizations WHERE id=$1", org)
            await admin.execute("DELETE FROM auth.users WHERE id=$1", actor)
            await admin.close()

    asyncio.run(scenario())
