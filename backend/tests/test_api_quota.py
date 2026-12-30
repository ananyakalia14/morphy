"""Quota failure modes and real PostgreSQL cross-connection concurrency."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from fastapi import HTTPException

from app.engine import api, jobs_api, quota, result_api


def test_opt_in_and_safe_errors(monkeypatch):
    org, actor = uuid4(), uuid4()
    connection = SimpleNamespace(fetchval=AsyncMock(), close=AsyncMock())
    control = AsyncMock(return_value=connection)
    monkeypatch.setattr(api, "control", control)
    monkeypatch.delenv("MORPHY_QUOTAS_ENABLED", raising=False)
    asyncio.run(quota.enforce(None, org, actor, "query"))
    control.assert_not_awaited()

    monkeypatch.setenv("MORPHY_QUOTAS_ENABLED", "1")
    for value, status in [(0, None), (-1, 403), (17, 429), (None, 503), (86401, 503)]:
        connection.fetchval.return_value = value
        if status is None:
            asyncio.run(quota.enforce(None, org, actor, "query"))
        else:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(quota.enforce(None, org, actor, "query"))
            assert exc.value.status_code == status
            if status == 429:
                assert exc.value.headers == {"Retry-After": "17"}
    connection.fetchval.side_effect = asyncpg.UndefinedFunctionError("private DSN marker")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(quota.enforce(None, org, actor, "query"))
    assert exc.value.status_code == 503 and "private" not in exc.value.detail
    assert connection.close.await_count == 6


def test_query_and_job_quota_precede_expensive_work(monkeypatch):
    org, actor, db = uuid4(), uuid4(), uuid4()
    reject = AsyncMock(side_effect=HTTPException(429, "quota"))
    monkeypatch.setattr(quota, "enforce", reject)
    csv = AsyncMock()
    monkeypatch.setattr(api, "run_in_threadpool", csv)
    with pytest.raises(HTTPException) as e:
        asyncio.run(api.execute_sql(db, actor, None, ("fixture", {}, org, "csv-v1"), "select 1"))
    assert e.value.status_code == 429
    reject.assert_awaited_with(None, org, actor, "query")
    csv.assert_not_awaited()

    monkeypatch.setattr(jobs_api.job_auth, "load_source", AsyncMock(return_value=object()))
    prepare = AsyncMock()
    monkeypatch.setattr(jobs_api.job_auth, "prepare", prepare)
    body = jobs_api.SubmitJob(org_id=org, database_id=db, sql="select 1")
    with pytest.raises(HTTPException) as e:
        asyncio.run(jobs_api.submit(body, "abcdefgh", True, actor, None))
    assert e.value.status_code == 429
    reject.assert_awaited_with(None, org, actor, "job_submit")
    prepare.assert_not_awaited()


def test_generation_and_export_quota_precede_model_or_storage(monkeypatch):
    org, actor, db = uuid4(), uuid4(), uuid4()
    reject = AsyncMock(side_effect=HTTPException(429, "quota"))
    monkeypatch.setattr(quota, "enforce", reject)
    monkeypatch.setattr(api, "authorized_target", AsyncMock(return_value=("fixture", {}, org, "csv-v1")))
    reflect = AsyncMock()
    monkeypatch.setattr(api, "run_in_threadpool", reflect)
    with pytest.raises(HTTPException) as e:
        asyncio.run(api.generate(db, api.QuestionInput(question="total amount"), actor, None))
    assert e.value.status_code == 429
    reject.assert_awaited_with(None, org, actor, "generate")
    reflect.assert_not_awaited()

    class Conn:
        def transaction(self):
            class Tx:
                async def __aenter__(self): return self
                async def __aexit__(self, *_): pass
            return Tx()
        async def close(self): pass
    monkeypatch.setattr(api, "control", AsyncMock(return_value=Conn()))
    monkeypatch.setattr(result_api, "manifest", AsyncMock(return_value={}))
    verify = AsyncMock()
    monkeypatch.setattr(result_api.job_auth, "verify_job", verify)
    with pytest.raises(HTTPException) as e:
        asyncio.run(result_api.initial_manifest(None, actor, org, db, export=True))
    assert e.value.status_code == 429
    reject.assert_awaited_with(None, org, actor, "export")
    verify.assert_not_awaited()


@pytest.mark.skipif(not os.getenv("MORPHY_INTEGRATION_DSN"), reason="Disposable PostgreSQL required")
def test_live_atomic_quotas_and_isolation():
    async def check():
        dsn = os.environ["MORPHY_INTEGRATION_DSN"]
        conn = await asyncpg.connect(dsn)
        actors = [uuid4() for _ in range(6)]
        orgs = []
        consume = "SELECT morphy_private.consume_api_quota($1,$2,$3)"
        try:
            async with conn.transaction():
                for actor in actors:
                    await conn.execute("INSERT INTO auth.users(id) VALUES($1)", actor)
                    await conn.execute("INSERT INTO public.profiles(id,username,display_name) VALUES($1,$2,'Quota fixture')",
                                       actor, "quota_" + actor.hex[:16])
                await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actors[0]))
                for _ in range(2):
                    orgs.append(await conn.fetchval("SELECT public.create_workspace('Quota fixture')"))
                role = await conn.fetchval("SELECT role_id FROM public.memberships WHERE org_id=$1 AND user_id=$2", orgs[0], actors[0])
                for actor in actors[1:5]:
                    await conn.execute("INSERT INTO public.memberships(org_id,user_id,role_id) VALUES($1,$2,$3)", orgs[0], actor, role)
            for role_name in ("anon", "authenticated", "service_role"):
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=$1)", role_name):
                    continue
                assert not await conn.fetchval("SELECT has_function_privilege($1::name,'morphy_private.consume_api_quota(uuid,uuid,text)','EXECUTE')", role_name)
                assert not await conn.fetchval("SELECT has_table_privilege($1::name,'morphy_private.api_quota_counters','SELECT')", role_name)
            assert await conn.fetchval(consume, orgs[0], actors[5], "generate") == -1

            # Avoid racing the real UTC minute boundary in the concurrency assertions.
            seconds = float(await conn.fetchval("SELECT extract(second from clock_timestamp())"))
            if seconds > 45:
                await asyncio.sleep(61 - seconds)
            pool = await asyncpg.create_pool(dsn, min_size=2, max_size=10)
            try:
                async def attempt(actor, op="generate", org=None):
                    async with pool.acquire() as c:
                        return await c.fetchval(consume, org or orgs[0], actor, op)

                first = await asyncio.gather(*(attempt(actors[0]) for _ in range(12)))
                assert first.count(0) == 6 and all(0 <= n <= 60 for n in first)
                # Six more per actor, but global ceiling permits only eighteen.
                rest = await asyncio.gather(*(attempt(actor) for actor in actors[1:5] for _ in range(6)))
                assert rest.count(0) == 18
                assert await conn.fetchval("SELECT minute_count FROM morphy_private.api_quota_counters WHERE org_id=$1 AND operation='generate' AND actor_id IS NULL", orgs[0]) == 24
                assert await attempt(actors[0], "query") == 0
                for op in ("schema", "connection", "import"):
                    assert await attempt(actors[0], op) == 0
                assert await attempt(actors[0], org=orgs[1]) == 0
            finally:
                await pool.close()

            # Rollover and day exhaustion: advance stored windows, not DB clocks.
            await conn.execute("""UPDATE morphy_private.api_quota_counters
                SET minute_start=minute_start-interval '2 minutes', day_count=400
                WHERE org_id=$1 AND operation='generate' AND actor_id IS NULL""", orgs[0])
            retry = await conn.fetchval(consume, orgs[0], actors[0], "generate")
            assert 0 < retry <= 86400
            await conn.execute("""UPDATE morphy_private.api_quota_counters SET
                minute_start=minute_start-interval '2 minutes', day_start=day_start-interval '24 hours'
                WHERE org_id=$1 AND operation='generate'""", orgs[0])
            assert await conn.fetchval(consume, orgs[0], actors[0], "generate") == 0
            assert await conn.fetchval("SELECT day_count FROM morphy_private.api_quota_counters WHERE org_id=$1 AND operation='generate' AND actor_id IS NULL", orgs[0]) == 1
        finally:
            for org in orgs:
                await conn.execute("DELETE FROM public.organizations WHERE id=$1", org)
            for actor in actors:
                await conn.execute("DELETE FROM auth.users WHERE id=$1", actor)
            await conn.close()
    asyncio.run(check())


def test_schema_quota_before_reflection(monkeypatch):
    org, actor, db = uuid4(), uuid4(), uuid4()
    monkeypatch.setattr(api, "authorized_target", AsyncMock(return_value=("fixture", {}, org, "csv-v1")))
    reject = AsyncMock(side_effect=HTTPException(429, "quota"))
    monkeypatch.setattr(quota, "enforce", reject)
    reflect = AsyncMock()
    monkeypatch.setattr(api, "run_in_threadpool", reflect)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.schema(db, actor, None))
    assert exc.value.status_code == 429
    reject.assert_awaited_once_with(None, org, actor, "schema")
    reflect.assert_not_awaited()


def test_import_admin_and_quota_before_body(monkeypatch):
    org, actor, db = uuid4(), uuid4(), uuid4()
    order = []
    class Conn:
        def transaction(self):
            class Tx:
                async def __aenter__(self): order.append("begin")
                async def __aexit__(self, *_): order.append("end")
            return Tx()
        async def close(self): order.append("close")
    control = AsyncMock(return_value=Conn())
    monkeypatch.setattr(api, "control", control)
    require = AsyncMock(side_effect=HTTPException(403, "admin"))
    monkeypatch.setattr(api, "require_admin", require)
    charge = AsyncMock()
    monkeypatch.setattr(quota, "enforce", charge)
    body = SimpleNamespace(stream=lambda: pytest.fail("body must not be consumed"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.import_csv(db, body, actor, None))
    assert exc.value.status_code == 403
    charge.assert_not_awaited()
    assert order == ["begin", "end", "close"]

    require.side_effect = None
    require.return_value = {"org_id": org}
    order.clear()
    async def rejected(*args):
        assert args == (None, org, actor, "import")
        assert order == ["begin", "end", "close"]
        raise HTTPException(429, "quota")
    monkeypatch.setattr(quota, "enforce", rejected)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.import_csv(db, body, actor, None))
    assert exc.value.status_code == 429


def test_connection_quota_before_remote_open(monkeypatch):
    db, actor = uuid4(), uuid4()
    monkeypatch.setenv("MORPHY_QUOTAS_ENABLED", "1")
    reject = AsyncMock(side_effect=HTTPException(429, "quota"))
    monkeypatch.setattr(api, "preauthorize_admin_request", reject)
    control = AsyncMock()
    monkeypatch.setattr(api, "control", control)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.connect(db, api.ConnectInput(uri="postgresql://fixture"), actor, None))
    assert exc.value.status_code == 429
    reject.assert_awaited_once_with(db, actor, None, api.REMOTE_DIALECTS, "connection")
    control.assert_not_awaited()


def test_generation_quota_and_model_scope_use_same_authorized_org(monkeypatch):
    """The integration must not drop tenant scope while adding quota charging."""
    actor, db, first_org, second_org = (uuid4() for _ in range(4))
    config = SimpleNamespace(ollama_model="fixture")
    schema = {"records": {"amount": "text"}}
    policy = {"mode": "QUERY_ONLY", "table_columns": {"records": ["amount"]}, "row_rules": []}
    monkeypatch.setattr(api, "authorized_target", AsyncMock(side_effect=[
        ("fixture", policy, first_org, "csv-v1"),
        ("fixture", policy, second_org, "csv-v1"),
    ]))
    events = []
    async def charge(_config, org, user, operation):
        events.append(("quota", org))
        assert _config is config and user == actor and operation == "generate"
    async def generate_draft(*args, **kwargs):
        events.append(("draft", kwargs["org_id"]))
        assert kwargs["database_id"] == db
        return {"sql": 'SELECT amount FROM records'}
    monkeypatch.setattr(quota, "enforce", charge)
    monkeypatch.setattr(api, "run_in_threadpool", AsyncMock(return_value=(schema, [])))
    monkeypatch.setattr(api, "analytics_sql", lambda *args, **kwargs: None)
    monkeypatch.setattr(api, "inference_enabled", lambda: True)
    monkeypatch.setattr(api, "model_revision", lambda: "fixture-revision")
    monkeypatch.setattr(api, "read_draft", AsyncMock(return_value=None))
    monkeypatch.setattr(api, "store_draft", AsyncMock())
    monkeypatch.setattr(api, "draft", generate_draft)
    for _ in range(2):
        result = asyncio.run(api.generate(db, api.QuestionInput(question="test query"), actor, config))
        assert result["cache"] == "miss"
    assert events == [("quota", first_org), ("draft", first_org),
                      ("quota", second_org), ("draft", second_org)]
    keys = [call.args[0] for call in api.store_draft.await_args_list]
    assert len(keys) == 2 and keys[0] != keys[1]
