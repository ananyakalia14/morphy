"""Internal, staging-only federation preparation and attempt reauthorization.

No HTTP route or queue dispatch is registered. The caller receives a server-only
snapshot; an external preview must never expose its digests or credential metadata.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hmac
import os
from uuid import UUID

import asyncpg
from fastapi import HTTPException
from sqlglot.errors import SqlglotError

from .. import api, job_auth, quota
from ..adapters.base import CredentialLease, create_compiled_plan
from ..security import compile_query
from .bridge import (
    AuthorizedSourceBinding, _default_adapter_factory, _quote_ident,
    _validate_pre_connection,
)
from .codec import FederationError, verify_declared_key_type
from .envelope import FederationSnapshot, SourceSnapshot, parse_snapshot
from .plan import FederationPlan
from .prepared_store import store_prepared, read_prepared_locked


class FederationAuthorizationDenied(ValueError):
    """Opaque denial: do not disclose which source, credential or field failed."""


def _deny():
    raise FederationAuthorizationDenied("Federation request unavailable.") from None


def _staging_guard():
    if os.getenv("MORPHY_FEDERATION_STAGING") != "1" or os.getenv("VERCEL"):
        _deny()


@dataclass(frozen=True, slots=True)
class _Access:
    binding: AuthorizedSourceBinding = field(repr=False)
    policy_digest: str = field(repr=False)
    credential_fingerprint: str = field(repr=False)
    grant_revision: int

    def fingerprint(self):
        lease = self.binding.lease
        return (str(lease.database_id), lease.dialect, lease.source_schema,
                self.policy_digest, self.credential_fingerprint, self.grant_revision)


@dataclass(frozen=True, slots=True)
class PreparedApproval:
    approval_id: UUID
    snapshot: FederationSnapshot = field(repr=False)


@dataclass(frozen=True, slots=True)
class AuthorizedFederationAttempt:
    """Trusted bindings only; do not serialize or expose to callers."""
    snapshot: FederationSnapshot = field(repr=False)
    left: AuthorizedSourceBinding = field(repr=False)
    right: AuthorizedSourceBinding = field(repr=False)


def _projections(plan, side):
    return tuple(dict.fromkeys(o.column for o in plan.output if o.side == side))


def _plan_binding(plan, side):
    if side == "left":
        return plan.left, plan.join.left_column, _projections(plan, side)
    return plan.right, plan.join.right_column, _projections(plan, side)


def _validate_identity(org_id, actor_id, plan):
    if not isinstance(org_id, UUID) or not isinstance(actor_id, UUID) or not org_id.int or not actor_id.int:
        _deny()
    if type(plan) is not FederationPlan:
        _deny()
    plan.structural_digest()


async def _load_locked(conn, config, org_id, actor_id, plan):
    """Caller holds a transaction; lock org before reading either source."""
    if not await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",org_id):
        _deny()
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor_id))
    accesses = []
    for side in ("left", "right"):
        ref, column, projection = _plan_binding(plan, side)
        source_id = UUID(ref.database_id)
        source = await job_auth.source_in_transaction(conn,config,actor_id,source_id,org_id)
        if source.dialect not in {"postgres","sqlite"}:
            _deny()
        revision = await conn.fetchval(
            "SELECT revision FROM morphy_private.federation_source_grants WHERE org_id=$1 AND database_id=$2 AND enabled",
            org_id,source_id,
        )
        if type(revision) is not int:
            _deny()
        await conn.execute("SELECT morphy_private.check_federation_source($1,$2,$3,$4,$5)",
                           org_id,source_id,ref.table,column,revision)
        lease = CredentialLease(source_id,source.dialect,source.uri,
                                source_schema="public" if source.dialect=="postgres" else None,
                                key_version="csv-v1" if source.dialect=="sqlite" else "aesgcm-v1")
        binding = AuthorizedSourceBinding(lease,source.policy,True,
                                          frozenset({ref.table}),frozenset({column}))
        # Also checks all output fields and numeric-loopback PostgreSQL before
        # either adapter is constructed or opened.
        _validate_pre_connection(binding, expected_db_id=ref.database_id,
                                 expected_table=ref.table, join_column=column,
                                 projected_columns=projection)
        accesses.append(_Access(binding,job_auth.policy_digest(source.policy),
                                source.credential_hash,revision))
    return tuple(accesses)


async def _read_access(config, org_id, actor_id, plan):
    conn = await api.control(config)
    try:
        async with conn.transaction():
            return await _load_locked(conn,config,org_id,actor_id,plan)
    finally:
        await conn.close()


async def _reflect_side(access, plan, side, adapter_factory):
    ref, column, projection = _plan_binding(plan,side)
    adapter = adapter_factory(access.binding)
    lease = access.binding.lease
    try:
        await adapter.connect(lease)
        reflected = await adapter.reflect_schema()
        columns = tuple(dict.fromkeys([column,*projection]))
        table = reflected.get(ref.table)
        if not table or not set(columns).issubset(table):
            _deny()
        verify_declared_key_type(table[column],plan.join.key_type)
        sql = f"SELECT {', '.join(_quote_ident(c) for c in columns)} FROM {_quote_ident(ref.table)}"
        compiled = compile_query(sql,reflected,dict(access.binding.policy),
                                 dialect=lease.dialect,source_schema=lease.source_schema)
        scheme = job_auth.digest(reflected)
        compiled_plan = create_compiled_plan(lease,compiled,sql_dialect=lease.dialect,
                                             policy_version=access.policy_digest,schema_version=scheme)
        await adapter.validate_plan(compiled_plan)
        return SourceSnapshot(side,str(lease.database_id),lease.dialect,lease.source_schema,
                              access.policy_digest,scheme,access.credential_fingerprint,
                              "plan-v2",compiled_plan.plan_hash,access.grant_revision)
    finally:
        await adapter.close()


async def _snapshot(org_id,actor_id,plan,accesses,adapter_factory):
    # Both source permissions/grants were loaded before opening either adapter.
    left = await _reflect_side(accesses[0],plan,"left",adapter_factory)
    right = await _reflect_side(accesses[1],plan,"right",adapter_factory)
    return parse_snapshot(FederationSnapshot(str(org_id),str(actor_id),plan,(left,right)).to_wire())


def _assert_same_access(before,after):
    if len(before)!=2 or len(after)!=2 or any(a.fingerprint()!=b.fingerprint() for a,b in zip(before,after)):
        _deny()


async def prepare_for_approval(config,org_id:UUID,actor_id:UUID,plan:FederationPlan,*,adapter_factory=_default_adapter_factory):
    """Reflect and atomically seal an unapproved snapshot; no source rows."""
    _staging_guard()
    try:
        _validate_identity(org_id,actor_id,plan)
        async with asyncio.timeout(plan.limits.timeout_seconds):
            before = await _read_access(config,org_id,actor_id,plan)
            await quota.enforce_federation(config,org_id,actor_id,"federation_prepare")
            snapshot = await _snapshot(org_id,actor_id,plan,before,adapter_factory)
            conn = await api.control(config)
            try:
                async with conn.transaction():
                    after = await _load_locked(conn,config,org_id,actor_id,plan)
                    _assert_same_access(before,after)
                    approval_id = await conn.fetchval(
                        """SELECT morphy_private.prepare_federation_approval(
                            $1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
                        org_id,snapshot.snapshot_digest(),UUID(plan.left.database_id),UUID(plan.right.database_id),
                        plan.left.table,plan.join.left_column,plan.right.table,plan.join.right_column,
                        snapshot.sources[0].grant_revision,snapshot.sources[1].grant_revision,
                    )
                    await store_prepared(conn,config.encryption_key,approval_id,snapshot)
                    return PreparedApproval(approval_id,snapshot)
            finally:
                await conn.close()
    except HTTPException as exc:
        # Keep rate-limit/unavailability status from the mandatory quota gate.
        if exc.status_code in (429,503):
            raise
        _deny()
    except (asyncpg.PostgresError, asyncpg.InterfaceError, ValueError, TypeError, KeyError, PermissionError, OSError,
            TimeoutError, FederationError, SqlglotError):
        _deny()


