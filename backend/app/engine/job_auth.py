"""Server-owned job authorization, encryption and reproducible plan fingerprints."""
import hashlib
import hmac
import json
import os
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from sqlglot.errors import SqlglotError

from . import api
from .security import compile_query, decrypt_uri

KEY_VERSION = "job-aesgcm-v1"
MODES = {"QUERY_ONLY", "SCHEMA_EDIT"}
MAX_BYTES = 10 * 1024 * 1024


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def key_for(master, purpose):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"morphy/jobs/v1/" + purpose).derive(master)


def keyed(master, purpose, value):
    return hmac.new(key_for(master, purpose), canonical(value), hashlib.sha256).hexdigest()


def policy_digest(policy):
    # JSONB array ordering is not a permission version. Row predicates are ANDed.
    normalized = {"mode": policy["mode"],
                  "table_columns": {t: sorted(set(cols)) for t, cols in policy["table_columns"].items()},
                  "row_rules": sorted(policy["row_rules"], key=canonical)}
    return digest(normalized)


def job_aad(org, source, actor):
    return canonical(["morphy-job-v1", str(org), str(source), str(actor)])


def seal(master, org, source, actor, payload):
    nonce = os.urandom(12)
    return nonce + AESGCM(key_for(master, b"payload")).encrypt(
        nonce, canonical(payload), job_aad(org, source, actor))


def unseal(master, org, source, actor, ciphertext):
    if not 29 <= len(ciphertext) <= 131072:
        raise ValueError("Invalid job envelope")
    return json.loads(AESGCM(key_for(master, b"payload")).decrypt(
        ciphertext[:12], ciphertext[12:], job_aad(org, source, actor)))


@dataclass(frozen=True)
class Source:
    org_id: object
    database_id: object
    dialect: str
    uri: str = field(repr=False)
    policy: dict = field(repr=False)
    credential_hash: str = field(repr=False)


async def source_in_transaction(conn, config, actor, source_id, org_id, *, lock=False):
    # Lock before reading joined credential rows, not in the same snapshot.
    # A writer may have changed credentials while this transaction waited.
    if lock:
        await conn.fetchval("SELECT id FROM public.organizations WHERE id=$1 FOR UPDATE", org_id)
    row = await conn.fetchrow(
        """SELECT t.org_id,t.dialect,s.encrypted_credential,s.key_version
           FROM public.target_databases t JOIN public.organizations o ON o.id=t.org_id
           JOIN public.memberships m ON m.org_id=o.id AND m.user_id=$3
           LEFT JOIN morphy_private.connection_secrets s ON s.database_id=t.id
           WHERE t.id=$1 AND t.org_id=$2""",
        source_id, org_id, actor)
    if not row:
        raise HTTPException(404, "Source unavailable.")
    await conn.execute("SELECT set_config('request.jwt.claim.sub',$1,true)", str(actor))
    raw = await conn.fetchval("SELECT public.effective_permission($1)", source_id)
    policy = json.loads(raw) if isinstance(raw, str) else raw
    if not policy or policy.get("mode") not in MODES:
        raise HTTPException(404, "Source unavailable.")
    dialect = row["dialect"]
    version = "csv-v1" if dialect == "sqlite" else "aesgcm-v1"
    if dialect not in {"postgres", "mysql", "mariadb", "sqlite"}:
        raise HTTPException(409, "Source adapter unavailable for jobs.")
    if row["key_version"] != version or not row["encrypted_credential"]:
        raise HTTPException(409, "Source unavailable for jobs.")
    try:
        uri = decrypt_uri(row["encrypted_credential"], config.encryption_key, source_id)
        if dialect != "sqlite":
            api.check_remote_uri(uri, config.target_hosts, dialect)
    except (InvalidTag, ValueError, TypeError):
        raise HTTPException(409, "Source unavailable for jobs.") from None
    return Source(org_id, source_id, dialect, uri, policy,
                  keyed(config.encryption_key, b"credential", [version, uri]))


async def load_source(config, actor, source_id, org_id):
    conn = await api.control(config)
    try:
        async with conn.transaction():
            return await source_in_transaction(conn, config, actor, source_id, org_id)
    finally:
        await conn.close()


@dataclass(frozen=True)
class Prepared:
    source: Source
    compiled: str = field(repr=False)
    sql_dialect: str
    source_schema: str | None
    policy_version: str
    schema_version: str
    plan_hash: str
    privacy_assessment: object | None = field(default=None, repr=False, compare=False)


async def prepare(source, sql, *, include_privacy_assessment=False):
    kind = "csv-v1" if source.dialect == "sqlite" else source.dialect
    options = api.compiler_options(source.uri, kind)
    if kind == "csv-v1":
        reflected, _ = await run_in_threadpool(api.read_csv, source.uri)
    else:
        async with api.remote_connection(source.uri, kind) as target:
            reflected = await api.remote_reflection(target, kind)
    compiled = compile_query(sql, reflected, source.policy, **options)
    policy_version = policy_digest(source.policy)
    schema_version = digest(reflected)
    sql_dialect = options["dialect"]
    source_schema = options.get("source_schema")
    # Exact plan-v2 algorithm from the adapter contract, independently tested.
    plan_hash = digest(["plan-v2", str(source.database_id), sql_dialect, source_schema,
                        policy_version, schema_version, compiled])
    assessment = None
    if include_privacy_assessment:
        from .privacy_assessment import assess_query
        assessment = await run_in_threadpool(assess_query, compiled, reflected,
                                             dialect=sql_dialect, source_id=source.database_id)
    return Prepared(source, compiled, sql_dialect, source_schema, policy_version,
                    schema_version, plan_hash, assessment)


