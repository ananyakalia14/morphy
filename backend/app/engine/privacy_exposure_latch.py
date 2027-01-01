"""Conservative workspace-wide staging evaluation latch, not a privacy guarantee."""

async def consume_evaluation(conn,org_id,decision):
    """Called in the final authorization transaction under the workspace lock.

    The first evaluated outcome consumes the slot even when withheld. Future
    outcomes always collapse to withheld. There is no reset API/expiry or
    source/job/actor scope, so policy revision or alias changes cannot reset it.
    No source data, query fingerprint, digest, or actual release is stored.
    """
    if decision not in {"dry_run_passed","withheld"}:
        raise ValueError("Invalid dry-run disposition.")
    reserved=await conn.fetchval(
        """INSERT INTO morphy_private.privacy_dry_run_exposure_latch(org_id)
           VALUES($1) ON CONFLICT(org_id) DO NOTHING RETURNING org_id""",org_id)
    return decision if reserved==org_id else "withheld"
