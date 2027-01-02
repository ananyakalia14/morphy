"""Typed mongo_read_v1 job authorization and worker handler (staging-only).

Strictly isolated from the legacy sql_v1 job path:
- Distinct job_kind='mongo_read_v1', key_version='mongo-job-aesgcm-v1',
  HKDF domain 'morphy/mongo-jobs/v1/', and AAD 'morphy-mongo-job-v1'.
- Never calls security.compile_query, job_auth.prepare, job_auth.verify_job,
  or SQL registry adapters.
- Compiles and re-verifies MongoReadPlan via mongo_policy and executes exclusively
  through MongoDbAdapter under MongoIntegrationContract invariants.
- Feature-gated behind MORPHY_MONGODB_STAGING=1 and disabled on Vercel.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
import time
from typing import Any, Awaitable, Callable, Mapping
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import HTTPException

from ..jobs.worker import JobRecord, JobWorker, ReauthorizationError
from ..mongo_policy import (
    MongoEffectivePolicy,
    MongoPolicyError,
    MongoReadPlan,
    MongoSchemaSnapshot,
    compile_mongo_read,
    verify_mongo_plan_binding,
)
from ..security import decrypt_uri
from .base import (
    AdapterError,
    CredentialLease,
    ExecutionLimits,
    QueryResult,
)
from .contracts import MongoIntegrationContract, MongoTypedJobPayload
from .mongodb import MongoDbAdapter, _parse_local_mongo_uri

MONGO_JOB_KIND = "mongo_read_v1"
MONGO_KEY_VERSION = "mongo-job-aesgcm-v1"
MONGO_STAGING_ENV = "MORPHY_MONGODB_STAGING"


def mongo_staging_enabled() -> bool:
    return os.getenv(MONGO_STAGING_ENV) == "1" and not os.getenv("VERCEL")


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _key_for(master: bytes, purpose: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"morphy/mongo-jobs/v1/" + purpose,
    ).derive(master)


def mongo_keyed(master: bytes, purpose: bytes, value: Any) -> str:
    return hmac.new(_key_for(master, purpose), _canonical_bytes(value), hashlib.sha256).hexdigest()


def _mongo_job_aad(org_id: UUID, database_id: UUID, actor_id: UUID) -> bytes:
    return _canonical_bytes(["morphy-mongo-job-v1", str(org_id), str(database_id), str(actor_id)])


def seal_mongo_envelope(
    master: bytes, org_id: UUID, database_id: UUID, actor_id: UUID, payload: Mapping[str, Any]
) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(_key_for(master, b"payload")).encrypt(
        nonce, _canonical_bytes(dict(payload)), _mongo_job_aad(org_id, database_id, actor_id)
    )


def unseal_mongo_envelope(
    master: bytes, org_id: UUID, database_id: UUID, actor_id: UUID, ciphertext: bytes
) -> dict[str, Any]:
    if not (29 <= len(ciphertext) <= 65536):
        raise ValueError("Invalid MongoDB job envelope size.")
    plaintext = AESGCM(_key_for(master, b"payload")).decrypt(
        ciphertext[:12], ciphertext[12:], _mongo_job_aad(org_id, database_id, actor_id)
    )
    decoded = json.loads(plaintext)
    if not isinstance(decoded, dict):
        raise ValueError("Invalid MongoDB job envelope structure.")
    return decoded


@dataclass(frozen=True)
class MongoJobSource:
    org_id: UUID
    database_id: UUID
    database_name: str
    uri: str = field(repr=False)
    policy: dict[str, Any] = field(repr=False)
    credential_hash: str = field(repr=False)


@dataclass(frozen=True)
class PreparedMongoJob:
    source: MongoJobSource
    payload: MongoTypedJobPayload
    contract: MongoIntegrationContract
    plan: MongoReadPlan
    lease: CredentialLease
    effective_policy: MongoEffectivePolicy
    snapshot: MongoSchemaSnapshot
    policy_version: str
    schema_version: str
    plan_hash: str
    request_ast: dict[str, Any] = field(repr=False)


def to_effective_policy(policy: Mapping[str, Any]) -> MongoEffectivePolicy:
    """Convert control-plane effective_permission JSON into MongoEffectivePolicy."""
    raw_cols = policy.get("table_columns") or {}
    if not isinstance(raw_cols, Mapping):
        raise MongoPolicyError("Invalid policy table_columns.")
    table_columns = {
        str(table): tuple(str(c) for c in cols)
        for table, cols in raw_cols.items()
        if isinstance(cols, (list, tuple)) and cols
    }
    raw_rules = policy.get("row_rules") or ()
    return MongoEffectivePolicy(
        mode=str(policy.get("mode", "")),
        table_columns=table_columns,
        row_rules=tuple(raw_rules),
        allow_unrestricted_rows=bool(policy.get("allow_unrestricted_rows", False)),
    )


def payload_to_mongo_ast(payload: MongoTypedJobPayload) -> dict[str, Any]:
    """Translate a validated MongoTypedJobPayload into mongo_policy's strict AST."""
    filters = [
        {"field": field_name, "op": "eq", "value": value}
        for field_name, value in sorted(payload.filters.items())
    ]
    ast: dict[str, Any] = {
        "collection": payload.collection,
        "operation": payload.operation,
        "filters": filters,
    }
    if payload.operation == "list":
        ast["fields"] = list(payload.projection_fields)
        ast["limit"] = int(payload.max_rows)
    elif payload.operation == "group_count":
        if payload.group_by_field is None:
            raise MongoPolicyError("group_by_field is required for group_count.")
        ast["group_by"] = payload.group_by_field
        ast["limit"] = int(payload.max_rows)
    return ast