async def verify_job(config, job, *, include_privacy_assessment=False):
    """Re-read current policy, credentials and schema; never trust persisted SQL as compiled."""
    if getattr(job, "job_kind", "sql_v1") != "sql_v1" or job.key_version != KEY_VERSION:
        raise ValueError("Unsupported SQL job kind or key version")
    envelope = unseal(config.encryption_key, job.org_id, job.database_id,
                      job.actor_id, job.request_ciphertext)
    source = await load_source(config, job.actor_id, job.database_id, job.org_id)
    if not hmac.compare_digest(envelope["credential_hash"], source.credential_hash):
        raise ValueError("Source credential changed")
    if include_privacy_assessment:
        prepared = await prepare(source, envelope["sql"], include_privacy_assessment=True)
    else:
        prepared = await prepare(source, envelope["sql"])
    current = await load_source(config, job.actor_id, job.database_id, job.org_id)
    if (current.dialect != source.dialect or current.credential_hash != source.credential_hash
        or policy_digest(current.policy) != prepared.policy_version):
        raise ValueError("Source or policy changed during authorization")
    if (prepared.plan_hash, prepared.policy_version, prepared.schema_version) != (
        job.plan_hash, job.policy_version, job.schema_version
    ):
        raise ValueError("Job plan changed")
    return prepared


class WorkerReauthorizer:
    """Lazy adapter binding so API can be reviewed independently from worker PR."""
    def __init__(self, config):
        self.config = config

    async def authorize(self, job):
        import asyncpg
        from .jobs.worker import AuthorizedExecution, ReauthorizationError
        from .adapters.base import CredentialLease, ExecutionLimits, create_compiled_plan
        from .adapters.registry import get_adapter

        try:
            # Local development feature only; never enabled implicitly.
            if os.getenv("MORPHY_JOBS_ENABLED") != "1" or os.getenv("VERCEL"):
                raise ReauthorizationError("POLICY_DENIED")
            p = await verify_job(self.config, job)
            lease = CredentialLease(job.database_id, p.source.dialect, p.source.uri,
                                    source_schema=p.source_schema,
                                    key_version="csv-v1" if p.source.dialect=="sqlite" else "aesgcm-v1")
            plan = create_compiled_plan(lease, p.compiled, sql_dialect=p.sql_dialect,
                                        policy_version=p.policy_version, schema_version=p.schema_version)
            if plan.plan_hash != p.plan_hash:
                raise ReauthorizationError("PLAN_STALE")
            adapter = get_adapter(p.source.dialect, allowed_hosts=self.config.target_hosts)
            return AuthorizedExecution(adapter, lease, plan,
                ExecutionLimits(max_bytes=min(job.max_result_bytes, 2_000_000)),
                p.policy_version, p.schema_version, p.plan_hash)
        except HTTPException as error:
            raise ReauthorizationError("POLICY_DENIED" if error.status_code in {403,404} else "PLAN_STALE") from None
        except (ValueError, TypeError, KeyError, InvalidTag, SqlglotError):
            raise ReauthorizationError("PLAN_STALE") from None
        except PermissionError:
            raise ReauthorizationError("POLICY_DENIED") from None
        except (asyncpg.PostgresError, OSError, TimeoutError):
            raise ReauthorizationError("ADAPTER_UNAVAILABLE") from None

    async def verify_in_transaction(self, conn, job):
        """Hold the org lock while checking membership, policy, and credential digests.

        Prevents policy revocation or credential rotation from racing between
        post-upload reauthorization and atomic publish_query_result() commit.
        """
        from .jobs.worker import ReauthorizationError

        try:
            if os.getenv("MORPHY_JOBS_ENABLED") != "1" or os.getenv("VERCEL"):
                raise ReauthorizationError("POLICY_DENIED")
            if getattr(job, "job_kind", "sql_v1") != "sql_v1" or job.key_version != KEY_VERSION:
                raise ReauthorizationError("PLAN_STALE")
            envelope = unseal(self.config.encryption_key, job.org_id, job.database_id,
                              job.actor_id, job.request_ciphertext)
            current = await source_in_transaction(
                conn, self.config, job.actor_id, job.database_id, job.org_id, lock=True
            )
            if not hmac.compare_digest(envelope["credential_hash"], current.credential_hash):
                raise ReauthorizationError("PLAN_STALE")
            if policy_digest(current.policy) != job.policy_version:
                raise ReauthorizationError("PLAN_STALE")
        except HTTPException as error:
            raise ReauthorizationError(
                "POLICY_DENIED" if error.status_code in {403, 404} else "PLAN_STALE"
            ) from None
        except (ValueError, TypeError, KeyError, InvalidTag):
            raise ReauthorizationError("PLAN_STALE") from None