async def authorize_attempt(config,org_id:UUID,actor_id:UUID,snapshot:FederationSnapshot,*,adapter_factory=_default_adapter_factory):
    """Initial reauthorization for a future worker; charge each attempt once.

    The future worker must additionally validate sealed job/source row bindings,
    approval consumption and lease fencing before calling this. This does not
    execute the join or grant permission merely because a snapshot parses.
    """
    _staging_guard()
    try:
        if type(snapshot) is not FederationSnapshot:
            _deny()
        original = parse_snapshot(snapshot.to_wire())
        plan = original.plan
        _validate_identity(org_id,actor_id,plan)
        if (str(org_id),str(actor_id))!=(original.org_id,original.actor_id):
            _deny()
        async with asyncio.timeout(plan.limits.timeout_seconds):
            before = await _read_access(config,org_id,actor_id,plan)
            for access, saved in zip(before,original.sources):
                if access.fingerprint() != (saved.database_id,saved.dialect,saved.schema,
                        saved.policy_digest,saved.credential_fingerprint,saved.grant_revision):
                    _deny()
            await quota.enforce_federation(config,org_id,actor_id,"federation_attempt")
            fresh = await _snapshot(org_id,actor_id,plan,before,adapter_factory)
            if not hmac.compare_digest(original.snapshot_digest(),fresh.snapshot_digest()):
                _deny()
            after = await _read_access(config,org_id,actor_id,plan)
            _assert_same_access(before,after)
            return AuthorizedFederationAttempt(fresh,after[0].binding,after[1].binding)
    except HTTPException as exc:
        if exc.status_code in (429,503):
            raise
        _deny()
    except (asyncpg.PostgresError, asyncpg.InterfaceError, ValueError, TypeError, KeyError, PermissionError, OSError,
            TimeoutError, FederationError, SqlglotError):
        _deny()


