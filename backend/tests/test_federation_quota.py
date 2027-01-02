"""Mandatory federation quota interface, independent of legacy opt-in flags."""
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.engine import quota


def test_federation_quota_has_no_disabled_mode(monkeypatch):
    monkeypatch.setenv("MORPHY_QUOTAS_ENABLED", "0")
    charge = AsyncMock()
    monkeypatch.setattr(quota, "_enforce", charge)
    cfg, org, actor = object(), uuid4(), uuid4()
    asyncio.run(quota.enforce(cfg, org, actor, "query"))
    charge.assert_not_awaited()
    for op in sorted(quota.FEDERATION_OPERATIONS):
        asyncio.run(quota.enforce_federation(cfg, org, actor, op))
        charge.assert_awaited_with(cfg, org, actor, op)
    with pytest.raises(ValueError):
        asyncio.run(quota.enforce_federation(cfg, org, actor, "query"))
    assert charge.await_count == 4
