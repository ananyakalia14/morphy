import asyncio
from uuid import uuid4

import pytest

from app.engine.privacy_exposure_latch import consume_evaluation


class AtomicFixture:
    def __init__(self):
        self.seen=set()
        self.lock=asyncio.Lock()

    async def fetchval(self,sql,org):
        assert "ON CONFLICT(org_id) DO NOTHING RETURNING org_id" in sql
        async with self.lock:
            if org in self.seen:
                return None
            self.seen.add(org)
            return org


def test_workspace_latch_consumes_denials_and_never_auto_resets():
    async def scenario():
        conn=AtomicFixture()
        org,other=uuid4(),uuid4()
        assert await consume_evaluation(conn,org,"withheld")=="withheld"
        assert await consume_evaluation(conn,org,"dry_run_passed")=="withheld"
        assert await consume_evaluation(conn,other,"dry_run_passed")=="dry_run_passed"
        assert await consume_evaluation(conn,other,"dry_run_passed")=="withheld"
        with pytest.raises(ValueError):
            await consume_evaluation(conn,uuid4(),"released")
    asyncio.run(scenario())


def test_concurrent_evaluations_can_only_obtain_one_candidate():
    async def scenario():
        conn=AtomicFixture()
        org=uuid4()
        decisions=await asyncio.gather(*(consume_evaluation(conn,org,"dry_run_passed") for _ in range(20)))
        assert decisions.count("dry_run_passed")==1
        assert decisions.count("withheld")==19
    asyncio.run(scenario())