def _check_saved_access(accesses, snapshot):
    for access, saved in zip(accesses, snapshot.sources):
        if access.fingerprint() != (saved.database_id,saved.dialect,saved.schema,
                saved.policy_digest,saved.credential_fingerprint,saved.grant_revision):
            _deny()


async def _load_prepared_locked(conn,config,org_id,actor_id,approval_id):
    if not await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE",org_id):
        _deny()
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)",str(actor_id))
    row,snapshot = await read_prepared_locked(conn,config.encryption_key,org_id,actor_id,approval_id)
    _validate_identity(org_id,actor_id,snapshot.plan)
    accesses = await _load_locked(conn,config,org_id,actor_id,snapshot.plan)
    _check_saved_access(accesses,snapshot)
    return row,snapshot


def _preview(row,snapshot):
    # Explicit allowlist (no hashes, credentials, ciphertext or grant revisions).
    return {"approval_id":str(row["id"]), "expires_at":row["expires_at"],
            "approved":row["approved_at"] is not None, "plan":snapshot.plan.to_wire()}


async def prepared_preview(config,org_id:UUID,actor_id:UUID,approval_id:UUID):
    """Return only a sanitized preview of a live preparation to its actor."""
    _staging_guard()
    try:
        conn = await api.control(config)
        try:
            async with conn.transaction():
                row,snapshot = await _load_prepared_locked(conn,config,org_id,actor_id,approval_id)
                await conn.execute("SELECT morphy_private.lock_federation_approval($1,$2,$3,false)",
                                   org_id,approval_id,snapshot.snapshot_digest())
                return _preview(row,snapshot)
        finally:
            await conn.close()
    except HTTPException as exc:
        if exc.status_code == 503:
            raise
        _deny()
    except (asyncpg.PostgresError,asyncpg.InterfaceError,ValueError,TypeError,KeyError,OSError,TimeoutError):
        _deny()


async def approve_prepared(config,org_id:UUID,actor_id:UUID,approval_id:UUID):
    """Explicit actor action, never a model decision; use only after human preview.

    Recheck stored snapshot and both source bindings under the org lock. No
    user-provided snapshot/digest is trusted. This does not enqueue a job.
    """
    _staging_guard()
    try:
        # Check ownership/access before charging; then recheck following quota.
        await prepared_preview(config,org_id,actor_id,approval_id)
        await quota.enforce_federation(config,org_id,actor_id,"federation_approval")
        conn = await api.control(config)
        try:
            async with conn.transaction():
                row,snapshot = await _load_prepared_locked(conn,config,org_id,actor_id,approval_id)
                result = await conn.fetchval("SELECT morphy_private.approve_federation_snapshot($1,$2,$3)",
                                             org_id,approval_id,snapshot.snapshot_digest())
                return {"approval_id":str(result),"approved":True}
        finally:
            await conn.close()
    except HTTPException as exc:
        if exc.status_code in (429,503):
            raise
        _deny()
    except (asyncpg.PostgresError,asyncpg.InterfaceError,ValueError,TypeError,KeyError,OSError,TimeoutError):
        _deny()
