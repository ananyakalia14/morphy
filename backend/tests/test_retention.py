"""Retention regression against a disposable migrated control plane."""
import asyncio
import os
from uuid import uuid4
from types import SimpleNamespace

import asyncpg
import pytest

from app.engine import retention


def test_batch_bounds():
    async def check():
        for limit in (0,101,True):
            with pytest.raises(ValueError):
                await retention.sweep(None,None,limit)
    asyncio.run(check())


@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"),reason="Disposable PostgreSQL required")
def test_retention_failure_cascade_concurrency_and_history(tmp_path):
    async def check():
        c=await asyncpg.connect(os.environ["MORPHY_INTEGRATION_DSN"])
        other=await asyncpg.connect(os.environ["MORPHY_INTEGRATION_DSN"])
        actor,worker=uuid4(),uuid4()
        org=None
        keys=[]
        job_ids=[]
        calls=[]
        failures=set()
        try:
            async with c.transaction():
                await c.execute("INSERT INTO auth.users(id) VALUES($1)",actor)
                await c.execute("INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Retention test')",
                                actor,"ret_"+actor.hex[:16])
                await c.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor))
                org=await c.fetchval("SELECT public.create_workspace('Retention test')")
                db=await c.fetchval("SELECT public.register_database($1,'Fixture','sqlite')",org)
            assert not await c.fetchval("SELECT has_table_privilege('authenticated','morphy_private.result_cleanup_queue','SELECT')")
            assert not await c.fetchval("SELECT has_function_privilege('anon','morphy_private.remember_deleted_result()','EXECUTE')")
            digest="a"*64
            async def fixture(expired):
                j=await c.fetchrow("SELECT * FROM morphy_private.enqueue_query_job($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
                    org,db,actor,uuid4().hex*2,digest,b"x"*29,"v1",digest,digest,digest,100)
                jid=j["id"];job_ids.append(jid)
                claim=await c.fetchrow("SELECT * FROM morphy_private.claim_query_job($1)",worker)
                assert claim["id"]==jid
                key=f"results/{uuid4()}.enc";keys.append(key)
                path=tmp_path/key
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"synthetic disposable ciphertext")
                assert await c.fetchval("""SELECT morphy_private.publish_query_result(
                    $1,$2,$3,$4,$5,$6,10,38,'application/json','v1',clock_timestamp()+interval '1 hour')""",
                    jid,worker,claim["lease_epoch"],key,digest,digest)
                await c.execute("INSERT INTO morphy_private.result_exports(job_id,format) VALUES($1,'csv')",jid)
                if expired:
                    await c.execute("""UPDATE morphy_private.result_manifests
                       SET created_at=clock_timestamp()-interval '2 hours',expires_at=clock_timestamp()-interval '1 hour'
                       WHERE job_id=$1""",jid)
                return jid,key
            e,ek=await fixture(True)
            l,lk=await fixture(False)
            doomed,dk=await fixture(False)
            failures.add(ek)
            try:
                from app.engine.results.store import LocalEncryptedStore
                actual_store=LocalEncryptedStore(tmp_path,b'r'*32)
            except ImportError:
                actual_store=None
            class Store:
                async def delete(self,key):
                    calls.append(key)
                    await asyncio.sleep(.01)
                    if key in failures:
                        raise OSError("synthetic failure")
                    if actual_store is not None:
                        await actual_store.delete(key)
                    else:
                        (tmp_path/key).unlink(missing_ok=True)
            store=Store()
            first=await retention.sweep(c,store)
            assert first.queued==1 and first.retry==1 and first.deleted==0
            assert (tmp_path/ek).exists()
            assert await c.fetchval("SELECT attempts FROM morphy_private.result_cleanup_queue WHERE object_key=$1",ek)==1
            assert await c.fetchval("SELECT count(*) FROM morphy_private.result_manifests WHERE job_id=$1",e)==1
            assert await c.fetchval("SELECT count(*) FROM morphy_private.result_exports WHERE job_id=$1",e)==1
            # Cascade deletion keeps a durable ticket independent of parents.
            await c.execute("DELETE FROM morphy_private.query_jobs WHERE id=$1",doomed)
            assert await c.fetchval("SELECT job_id FROM morphy_private.result_cleanup_queue WHERE object_key=$1",dk)==doomed
            # Retry now and run two sweepers concurrently. No duplicate storage deletion.
            failures.clear()
            await c.execute("UPDATE morphy_private.result_cleanup_queue SET next_attempt_at=clock_timestamp() WHERE object_key=$1",ek)
            before=len(calls)
            reports=await asyncio.gather(retention.sweep(c,store),retention.sweep(other,store))
            assert sum(r.deleted for r in reports)==2
            assert sorted(calls[before:])==sorted([ek,dk])
            assert not (tmp_path/ek).exists() and not (tmp_path/dk).exists()
            assert (tmp_path/lk).exists()
            assert await c.fetchval("SELECT count(*) FROM morphy_private.result_exports WHERE job_id=$1",e)==0
            assert await c.fetchval("SELECT count(*) FROM morphy_private.query_jobs WHERE id=$1",e)==1
            # An accidental ticket for a live manifest is deferred, never deleted.
            await c.execute("INSERT INTO morphy_private.result_cleanup_queue(object_key,job_id) VALUES($1,$2)",lk,l)
            assert await retention.delete_one(c,store)=="deferred"
            assert (tmp_path/lk).exists()
            await c.execute("DELETE FROM morphy_private.result_cleanup_queue WHERE object_key=$1",lk)
            # Preserve idempotency history for seven days; keep active result even if job is old.
            await c.execute("UPDATE morphy_private.query_jobs SET finished_at=clock_timestamp()-interval '8 days' WHERE id=ANY($1::uuid[])",[e,l])
            assert await retention.purge_old_jobs(c)==1
            assert await c.fetchval("SELECT count(*) FROM morphy_private.query_jobs WHERE id=$1",l)==1
            # Normal organization cascade keeps deletion intent for the live result.
            await c.execute("DELETE FROM public.organizations WHERE id=$1",org)
            org=None
            assert await c.fetchval("SELECT job_id FROM morphy_private.result_cleanup_queue WHERE object_key=$1",lk)==l
            assert (await retention.sweep(c,store)).deleted==1
            assert not (tmp_path/lk).exists()
        finally:
            if org:
                await c.execute("DELETE FROM public.organizations WHERE id=$1",org)
            await c.execute("DELETE FROM morphy_private.result_cleanup_queue WHERE object_key=ANY($1::text[])",keys)
            await c.execute("DELETE FROM auth.users WHERE id=$1",actor)
            await c.close();await other.close()
    asyncio.run(check())