def prepare_mongo_job(
    source: MongoJobSource,
    payload: MongoTypedJobPayload,
    *,
    snapshot: MongoSchemaSnapshot,
) -> PreparedMongoJob:
    """Compile and bind a typed MongoDB job request against server policy and snapshot."""
    if payload.job_kind != MONGO_JOB_KIND:
        raise MongoPolicyError("Unsupported MongoDB job kind.")
    if payload.org_id != source.org_id or payload.database_id != source.database_id:
        raise MongoPolicyError("MongoDB job payload does not match authorized source.")
    if payload.database_name != source.database_name:
        raise MongoPolicyError("MongoDB job payload database_name does not match source.")

    effective_policy = to_effective_policy(source.policy)
    lease = CredentialLease(
        database_id=source.database_id,
        dialect="mongodb",
        secret_uri_or_payload=source.uri,
        source_schema=source.database_name,
    )
    request_ast = payload_to_mongo_ast(payload)
    plan = compile_mongo_read(
        request_ast,
        lease=lease,
        snapshot=snapshot,
        policy=effective_policy,
    )
    policy_ver = effective_policy.digest()
    schema_ver = snapshot.digest()
    contract = MongoIntegrationContract(
        payload=payload,
        plan_hash=plan.plan_hash,
        policy_version=policy_ver,
        schema_snapshot_hash=schema_ver,
    )
    return PreparedMongoJob(
        source=source,
        payload=payload,
        contract=contract,
        plan=plan,
        lease=lease,
        effective_policy=effective_policy,
        snapshot=snapshot,
        policy_version=policy_ver,
        schema_version=schema_ver,
        plan_hash=plan.plan_hash,
        request_ast=request_ast,
    )


