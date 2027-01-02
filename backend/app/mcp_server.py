"""Local stdio MCP facade over MORPHY's authenticated engine.

No direct database connection, privileged service credential, or unapproved
query execution. The operator configures a loopback API endpoint, an ordinary
user token, and explicit source/job allowlists. MCP inputs cannot change any of
these or self-approve execution, federation, or exports.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import os
import unicodedata
from urllib.parse import urlsplit
from uuid import UUID

import httpx

_MAX_RESPONSE = 2_000_000
_MAX_PRIVACY_RESPONSE = 4096
_MAX_DISCOVERY_RESPONSE = 65536
_DISCOVERY_DIALECTS = frozenset({"postgres", "mysql", "mariadb", "sqlite"})
_JOB_STATES = frozenset({"QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"})
_EXPORT_FORMATS = frozenset({"csv", "parquet"})
_WITHHELD_BODY = b'{"columns":[],"rows":[],"status":"withheld"}'
_WITHHELD_DIGEST = hashlib.sha256(_WITHHELD_BODY).hexdigest()
_PRIVACY_POLICY = "result-preview-alpha-1"
_MAX_SQL_CHARS = 8000
_MAX_SQL_BYTES = 32000
_MAX_LINEAGE_COLUMNS = 128


class MCPUnavailable(ValueError):
    pass


def _origin(raw):
    try:
        url = urlsplit(raw)
        if (
            url.scheme not in {"http", "https"}
            or url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or url.username is not None
            or url.password is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
        ):
            raise ValueError
        host = "127.0.0.1" if url.hostname == "localhost" else url.hostname
        if host == "::1":
            host = "[::1]"
        return f"{url.scheme}://{host}" + (f":{url.port}" if url.port is not None else "")
    except (ValueError, TypeError):
        raise MCPUnavailable("Configure a loopback MORPHY engine origin.") from None


def _valid_token(token: object) -> str:
    if (
        not isinstance(token, str)
        or not token
        or len(token) > 12000
        or not token.isascii()
        or any(ord(c) <= 32 or ord(c) > 126 for c in token)
    ):
        raise ValueError("Invalid token.")
    return token


def _parse_uuid(value: object, *, reject_nil: bool = False) -> UUID:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError("Invalid UUID.")
    parsed = UUID(value)
    if reject_nil and parsed.int == 0:
        raise ValueError("Nil UUID rejected.")
    return parsed


def _parse_idempotency_key(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 8 <= len(value) <= 128
        or not value.isascii()
        or any(ord(c) < 33 or ord(c) > 126 for c in value)
    ):
        raise ValueError("Invalid idempotency key.")
    return value


def _validate_sql(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > _MAX_SQL_CHARS
        or len(value.encode("utf-8")) > _MAX_SQL_BYTES
    ):
        raise ValueError("Invalid SQL.")
    return value


def _flag(name: str) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "" or raw == "0":
        return False
    if raw == "1":
        return True
    raise ValueError(f"Malformed flag {name}.")


def _parse_uuid_set(env_name: str, *, max_items: int = 100) -> frozenset[UUID]:
    raw = os.environ[env_name]
    parts = raw.split(",")
    if not 1 <= len(parts) <= max_items:
        raise ValueError("Invalid UUID list size.")
    out = set()
    for part in parts:
        cleaned = part.strip()
        if not cleaned:
            raise ValueError("Empty UUID entry.")
        out.add(_parse_uuid(cleaned, reject_nil=True))
    return frozenset(out)


def _parse_pairs(
    env_name: str,
    source_ids: frozenset[UUID],
    *,
    max_pairs: int = 100,
    max_orgs: int | None = None,
) -> frozenset[tuple[UUID, UUID]]:
    raw = os.environ[env_name]
    entries = raw.split(",")
    if not 1 <= len(entries) <= max_pairs:
        raise ValueError("Invalid pair list size.")
    pairs: list[tuple[UUID, UUID]] = []
    for entry in entries:
        parts = entry.strip().split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise ValueError("Invalid org/source pair.")
        org, source = _parse_uuid(parts[0], reject_nil=True), _parse_uuid(parts[1], reject_nil=True)
        if source not in source_ids:
            raise ValueError("Source not in allowlist.")
        pairs.append((org, source))
    result = frozenset(pairs)
    if max_orgs is not None and len({org for org, _ in result}) > max_orgs:
        raise ValueError("Too many workspaces.")
    return result


def _parse_triples(
    env_name: str,
    source_ids: frozenset[UUID],
    *,
    max_entries: int = 100,
) -> frozenset[tuple[UUID, UUID, UUID]]:
    raw = os.environ[env_name]
    entries = raw.split(",")
    if not 1 <= len(entries) <= max_entries:
        raise ValueError("Invalid triple list size.")
    triples: list[tuple[UUID, UUID, UUID]] = []
    for entry in entries:
        parts = entry.strip().split("/")
        if len(parts) != 3 or not all(parts):
            raise ValueError("Invalid org/source/job triple.")
        org, source, job = (_parse_uuid(p, reject_nil=True) for p in parts)
        if source not in source_ids:
            raise ValueError("Source not in allowlist.")
        triples.append((org, source, job))
    return frozenset(triples)


def _safe_str(value: object, *, max_len: int = 256, allow_empty: bool = False) -> bool:
    if not isinstance(value, str):
        return False
    if not allow_empty and len(value) < 1:
        return False
    if len(value) > max_len:
        return False
    if any(unicodedata.category(c).startswith("C") for c in value):
        return False
    return True


def tool_readiness_catalog() -> list[dict[str, object]]:
    """Return readiness metadata for all 15 governed MORPHY MCP tools."""
    return [
        {
            "name": "list_workspaces",
            "env_flag": "MORPHY_MCP_DISCOVERY_ENABLED",
            "scope_env": "MORPHY_MCP_DISCOVERY_SOURCES",
            "default_enabled": False,
            "requires_human_approval": False,
            "remote_auth_status": "scoped_metadata_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/mcp/discover-sources"],
        },
        {
            "name": "list_data_sources",
            "env_flag": "MORPHY_MCP_DISCOVERY_ENABLED",
            "scope_env": "MORPHY_MCP_DISCOVERY_SOURCES",
            "default_enabled": False,
            "requires_human_approval": False,
            "remote_auth_status": "scoped_metadata_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/mcp/discover-sources"],
        },
        {
            "name": "get_schema",
            "env_flag": "MORPHY_MCP_LOCAL_ENABLED",
            "scope_env": "MORPHY_MCP_SOURCE_IDS",
            "default_enabled": True,
            "requires_human_approval": False,
            "remote_auth_status": "metadata_only_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/engine/databases/{database_id}/schema"],
        },
        {
            "name": "search_schema",
            "env_flag": "MORPHY_MCP_DISCOVERY_ENABLED",
            "scope_env": "MORPHY_MCP_DISCOVERY_SOURCES",
            "default_enabled": False,
            "requires_human_approval": False,
            "remote_auth_status": "scoped_metadata_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/mcp/search-schema"],
        },
        {
            "name": "generate_query",
            "env_flag": "MORPHY_MCP_LOCAL_ENABLED",
            "scope_env": "MORPHY_MCP_SOURCE_IDS",
            "default_enabled": True,
            "requires_human_approval": False,
            "remote_auth_status": "draft_only_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/engine/databases/{database_id}/generate"],
        },
        {
            "name": "validate_query",
            "env_flag": "MORPHY_MCP_VALIDATION_ENABLED",
            "scope_env": "MORPHY_MCP_VALIDATION_SOURCES",
            "default_enabled": False,
            "requires_human_approval": False,
            "remote_auth_status": "policy_validation_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/mcp/validate-query"],
        },
        {
            "name": "get_job_status",
            "env_flag": "MORPHY_MCP_RESULT_TOOLS_ENABLED",
            "scope_env": "MORPHY_MCP_RESULT_JOBS",
            "default_enabled": False,
            "requires_human_approval": False,
            "remote_auth_status": "scoped_metadata_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/jobs/{job_id}"],
        },
        {
            "name": "get_privacy_preview",
            "env_flag": "MORPHY_MCP_RESULT_TOOLS_ENABLED",
            "scope_env": "MORPHY_MCP_RESULT_JOBS",
            "default_enabled": False,
            "requires_human_approval": False,
            "remote_auth_status": "withheld_only_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/jobs/{job_id}/privacy-preview"],
        },
        {
            "name": "get_privacy_receipt",
            "env_flag": "MORPHY_MCP_RESULT_TOOLS_ENABLED",
            "scope_env": "MORPHY_MCP_RESULT_JOBS",
            "default_enabled": False,
            "requires_human_approval": False,
            "remote_auth_status": "withheld_only_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/jobs/{job_id}/privacy-receipts/{receipt_id}"],
        },
        {
            "name": "execute_query",
            "env_flag": "MORPHY_MCP_EXECUTION_ENABLED",
            "scope_env": "MORPHY_MCP_EXECUTION_SOURCES",
            "default_enabled": False,
            "requires_human_approval": True,
            "remote_auth_status": "blocked_pending_remote_authorization",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/mcp/approvals/{approval_id}", "/api/v2/jobs"],
        },
        {
            "name": "prepare_federation",
            "env_flag": "MORPHY_MCP_FEDERATION_ENABLED",
            "scope_env": "MORPHY_MCP_FEDERATION_SOURCES",
            "default_enabled": False,
            "requires_human_approval": True,
            "remote_auth_status": "staging_prepare_only_no_approve",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/federation/preparations"],
        },
        {
            "name": "submit_job",
            "env_flag": "MORPHY_MCP_JOB_SUBMIT_ENABLED",
            "scope_env": "MORPHY_MCP_JOB_SOURCES|MORPHY_MCP_FEDERATION_SOURCES",
            "default_enabled": False,
            "requires_human_approval": True,
            "remote_auth_status": "human_approval_required",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": [
                "/api/v2/federation/preparations/{approval_id}/submit",
                "/api/v2/mcp/approvals/{approval_id}",
                "/api/v2/jobs",
            ],
        },
        {
            "name": "get_results",
            "env_flag": "MORPHY_MCP_RESULT_TOOLS_ENABLED",
            "scope_env": "MORPHY_MCP_RESULT_JOBS",
            "default_enabled": False,
            "requires_human_approval": False,
            "remote_auth_status": "blocked_pending_remote_authorization",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/v2/jobs/{job_id}/privacy-preview"],
        },
        {
            "name": "export_results",
            "env_flag": "MORPHY_MCP_EXPORT_ENABLED",
            "scope_env": "MORPHY_MCP_EXPORT_JOBS",
            "default_enabled": False,
            "requires_human_approval": True,
            "remote_auth_status": "blocked_pending_remote_authorization",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": [
                "/api/v2/mcp/export-authorizations/{approval_id}",
                "/api/v2/exports",
            ],
        },
        {
            "name": "get_data_lineage",
            "env_flag": "MORPHY_MCP_RESULT_TOOLS_ENABLED|MORPHY_MCP_DISCOVERY_ENABLED",
            "scope_env": "MORPHY_MCP_DISCOVERY_SOURCES|MORPHY_MCP_VALIDATION_SOURCES|MORPHY_MCP_RESULT_JOBS",
            "default_enabled": False,
            "requires_human_approval": False,
            "remote_auth_status": "scoped_metadata_alpha",
            "exposes_raw_rows": False,
            "exposes_raw_bytes": False,
            "self_approval_allowed": False,
            "backend_endpoints": ["/api/engine/databases/{database_id}/schema"],
        },
    ]


@dataclass(frozen=True)
class EngineClient:
    origin: str
    token: str = field(repr=False)
    source_ids: frozenset[UUID] = field(repr=False)
    approved_jobs: frozenset[tuple[UUID, UUID, UUID]] = field(default_factory=frozenset, repr=False)
    approved_validation_sources: frozenset[tuple[UUID, UUID]] = field(default_factory=frozenset, repr=False)
    approved_discovery_sources: frozenset[tuple[UUID, UUID]] = field(default_factory=frozenset, repr=False)
    approved_execution_sources: frozenset[tuple[UUID, UUID]] = field(default_factory=frozenset, repr=False)
    approved_federation_sources: frozenset[tuple[UUID, UUID]] = field(default_factory=frozenset, repr=False)
    approved_job_sources: frozenset[tuple[UUID, UUID]] = field(default_factory=frozenset, repr=False)
    approved_export_jobs: frozenset[tuple[UUID, UUID, UUID]] = field(default_factory=frozenset, repr=False)
    results_metadata_enabled: bool = False
    lineage_enabled: bool = False
    job_submit_enabled: bool = False

    def _source(self, source_id: str) -> str:
        try:
            source = UUID(source_id)
            if source not in self.source_ids:
                raise ValueError
            return str(source)
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Source unavailable.") from None

    async def _fetch(
        self,
        method,
        path,
        body=None,
        *,
        limit=_MAX_RESPONSE,
        extra_headers: dict[str, str] | None = None,
    ):
        try:
            origin = _origin(self.origin)
            _valid_token(self.token)
            headers = {
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
            }
            if extra_headers:
                for key, val in extra_headers.items():
                    if key.lower() in {"authorization", "accept", "host"}:
                        raise ValueError
                    headers[key] = val
            async with asyncio.timeout(195):
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(195, connect=5),
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    async with client.stream(
                        method,
                        origin + path,
                        json=body,
                        headers=headers,
                    ) as r:
                        r.raise_for_status()
                        data = bytearray()
                        async for chunk in r.aiter_bytes():
                            if len(data) + len(chunk) > limit:
                                raise ValueError
                            data.extend(chunk)
                        resp_headers = r.headers
            result = json.loads(data)
            if type(result) is not dict:
                raise ValueError
            return result, bytes(data), resp_headers
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, RecursionError):
            raise MCPUnavailable("MORPHY request unavailable or denied.") from None

    async def _request(self, method, path, body=None):
        result, _, _ = await self._fetch(method, path, body)
        return result

    async def get_schema(self, source_id: str):
        source = self._source(source_id)
        result = await self._request("GET", f"/api/engine/databases/{source}/schema")
        # Only the permitted schema contract, not arbitrary engine payloads.
        if (
            type(result.get("tables")) is not dict
            or not isinstance(result.get("dialect"), str)
            or any(
                not isinstance(t, str)
                or type(cols) is not dict
                or any(not isinstance(c, str) or not isinstance(typ, str) for c, typ in cols.items())
                for t, cols in result["tables"].items()
            )
        ):
            raise MCPUnavailable("Invalid schema response.")
        return {"dialect": result["dialect"], "tables": result["tables"]}

    async def generate_query(self, source_id: str, question: str):
        source = self._source(source_id)
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            raise MCPUnavailable("Invalid question.")
        result = await self._request(
            "POST",
            f"/api/engine/databases/{source}/generate",
            {"question": question},
        )
        if (
            not isinstance(result.get("sql"), str)
            or len(result["sql"]) > 32000
            or result.get("requires_execution") is not True
        ):
            raise MCPUnavailable("No valid permitted draft available.")
        return {
            "sql": result["sql"],
            "requires_execution": True,
            "message": "Draft only. Review and execute explicitly in MORPHY.",
        }

    def _discovery_candidates(self, org_id):
        try:
            org = UUID(org_id)
            ids = {source for workspace, source in self.approved_discovery_sources if workspace == org}
            if not ids or len(ids) > 100 or not ids <= self.source_ids:
                raise ValueError
            return str(org), frozenset(map(str, ids))
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Discovery unavailable.") from None

    async def list_data_sources(self, org_id: str):
        org, ids = self._discovery_candidates(org_id)
        result, _, _ = await self._fetch(
            "POST",
            "/api/v2/mcp/discover-sources",
            {"org_id": org, "source_ids": sorted(ids)},
            limit=_MAX_DISCOVERY_RESPONSE,
        )
        if (
            set(result) != {"org_id", "sources"}
            or result["org_id"] != org
            or type(result["sources"]) is not list
            or len(result["sources"]) > len(ids)
        ):
            raise MCPUnavailable("Discovery unavailable.")
        seen = set()
        for item in result["sources"]:
            if (
                type(item) is not dict
                or set(item) != {"source_id", "dialect"}
                or type(item["source_id"]) is not str
                or item["source_id"] not in ids
                or item["source_id"] in seen
                or type(item["dialect"]) is not str
                or item["dialect"] not in _DISCOVERY_DIALECTS
            ):
                raise MCPUnavailable("Discovery unavailable.")
            seen.add(item["source_id"])
        return {"org_id": org, "sources": result["sources"]}

    async def list_workspaces(self):
        orgs = sorted({str(org) for org, _ in self.approved_discovery_sources})
        if not 1 <= len(orgs) <= 10:
            raise MCPUnavailable("Discovery unavailable.")
        visible = []
        for org in orgs:
            if (await self.list_data_sources(org))["sources"]:
                visible.append({"org_id": org})
        return {"workspaces": visible}

    async def search_schema(self, org_id: str, source_id: str, term: str):
        org, ids = self._discovery_candidates(org_id)
        source = self._source(source_id)
        if (
            source not in ids
            or not isinstance(term, str)
            or not term.strip()
            or len(term) > 128
            or any(unicodedata.category(c).startswith("C") for c in term)
        ):
            raise MCPUnavailable("Schema search unavailable.")
        result, _, _ = await self._fetch(
            "POST",
            "/api/v2/mcp/search-schema",
            {"org_id": org, "database_id": source, "term": term},
            limit=_MAX_DISCOVERY_RESPONSE,
        )
        if (
            set(result) != {"org_id", "source_id", "matches"}
            or result["org_id"] != org
            or result["source_id"] != source
            or type(result["matches"]) is not list
            or len(result["matches"]) > 25
        ):
            raise MCPUnavailable("Schema search unavailable.")
        from .engine.privacy_egress import inspect_text

        for item in result["matches"]:
            if (
                type(item) is not dict
                or set(item) != {"table", "column", "type"}
                or any(
                    not _safe_str(v, max_len=256) or inspect_text(v)
                    for v in item.values()
                )
            ):
                raise MCPUnavailable("Schema search unavailable.")
            if (
                term.strip().casefold() not in item["table"].casefold()
                and term.strip().casefold() not in item["column"].casefold()
            ):
                raise MCPUnavailable("Schema search unavailable.")
        return result

    async def validate_query(self, org_id: str, source_id: str, sql: str):
        try:
            org, source = UUID(org_id), UUID(source_id)
            if source not in self.source_ids or (org, source) not in self.approved_validation_sources:
                raise ValueError
            _validate_sql(sql)
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Validation unavailable.") from None
        result, _, _ = await self._fetch(
            "POST",
            "/api/v2/mcp/validate-query",
            {"org_id": str(org), "database_id": str(source), "sql": sql},
            limit=_MAX_PRIVACY_RESPONSE,
        )
        if (
            set(result) != {"status", "requires_human_approval", "execution_enabled"}
            or result.get("status") != "policy_validated"
            or result.get("requires_human_approval") is not True
            or result.get("execution_enabled") is not False
        ):
            raise MCPUnavailable("Validation unavailable.")
        return {
            "status": "policy_validated",
            "requires_human_approval": True,
            "execution_enabled": False,
        }

    def _job(self, org_id, source_id, job_id):
        try:
            org, source, job = UUID(org_id), UUID(source_id), UUID(job_id)
            if source not in self.source_ids or (org, source, job) not in self.approved_jobs:
                raise ValueError
            return str(org), str(source), str(job)
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Job unavailable.") from None

    async def get_job_status(self, org_id: str, source_id: str, job_id: str):
        org, source, job = self._job(org_id, source_id, job_id)
        result, _, _ = await self._fetch("GET", f"/api/v2/jobs/{job}?org_id={org}", limit=_MAX_PRIVACY_RESPONSE)
        if (
            result.get("id") != job
            or result.get("org_id") != org
            or result.get("database_id") != source
            or type(result.get("state")) is not str
            or result["state"] not in _JOB_STATES
            or type(result.get("cancel_requested")) is not bool
        ):
            raise MCPUnavailable("Job unavailable.")
        # No SQL, errors, timestamps, worker information or arbitrary metadata.
        return {"job_id": job, "state": result["state"], "cancel_requested": result["cancel_requested"]}

    async def get_privacy_preview(self, org_id: str, source_id: str, job_id: str):
        org, source, job = self._job(org_id, source_id, job_id)
        status = await self.get_job_status(org, source, job)
        if status["state"] != "SUCCEEDED" or status["cancel_requested"]:
            raise MCPUnavailable("Protected preview unavailable.")
        result, wire, headers = await self._fetch(
            "GET",
            f"/api/v2/jobs/{job}/privacy-preview?org_id={org}",
            limit=_MAX_PRIVACY_RESPONSE,
        )
        # Alpha never forwards real values. Require exact canonical withheld
        # envelope, policy identifier and digest of the actual bytes received.
        if (
            wire != _WITHHELD_BODY
            or result != {"status": "withheld", "columns": [], "rows": []}
            or headers.get("X-Morphy-Privacy-Policy") != _PRIVACY_POLICY
            or headers.get("X-Morphy-Privacy-SHA256") != _WITHHELD_DIGEST
        ):
            raise MCPUnavailable("Protected preview unavailable.")
        try:
            receipt = str(UUID(headers["X-Morphy-Privacy-Receipt-ID"]))
        except (KeyError, ValueError, TypeError, AttributeError):
            raise MCPUnavailable("Protected preview unavailable.") from None
        return {
            "status": "withheld",
            "columns": [],
            "rows": [],
            "privacy_receipt": {
                "id": receipt,
                "policy_version": _PRIVACY_POLICY,
                "response_sha256": _WITHHELD_DIGEST,
                "event": "preview_prepared",
            },
        }

    async def get_privacy_receipt(self, org_id: str, source_id: str, job_id: str, receipt_id: str):
        org, source, job = self._job(org_id, source_id, job_id)
        try:
            receipt = str(UUID(receipt_id))
        except (ValueError, TypeError, AttributeError):
            raise MCPUnavailable("Privacy receipt unavailable.") from None
        status = await self.get_job_status(org, source, job)
        if status["state"] != "SUCCEEDED" or status["cancel_requested"]:
            raise MCPUnavailable("Privacy receipt unavailable.")
        result, _, _ = await self._fetch(
            "GET",
            f"/api/v2/jobs/{job}/privacy-receipts/{receipt}?org_id={org}",
            limit=_MAX_PRIVACY_RESPONSE,
        )
        if (
            result.get("id") != receipt
            or result.get("job_id") != job
            or result.get("org_id") != org
            or result.get("event") != "preview_prepared"
            or result.get("disposition") != "withheld"
            or result.get("policy_version") != _PRIVACY_POLICY
            or result.get("response_sha256") != _WITHHELD_DIGEST
        ):
            raise MCPUnavailable("Privacy receipt unavailable.")
        return {
            "id": receipt,
            "event": "preview_prepared",
            "disposition": "withheld",
            "policy_version": _PRIVACY_POLICY,
            "response_sha256": _WITHHELD_DIGEST,
        }

    async def get_results(self, org_id: str, source_id: str, job_id: str):
        """Return withheld-only result metadata; never expose raw rows."""
        preview = await self.get_privacy_preview(org_id, source_id, job_id)
        return {
            "status": "withheld",
            "reason": "raw_results_disabled_pending_remote_authorization",
            "columns": [],
            "rows": [],
            "raw_rows_exposed": False,
            "privacy_receipt": preview["privacy_receipt"],
        }

    async def _verify_sql_approval(self, org: str, source: str, sql: str, approval_id: str) -> None:
        sql_sha = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        approval, _, _ = await self._fetch(
            "GET",
            f"/api/v2/mcp/approvals/{approval_id}?org_id={org}",
            limit=_MAX_PRIVACY_RESPONSE,
        )
        if (
            approval.get("approval_id") != approval_id
            or approval.get("org_id") != org
            or approval.get("database_id") != source
            or approval.get("sql_sha256") != sql_sha
            or approval.get("approved") is not True
            or approval.get("self_approved") is not False
        ):
            raise MCPUnavailable("Execution requires verified human approval.")

    async def execute_query(self, org_id: str, source_id: str, sql: str, human_approval_id: str):
        """Submit a governed SQL execution only with verified human approval."""
        try:
            org_u = _parse_uuid(org_id, reject_nil=True)
            source_u = _parse_uuid(source_id, reject_nil=True)
            approval_u = _parse_uuid(human_approval_id, reject_nil=True)
            if (
                source_u not in self.source_ids
                or (org_u, source_u) not in self.approved_execution_sources
            ):
                raise ValueError
            checked_sql = _validate_sql(sql)
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Execution unavailable or missing human approval.") from None
        org, source, approval_id = str(org_u), str(source_u), str(approval_u)
        await self._verify_sql_approval(org, source, checked_sql, approval_id)
        idempotency_key = _parse_idempotency_key(f"mcp-exec-{approval_id}")
        result, _, _ = await self._fetch(
            "POST",
            "/api/v2/jobs",
            {"org_id": org, "database_id": source, "sql": checked_sql},
            limit=_MAX_PRIVACY_RESPONSE,
            extra_headers={"Idempotency-Key": idempotency_key},
        )
        try:
            job_id = str(_parse_uuid(result.get("id"), reject_nil=True))
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Execution unavailable.") from None
        if (
            result.get("org_id") != org
            or result.get("database_id") != source
            or type(result.get("state")) is not str
            or result["state"] not in _JOB_STATES
        ):
            raise MCPUnavailable("Execution unavailable.")
        return {
            "job_id": job_id,
            "org_id": org,
            "source_id": source,
            "state": result["state"],
            "human_approval_id": approval_id,
            "raw_rows_exposed": False,
        }

    async def prepare_federation(self, org_id: str, plan: dict):
        """Prepare a two-source federation plan for human approval (never approves)."""
        try:
            from .engine.federation.plan import parse_plan

            org_u = _parse_uuid(org_id, reject_nil=True)
            parsed = parse_plan(plan)
            left_u = _parse_uuid(parsed.left.database_id, reject_nil=True)
            right_u = _parse_uuid(parsed.right.database_id, reject_nil=True)
            if (
                left_u == right_u
                or left_u not in self.source_ids
                or right_u not in self.source_ids
                or (org_u, left_u) not in self.approved_federation_sources
                or (org_u, right_u) not in self.approved_federation_sources
            ):
                raise ValueError
            wire_plan = parsed.to_wire()
        except (TypeError, ValueError, KeyError, AttributeError):
            raise MCPUnavailable("Federation preparation unavailable.") from None
        org = str(org_u)
        result, _, _ = await self._fetch(
            "POST",
            "/api/v2/federation/preparations",
            {"org_id": org, "plan": wire_plan},
            limit=_MAX_DISCOVERY_RESPONSE,
        )
        try:
            approval_id = str(_parse_uuid(result.get("approval_id"), reject_nil=True))
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Federation preparation unavailable.") from None
        expires_at = result.get("expires_at")
        if (
            result.get("approved") is not False
            or result.get("plan") != wire_plan
            or not _safe_str(expires_at, max_len=64)
        ):
            raise MCPUnavailable("Federation preparation unavailable.")
        return {
            "approval_id": approval_id,
            "org_id": org,
            "approved": False,
            "requires_human_approval": True,
            "expires_at": expires_at,
            "plan": wire_plan,
            "message": "Prepared for human review only. Approve explicitly in MORPHY; MCP cannot approve.",
        }

    async def submit_job(
        self,
        org_id: str,
        source_id: str,
        idempotency_key: str,
        human_approval_id: str,
        second_source_id: str | None = None,
        sql: str | None = None,
    ):
        """Submit an already human-approved job with idempotency protection."""
        allowed_pairs = self.approved_job_sources | self.approved_federation_sources
        try:
            if not self.job_submit_enabled or not allowed_pairs:
                raise ValueError
            org_u = _parse_uuid(org_id, reject_nil=True)
            source_u = _parse_uuid(source_id, reject_nil=True)
            approval_u = _parse_uuid(human_approval_id, reject_nil=True)
            idem_key = _parse_idempotency_key(idempotency_key)
            if source_u not in self.source_ids or (org_u, source_u) not in allowed_pairs:
                raise ValueError
            second_u: UUID | None = None
            checked_sql: str | None = None
            if second_source_id is not None:
                if sql is not None:
                    raise ValueError
                second_u = _parse_uuid(second_source_id, reject_nil=True)
                if (
                    second_u == source_u
                    or second_u not in self.source_ids
                    or (org_u, second_u) not in allowed_pairs
                ):
                    raise ValueError
            else:
                checked_sql = _validate_sql(sql)
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Job submission unavailable or missing approval.") from None

        org, source, approval_id = str(org_u), str(source_u), str(approval_u)
        if second_u is not None:
            second = str(second_u)
            preview, _, _ = await self._fetch(
                "GET",
                f"/api/v2/federation/preparations/{approval_id}?org_id={org}",
                limit=_MAX_DISCOVERY_RESPONSE,
            )
            plan = preview.get("plan")
            if (
                preview.get("approval_id") != approval_id
                or preview.get("approved") is not True
                or type(plan) is not dict
                or type(plan.get("left")) is not dict
                or type(plan.get("right")) is not dict
                or {plan["left"].get("database_id"), plan["right"].get("database_id")} != {source, second}
            ):
                raise MCPUnavailable("Federation submission requires verified human approval.")
            result, _, _ = await self._fetch(
                "POST",
                f"/api/v2/federation/preparations/{approval_id}/submit",
                {"org_id": org},
                limit=_MAX_PRIVACY_RESPONSE,
                extra_headers={"Idempotency-Key": idem_key},
            )
            try:
                job_id = str(_parse_uuid(result.get("id"), reject_nil=True))
            except (TypeError, ValueError, AttributeError):
                raise MCPUnavailable("Job submission unavailable.") from None
            if (
                result.get("org_id") != org
                or result.get("job_kind") != "federation_v1"
                or type(result.get("state")) is not str
                or result["state"] not in _JOB_STATES
            ):
                raise MCPUnavailable("Job submission unavailable.")
            return {
                "job_id": job_id,
                "org_id": org,
                "source_ids": [source, second],
                "job_kind": "federation_v1",
                "state": result["state"],
                "human_approval_id": approval_id,
                "raw_rows_exposed": False,
            }

        assert checked_sql is not None
        await self._verify_sql_approval(org, source, checked_sql, approval_id)
        result, _, _ = await self._fetch(
            "POST",
            "/api/v2/jobs",
            {"org_id": org, "database_id": source, "sql": checked_sql},
            limit=_MAX_PRIVACY_RESPONSE,
            extra_headers={"Idempotency-Key": idem_key},
        )
        try:
            job_id = str(_parse_uuid(result.get("id"), reject_nil=True))
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Job submission unavailable.") from None
        if (
            result.get("org_id") != org
            or result.get("database_id") != source
            or type(result.get("state")) is not str
            or result["state"] not in _JOB_STATES
        ):
            raise MCPUnavailable("Job submission unavailable.")
        return {
            "job_id": job_id,
            "org_id": org,
            "source_id": source,
            "job_kind": "sql_v1",
            "state": result["state"],
            "human_approval_id": approval_id,
            "raw_rows_exposed": False,
        }

    async def export_results(
        self,
        org_id: str,
        source_id: str,
        job_id: str,
        format: str,
        human_approval_id: str,
    ):
        """Fail closed unless backend remote authorization + human approval succeed.

        Even when authorized, returns an export metadata handle only — never raw
        file bytes to an MCP agent.
        """
        try:
            org_u = _parse_uuid(org_id, reject_nil=True)
            source_u = _parse_uuid(source_id, reject_nil=True)
            job_u = _parse_uuid(job_id, reject_nil=True)
            approval_u = _parse_uuid(human_approval_id, reject_nil=True)
            if (
                source_u not in self.source_ids
                or (org_u, source_u, job_u) not in self.approved_export_jobs
                or format not in _EXPORT_FORMATS
            ):
                raise ValueError
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("export_disabled_pending_remote_authorization") from None

        org, source, job, approval_id = str(org_u), str(source_u), str(job_u), str(approval_u)
        try:
            auth, _, _ = await self._fetch(
                "GET",
                f"/api/v2/mcp/export-authorizations/{approval_id}?org_id={org}",
                limit=_MAX_PRIVACY_RESPONSE,
            )
            if (
                auth.get("approval_id") != approval_id
                or auth.get("org_id") != org
                or auth.get("database_id") != source
                or auth.get("job_id") != job
                or auth.get("format") != format
                or auth.get("remote_authorized") is not True
                or auth.get("approved") is not True
                or auth.get("self_approved") is not False
            ):
                raise ValueError
            created, _, _ = await self._fetch(
                "POST",
                "/api/v2/exports",
                {"org_id": org, "job_id": job, "format": format},
                limit=_MAX_PRIVACY_RESPONSE,
            )
            export_id = str(_parse_uuid(created.get("id"), reject_nil=True))
            if (
                created.get("job_id") != job
                or created.get("format") != format
                or created.get("status") != "AVAILABLE_ON_DEMAND"
            ):
                raise ValueError
        except (MCPUnavailable, TypeError, ValueError, AttributeError):
            raise MCPUnavailable("export_disabled_pending_remote_authorization") from None

        return {
            "export_id": export_id,
            "job_id": job,
            "format": format,
            "status": "AVAILABLE_ON_DEMAND",
            "bytes_exposed": False,
            "download_via": "authenticated_morphy_ui_or_cli",
        }

    def _lineage_sources(self) -> frozenset[tuple[UUID, UUID]]:
        from_jobs = frozenset((org, source) for org, source, _ in self.approved_jobs)
        return self.approved_discovery_sources | self.approved_validation_sources | from_jobs

    async def get_data_lineage(self, org_id: str, source_id: str, sql: str):
        """Return column/source provenance metadata only; no raw rows or samples."""
        try:
            org_u = _parse_uuid(org_id, reject_nil=True)
            source_u = _parse_uuid(source_id, reject_nil=True)
            if source_u not in self.source_ids or (org_u, source_u) not in self._lineage_sources():
                raise ValueError
            checked_sql = _validate_sql(sql)
        except (TypeError, ValueError, AttributeError):
            raise MCPUnavailable("Lineage unavailable.") from None

        schema = await self.get_schema(str(source_u))
        try:
            from .engine.lineage.analyzer import analyze_query_lineage
            from .engine.privacy_egress import inspect_text
        except ImportError:
            raise MCPUnavailable("Lineage unavailable.") from None

        report = analyze_query_lineage(
            checked_sql,
            schema["tables"],
            dialect=schema["dialect"],
            source_id=str(source_u),
        )
        if len(report.columns) > _MAX_LINEAGE_COLUMNS:
            raise MCPUnavailable("Lineage unavailable.")
        if any(not _safe_str(t, max_len=256) or inspect_text(t) for t in report.referenced_tables):
            raise MCPUnavailable("Lineage unavailable.")

        columns = []
        for col in report.columns:
            if not _safe_str(col.output_name, max_len=256) or inspect_text(col.output_name):
                raise MCPUnavailable("Lineage unavailable.")
            refs = []
            for ref in col.source_columns:
                if (
                    not _safe_str(ref.table, max_len=256)
                    or not _safe_str(ref.column, max_len=256)
                    or inspect_text(ref.table)
                    or inspect_text(ref.column)
                ):
                    raise MCPUnavailable("Lineage unavailable.")
                refs.append(
                    {
                        "table": ref.table,
                        "column": ref.column,
                        "source_id": str(source_u),
                    }
                )
            columns.append(
                {
                    "position": col.position,
                    "output_name": col.output_name,
                    "source_columns": refs,
                    "is_direct": col.is_direct,
                    "is_alias": col.is_alias,
                    "is_aggregate": col.is_aggregate,
                    "is_calculated": col.is_calculated,
                    "is_window": col.is_window,
                    "has_set_operation": col.has_set_operation,
                    "unresolved": col.unresolved,
                    "unresolved_reasons": [
                        r for r in col.unresolved_reasons if _safe_str(r, max_len=256) and not inspect_text(r)
                    ],
                    "safe_for_external_release": False,
                }
            )
        return {
            "org_id": str(org_u),
            "source_id": str(source_u),
            "dialect": schema["dialect"],
            "referenced_tables": list(report.referenced_tables),
            "has_unresolved": report.has_unresolved,
            "has_aggregates": report.has_aggregates,
            "has_joins": report.has_joins,
            "has_ctes": report.has_ctes,
            "has_subqueries": report.has_subqueries,
            "has_set_operations": report.has_set_operations,
            "parse_error": report.parse_error,
            "columns": columns,
            "raw_data_exposed": False,
        }


def _load_scoped_client(token: str, *, origin_url: str) -> EngineClient:
    _valid_token(token)
    ids = _parse_uuid_set("MORPHY_MCP_SOURCE_IDS", max_items=100)
    approved = frozenset()
    results_metadata_enabled = False
    lineage_enabled = False
    if _flag("MORPHY_MCP_RESULT_TOOLS_ENABLED"):
        approved = _parse_triples("MORPHY_MCP_RESULT_JOBS", ids, max_entries=100)
        results_metadata_enabled = True
        lineage_enabled = True
    validation = frozenset()
    if _flag("MORPHY_MCP_VALIDATION_ENABLED"):
        validation = _parse_pairs("MORPHY_MCP_VALIDATION_SOURCES", ids, max_pairs=100)
    discovery = frozenset()
    if _flag("MORPHY_MCP_DISCOVERY_ENABLED"):
        discovery = _parse_pairs("MORPHY_MCP_DISCOVERY_SOURCES", ids, max_pairs=100, max_orgs=10)
        lineage_enabled = True
    execution = frozenset()
    if _flag("MORPHY_MCP_EXECUTION_ENABLED"):
        execution = _parse_pairs("MORPHY_MCP_EXECUTION_SOURCES", ids, max_pairs=100)
    federation = frozenset()
    if _flag("MORPHY_MCP_FEDERATION_ENABLED"):
        federation = _parse_pairs("MORPHY_MCP_FEDERATION_SOURCES", ids, max_pairs=100)
    job_sources = frozenset()
    job_submit_enabled = False
    if _flag("MORPHY_MCP_JOB_SUBMIT_ENABLED"):
        if "MORPHY_MCP_JOB_SOURCES" in os.environ:
            job_sources = _parse_pairs("MORPHY_MCP_JOB_SOURCES", ids, max_pairs=100)
        elif federation:
            job_sources = frozenset()
        else:
            raise ValueError("Missing job sources.")
        job_submit_enabled = True
    export_jobs = frozenset()
    if _flag("MORPHY_MCP_EXPORT_ENABLED"):
        export_jobs = _parse_triples("MORPHY_MCP_EXPORT_JOBS", ids, max_entries=100)
    return EngineClient(
        _origin(origin_url),
        token,
        ids,
        approved,
        validation,
        discovery,
        execution,
        federation,
        job_sources,
        export_jobs,
        results_metadata_enabled,
        lineage_enabled,
        job_submit_enabled,
    )


def load_client() -> EngineClient:
    if os.getenv("MORPHY_MCP_LOCAL_ENABLED") != "1" or os.getenv("VERCEL"):
        raise MCPUnavailable("Local MORPHY MCP is disabled.")
    try:
        token = os.environ["MORPHY_MCP_USER_TOKEN"]
        origin_url = os.getenv("MORPHY_MCP_ENGINE_URL", "http://127.0.0.1:8000")
        return _load_scoped_client(token, origin_url=origin_url)
    except (KeyError, ValueError, TypeError):
        raise MCPUnavailable("Local MCP configuration unavailable.") from None


def build_server(engine):
    from mcp.server import MCPServer

    server = MCPServer(
        "MORPHY",
        instructions=(
            "Discover permitted schema and draft governed SQL. Optional tools "
            "enforce strict operator allowlists, withheld-only previews, and "
            "verified human approval. Never treat draft SQL as executed or "
            "approved, and never expect self-approval or raw data exports."
        ),
    )

    @server.tool()
    async def get_schema(source_id: str) -> dict:
        """Read the current actor's permitted schema for one configured source UUID."""
        return await engine.get_schema(source_id)

    @server.tool()
    async def generate_query(source_id: str, question: str) -> dict:
        """Draft, but never execute, SQL for a question on a configured source."""
        return await engine.generate_query(source_id, question)

    if getattr(engine, "approved_discovery_sources", None):
        @server.tool()
        async def list_workspaces() -> dict:
            """List currently permitted configured workspace UUIDs (no workspace names)."""
            return await engine.list_workspaces()

        @server.tool()
        async def list_data_sources(org_id: str) -> dict:
            """List current permitted configured source UUIDs and dialects for a workspace."""
            return await engine.list_data_sources(org_id)

        @server.tool()
        async def search_schema(org_id: str, source_id: str, term: str) -> dict:
            """Search permitted table and column metadata only; no data samples or query execution."""
            return await engine.search_schema(org_id, source_id, term)

    if getattr(engine, "approved_validation_sources", None):
        @server.tool()
        async def validate_query(org_id: str, source_id: str, sql: str) -> dict:
            """Policy-validate an unexecuted draft. This never grants approval or execution."""
            return await engine.validate_query(org_id, source_id, sql)

    if getattr(engine, "approved_jobs", None):
        @server.tool()
        async def get_job_status(org_id: str, source_id: str, job_id: str) -> dict:
            """Read status for an explicitly operator-approved existing SQL job."""
            return await engine.get_job_status(org_id, source_id, job_id)

        @server.tool()
        async def get_privacy_preview(org_id: str, source_id: str, job_id: str) -> dict:
            """Read withheld-only preview and its receipt for an approved completed job."""
            return await engine.get_privacy_preview(org_id, source_id, job_id)

        @server.tool()
        async def get_privacy_receipt(org_id: str, source_id: str, job_id: str, receipt_id: str) -> dict:
            """Re-read authenticated metadata for a prepared withheld-only receipt."""
            return await engine.get_privacy_receipt(org_id, source_id, job_id, receipt_id)

    if getattr(engine, "results_metadata_enabled", False) and getattr(engine, "approved_jobs", None):
        @server.tool()
        async def get_results(org_id: str, source_id: str, job_id: str) -> dict:
            """Read withheld-only result metadata via privacy-preview; never exposes raw rows."""
            return await engine.get_results(org_id, source_id, job_id)

    if getattr(engine, "lineage_enabled", False):
        @server.tool()
        async def get_data_lineage(org_id: str, source_id: str, sql: str) -> dict:
            """Return column/source provenance metadata only; no raw rows or samples."""
            return await engine.get_data_lineage(org_id, source_id, sql)

    if getattr(engine, "approved_execution_sources", None):
        @server.tool()
        async def execute_query(org_id: str, source_id: str, sql: str, human_approval_id: str) -> dict:
            """Submit a governed SQL execution only with a verified human approval reference."""
            return await engine.execute_query(org_id, source_id, sql, human_approval_id)

    if getattr(engine, "approved_federation_sources", None):
        @server.tool()
        async def prepare_federation(org_id: str, plan: dict) -> dict:
            """Prepare a two-source federation plan for human approval; never approves."""
            return await engine.prepare_federation(org_id, plan)

    if getattr(engine, "job_submit_enabled", False) and (
        getattr(engine, "approved_job_sources", None)
        or getattr(engine, "approved_federation_sources", None)
    ):
        @server.tool()
        async def submit_job(
            org_id: str,
            source_id: str,
            idempotency_key: str,
            human_approval_id: str,
            second_source_id: str | None = None,
            sql: str | None = None,
        ) -> dict:
            """Submit a human-approved job with an idempotency key via the governed backend."""
            return await engine.submit_job(
                org_id,
                source_id,
                idempotency_key,
                human_approval_id,
                second_source_id=second_source_id,
                sql=sql,
            )

    if getattr(engine, "approved_export_jobs", None):
        @server.tool()
        async def export_results(
            org_id: str,
            source_id: str,
            job_id: str,
            format: str,
            human_approval_id: str,
        ) -> dict:
            """Request authorized export metadata handle only; fails closed without remote authorization."""
            return await engine.export_results(org_id, source_id, job_id, format, human_approval_id)

    return server


def main():
    build_server(load_client()).run(transport="stdio")


if __name__ == "__main__":
    main()
