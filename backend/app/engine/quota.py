"""Opt-in, durable authenticated API quota enforcement."""
import os

import asyncpg
from fastapi import HTTPException


def enabled():
    return os.getenv("MORPHY_QUOTAS_ENABLED", "0") == "1"


async def enforce(config, org_id, actor_id, operation):
    """Charge one authorized request; never fall back to a per-process limiter."""
    if not enabled():
        return
    await _enforce(config, org_id, actor_id, operation)


FEDERATION_OPERATIONS = frozenset({"federation_prepare", "federation_attempt", "federation_approval", "federation_submit"})


async def enforce_federation(config, org_id, actor_id, operation):
    """Mandatory durable quota for typed federation, even if legacy quotas are off."""
    if operation not in FEDERATION_OPERATIONS:
        raise ValueError("Invalid federation quota operation")
    await _enforce(config, org_id, actor_id, operation)


async def enforce_provider_probe(config,org_id,actor_id):
    # Probe calls cost provider quota even when optional legacy quotas are off.
    await _enforce(config,org_id,actor_id,"generate")


async def enforce_mcp_validation(config,org_id,actor_id):
    # Mandatory quota for potentially expensive target metadata reflection.
    await _enforce(config,org_id,actor_id,"job_submit")


async def _enforce(config, org_id, actor_id, operation):
    # Import here to avoid the api -> quota -> api dependency cycle.
    from .api import control
    try:
        conn = await control(config)
        try:
            retry = await conn.fetchval(
                "SELECT morphy_private.consume_api_quota($1,$2,$3)",
                org_id, actor_id, operation,
            )
        finally:
            await conn.close()
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        raise HTTPException(503, "Request quota service unavailable.") from None
    if retry == -1:
        raise HTTPException(403, "Your workspace access changed.")
    if type(retry) is not int or retry < 0 or retry > 86400:
        raise HTTPException(503, "Request quota service unavailable.")
    if retry > 0:
        raise HTTPException(429, "Request quota exceeded. Retry later.",
                            headers={"Retry-After": str(retry)})