async def load_mongo_source_in_transaction(
    conn: Any,
    config: Any,
    actor: UUID,
    database_id: UUID,
    org_id: UUID,
    *,
    lock: bool = False,
) -> MongoJobSource:
    if lock:
        await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE", org_id)
    row = await conn.fetchrow(
        """
        SELECT t.org_id, t.dialect, s.encrypted_credential, s.key_version
        FROM public.target_databases t
        JOIN public.organizations o ON o.id = t.org_id
        JOIN public.memberships m ON m.org_id = o.id AND m.user_id = $3
        LEFT JOIN morphy_private.connection_secrets s ON s.database_id = t.id
        WHERE t.id = $1 AND t.org_id = $2
        """,
        database_id,
        org_id,
        actor,
    )
    if not row:
        raise HTTPException(404, "MongoDB source unavailable.")
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
    raw = await conn.fetchval("SELECT public.effective_permission($1)", database_id)
    policy = json.loads(raw) if isinstance(raw, str) else raw
    if not policy or policy.get("mode") not in {"QUERY_ONLY", "SCHEMA_EDIT"}:
        raise HTTPException(403, "Your current database policy does not allow queries.")
    if row["dialect"] != "mongodb":
        raise HTTPException(409, "Target source is not a MongoDB connector.")
    if row["key_version"] != "aesgcm-v1" or not row["encrypted_credential"]:
        raise HTTPException(409, "An administrator must configure this MongoDB source first.")
    try:
        uri = decrypt_uri(row["encrypted_credential"], config.encryption_key, database_id)
        target = _parse_local_mongo_uri(uri, config.target_hosts)
    except InvalidTag:
        raise HTTPException(503, "Connection key mismatch.") from None
    except AdapterError as error:
        raise HTTPException(error.http_status, str(error)) from None
    cred_hash = mongo_keyed(config.encryption_key, b"credential", ["aesgcm-v1", uri])
    return MongoJobSource(
        org_id=org_id,
        database_id=database_id,
        database_name=target.database,
        uri=uri,
        policy=policy,
        credential_hash=cred_hash,
    )


async def load_mongo_source(
    config: Any, actor: UUID, database_id: UUID, org_id: UUID
) -> MongoJobSource:
    from .. import api

    conn = await api.control(config)
    try:
        async with conn.transaction():
            return await load_mongo_source_in_transaction(
                conn, config, actor, database_id, org_id
            )
    finally:
        await conn.close()


SnapshotLoader = Callable[[MongoJobSource], Awaitable[MongoSchemaSnapshot]]


