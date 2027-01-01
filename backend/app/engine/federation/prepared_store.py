"""Durable approval snapshot storage. No public routes or typed dispatch."""
from __future__ import annotations

import hmac
from uuid import UUID

from .. import job_auth
from .envelope import EnvelopeBinding, JOB_KIND, KEY_VERSION, seal_snapshot, unseal_snapshot

APPROVAL_KEY_VERSION = "approval-aesgcm-v1"


def _binding(approval_id, org_id, actor_id, left_id, right_id):
    return EnvelopeBinding(str(approval_id), str(org_id), str(actor_id), JOB_KIND,
                           str(left_id), (str(left_id), str(right_id)))


def _master(master):
    # Separate approval capability from the job envelope key domain.
    return job_auth.key_for(master, b"federation-prepared-snapshot-v1")


async def store_prepared(conn, master, approval_id, snapshot):
    binding = _binding(approval_id, snapshot.org_id, snapshot.actor_id,
                       snapshot.sources[0].database_id, snapshot.sources[1].database_id)
    ciphertext = seal_snapshot(_master(master), binding, snapshot)
    await conn.execute(
        """INSERT INTO morphy_private.federation_prepared_snapshots
           (approval_id,ciphertext,key_version) VALUES($1,$2,$3)""",
        approval_id, ciphertext, APPROVAL_KEY_VERSION,
    )


async def read_prepared_locked(conn, master, org_id, actor_id, approval_id):
    """Caller must hold the organization lock and set verified actor context."""
    row = await conn.fetchrow(
        """SELECT a.*,s.ciphertext,s.key_version
           FROM morphy_private.federation_approvals a
           JOIN morphy_private.federation_prepared_snapshots s ON s.approval_id=a.id
           WHERE a.id=$1 AND a.org_id=$2 AND a.actor_id=$3 FOR UPDATE OF a,s""",
        approval_id, org_id, actor_id,
    )
    if row is None or row["key_version"] != APPROVAL_KEY_VERSION:
        raise ValueError("Federation approval unavailable.")
    binding = _binding(approval_id, org_id, actor_id, row["left_database_id"], row["right_database_id"])
    snapshot = unseal_snapshot(_master(master), binding, bytes(row["ciphertext"]), key_version=KEY_VERSION)
    plan = snapshot.plan
    if not hmac.compare_digest(snapshot.snapshot_digest(), row["snapshot_hash"]) or (
        plan.left.table, plan.join.left_column, plan.right.table, plan.join.right_column,
        snapshot.sources[0].grant_revision, snapshot.sources[1].grant_revision,
    ) != (row["left_table"], row["left_column"], row["right_table"], row["right_column"],
          row["left_revision"], row["right_revision"]):
        raise ValueError("Federation approval unavailable.")
    return row, snapshot