class MongoJobReauthorizer:
    """Reauthorizes and executes typed mongo_read_v1 jobs without touching SQL paths."""

    def __init__(
        self,
        config: Any,
        *,
        snapshot_loader: SnapshotLoader,
        client_factory: Any = None,
        source_loader: Callable[..., Awaitable[MongoJobSource]] = load_mongo_source,
        source_in_tx: Callable[..., Awaitable[MongoJobSource]] = load_mongo_source_in_transaction,
    ) -> None:
        self.config = config
        self._snapshot_loader = snapshot_loader
        self._client_factory = client_factory
        self._source_loader = source_loader
        self._source_in_tx = source_in_tx

    def _require_enabled_and_kind(self, job: JobRecord) -> None:
        if not mongo_staging_enabled():
            raise ReauthorizationError("POLICY_DENIED", "MongoDB staging connector is disabled.")
        if job.job_kind != MONGO_JOB_KIND or job.key_version != MONGO_KEY_VERSION:
            raise ReauthorizationError("POLICY_DENIED", "Unsupported MongoDB job kind or key version.")

    async def authorize_and_execute(
        self, job: JobRecord, cancel_token: Any = None
    ) -> tuple[QueryResult, float]:
        self._require_enabled_and_kind(job)
        if cancel_token is not None and cancel_token.is_cancelled():
            from .base import AdapterCancelled

            raise AdapterCancelled("MongoDB job cancelled before execution.")

        try:
            envelope = unseal_mongo_envelope(
                self.config.encryption_key,
                job.org_id,
                job.database_id,
                job.actor_id,
                job.request_ciphertext,
            )
            payload = MongoTypedJobPayload.model_validate(envelope["payload"])
            env_cred_hash = str(envelope["credential_hash"])
            source = await self._source_loader(
                self.config, job.actor_id, job.database_id, job.org_id
            )
            if not hmac.compare_digest(env_cred_hash, source.credential_hash):
                raise ReauthorizationError("PLAN_STALE", "MongoDB credential changed.")
            snapshot = await self._snapshot_loader(source)
            prepared = prepare_mongo_job(source, payload, snapshot=snapshot)
            if (
                prepared.plan_hash != job.plan_hash
                or prepared.policy_version != job.policy_version
                or prepared.schema_version != job.schema_version
            ):
                raise ReauthorizationError("PLAN_STALE", "MongoDB job binding is stale.")
            verify_mongo_plan_binding(
                prepared.plan,
                lease=prepared.lease,
                snapshot=prepared.snapshot,
                policy=prepared.effective_policy,
            )
        except ReauthorizationError:
            raise
        except HTTPException as error:
            raise ReauthorizationError(
                "POLICY_DENIED" if error.status_code in {403, 404} else "PLAN_STALE"
            ) from None
        except (ValueError, TypeError, KeyError, InvalidTag, MongoPolicyError):
            raise ReauthorizationError("PLAN_STALE") from None
        except (OSError, TimeoutError):
            raise ReauthorizationError("ADAPTER_UNAVAILABLE") from None

        deadline = time.monotonic() + float(payload.statement_timeout_s)
        adapter = MongoDbAdapter(
            allowed_hosts=self.config.target_hosts,
            client_factory=self._client_factory,
        )
        limits = ExecutionLimits(
            max_rows=payload.max_rows,
            max_bytes=min(payload.max_bytes, job.max_result_bytes),
            statement_timeout_s=payload.statement_timeout_s,
        )
        try:
            await adapter.connect(prepared.lease)
            if cancel_token is not None and cancel_token.is_cancelled():
                from .base import AdapterCancelled

                raise AdapterCancelled("MongoDB job cancelled before aggregation.")
            result = await adapter.execute_readonly(
                prepared.plan,
                limits,
                snapshot=prepared.snapshot,
                policy=prepared.effective_policy,
            )
        finally:
            await adapter.close()

        # Post-execution reauthorization check before returning bytes for upload.
        current = await self._source_loader(
            self.config, job.actor_id, job.database_id, job.org_id
        )
        if (
            current.database_name != source.database_name
            or not hmac.compare_digest(current.credential_hash, source.credential_hash)
            or to_effective_policy(current.policy).digest() != prepared.policy_version
        ):
            raise ReauthorizationError("PLAN_STALE", "MongoDB policy or credential changed.")
        return result, deadline

    async def verify_in_transaction(self, conn: Any, job: JobRecord) -> None:
        """Hold org lock during publication to prevent revocation/rotation races."""
        self._require_enabled_and_kind(job)
        try:
            envelope = unseal_mongo_envelope(
                self.config.encryption_key,
                job.org_id,
                job.database_id,
                job.actor_id,
                job.request_ciphertext,
            )
            env_cred_hash = str(envelope["credential_hash"])
            current = await self._source_in_tx(
                conn, self.config, job.actor_id, job.database_id, job.org_id, lock=True
            )
            if not hmac.compare_digest(env_cred_hash, current.credential_hash):
                raise ReauthorizationError("PLAN_STALE", "MongoDB credential changed.")
            if to_effective_policy(current.policy).digest() != job.policy_version:
                raise ReauthorizationError("PLAN_STALE", "MongoDB policy changed.")
        except ReauthorizationError:
            raise
        except HTTPException as error:
            raise ReauthorizationError(
                "POLICY_DENIED" if error.status_code in {403, 404} else "PLAN_STALE"
            ) from None
        except (ValueError, TypeError, KeyError, InvalidTag, MongoPolicyError):
            raise ReauthorizationError("PLAN_STALE") from None


class MongoJobWorker(JobWorker):
    """Dedicated mongo_read_v1 worker — refuses legacy sql_v1 jobs (reauthorizer=None)."""

    def __init__(
        self,
        control_dsn: str,
        storage: Any,
        *,
        mongo_reauthorizer: MongoJobReauthorizer,
        **kwargs: Any,
    ) -> None:
        kwargs.pop("reauthorizer", None)
        super().__init__(control_dsn, storage, reauthorizer=None, **kwargs)
        self._mongo_reauthorizer = mongo_reauthorizer

    def _supports_typed_job(self, job: JobRecord) -> bool:
        return (
            mongo_staging_enabled()
            and job.job_kind == MONGO_JOB_KIND
            and job.key_version == MONGO_KEY_VERSION
        )

    async def _execute_typed_job(
        self, job: JobRecord, cancel_token: Any
    ) -> tuple[QueryResult, float]:
        return await self._mongo_reauthorizer.authorize_and_execute(
            job, cancel_token=cancel_token
        )

    async def _verify_typed_publication(self, conn: Any, job: JobRecord) -> None:
        await self._mongo_reauthorizer.verify_in_transaction(conn, job)
