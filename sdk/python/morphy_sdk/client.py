"""Thin, typed Python client matching MORPHY's confirmed v1/v2 HTTP contracts.

Forwards the caller's bearer token directly to the MORPHY backend without
implementing independent authorization logic or storing credentials.
"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

ExportFormat = Literal["csv", "parquet"]
ProviderName = Literal["groq", "cloudflare", "openrouter", "gemini", "nvidia"]

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_EXPORT_BYTES = 10 * 1024 * 1024


class MorphyAPIError(Exception):
    """Redacted error raised when the MORPHY backend returns an HTTP error."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(f"HTTP {status_code}: {message}")


def _validate_base_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    parts = urlsplit(clean)
    if parts.username is not None or parts.password is not None:
        raise ValueError("Base URL must not contain embedded credentials.")
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("Base URL must be a valid http(s) origin.")
    if parts.scheme != "https" and parts.hostname.lower() not in _LOOPBACK_HOSTS:
        raise ValueError("HTTPS is required for non-loopback MORPHY endpoints.")
    if parts.query or parts.fragment:
        raise ValueError("Base URL must not contain a query string or fragment.")
    return clean


def _validate_uuid(value: str | UUID, label: str) -> str:
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise ValueError(f"{label} must be a valid UUID.") from None


def _validate_idempotency_key(key: str) -> str:
    if (
        not (8 <= len(key) <= 128)
        or not key.isascii()
        or not all(33 <= ord(ch) <= 126 for ch in key)
    ):
        raise ValueError("Idempotency-Key must be 8..128 printable non-space ASCII chars.")
    return key


class MorphySDKClient:
    """Synchronous HTTP SDK client for MORPHY (no credential storage)."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = _validate_base_url(base_url)
        self._token = token
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"MorphySDKClient(base_url={self.base_url!r})"

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "MorphySDKClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _headers(self, *, require_auth: bool = False, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs: dict[str, str] = {"Accept": "application/json"}
        if self._token:
            hdrs["Authorization"] = f"Bearer {self._token}"
        elif require_auth:
            raise ValueError("Bearer token is required for this MORPHY endpoint.")
        if extra:
            hdrs.update(extra)
        return hdrs

    def _raise_for_error(self, response: httpx.Response) -> None:
        try:
            detail = response.json().get("detail", f"Request failed ({response.status_code}).")
        except Exception:
            detail = f"Request failed ({response.status_code})."
        raise MorphyAPIError(response.status_code, str(detail))

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        require_auth: bool = False,
    ) -> dict[str, Any]:
        resp = self._http.request(
            method,
            path,
            params=params,
            json=payload,
            headers=self._headers(require_auth=require_auth, extra=headers),
        )
        if resp.is_error:
            self._raise_for_error(resp)
        return resp.json()

    # --- Health & v1 Engine ---

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/health")

    def health_live(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/health/live")

    def health_ready(self) -> dict[str, Any]:
        return self._request_json("GET", "/api/health/ready")

    def get_schema(self, database_id: str | UUID) -> dict[str, Any]:
        db_id = _validate_uuid(database_id, "database_id")
        return self._request_json("GET", f"/api/engine/databases/{db_id}/schema", require_auth=True)

    def generate_query(self, database_id: str | UUID, question: str) -> dict[str, Any]:
        db_id = _validate_uuid(database_id, "database_id")
        return self._request_json(
            "POST",
            f"/api/engine/databases/{db_id}/generate",
            payload={"question": question},
            require_auth=True,
        )

    def execute_query(self, database_id: str | UUID, sql: str) -> dict[str, Any]:
        db_id = _validate_uuid(database_id, "database_id")
        return self._request_json(
            "POST",
            f"/api/engine/databases/{db_id}/query",
            payload={"sql": sql},
            require_auth=True,
        )

    # --- v2 Async Jobs, Results & Exports (feature-flagged on backend) ---

    def submit_job(
        self,
        org_id: str | UUID,
        database_id: str | UUID,
        sql: str,
        *,
        idempotency_key: str | None = None,
        max_result_bytes: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "org_id": _validate_uuid(org_id, "org_id"),
            "database_id": _validate_uuid(database_id, "database_id"),
            "sql": sql,
        }
        if max_result_bytes is not None:
            payload["max_result_bytes"] = max_result_bytes
        key = _validate_idempotency_key(idempotency_key or f"morphy-sdk-{uuid4().hex}")
        return self._request_json(
            "POST",
            "/api/v2/jobs",
            payload=payload,
            headers={"Idempotency-Key": key},
            require_auth=True,
        )

    def list_jobs(self, org_id: str | UUID, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        return self._request_json(
            "GET",
            "/api/v2/jobs",
            params={"org_id": _validate_uuid(org_id, "org_id"), "limit": limit, "offset": offset},
            require_auth=True,
        )

    def get_job(self, job_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/jobs/{_validate_uuid(job_id, 'job_id')}",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def cancel_job(self, job_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/v2/jobs/{_validate_uuid(job_id, 'job_id')}/cancel",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def get_job_results(self, job_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/jobs/{_validate_uuid(job_id, 'job_id')}/results",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def create_export(self, org_id: str | UUID, job_id: str | UUID, fmt: ExportFormat) -> dict[str, Any]:
        if fmt not in ("csv", "parquet"):
            raise ValueError("Export format must be 'csv' or 'parquet'.")
        return self._request_json(
            "POST",
            "/api/v2/exports",
            payload={
                "org_id": _validate_uuid(org_id, "org_id"),
                "job_id": _validate_uuid(job_id, "job_id"),
                "format": fmt,
            },
            require_auth=True,
        )

    def download_export(self, export_id: str | UUID, org_id: str | UUID) -> bytes:
        resp = self._http.get(
            f"/api/v2/exports/{_validate_uuid(export_id, 'export_id')}/download",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            headers=self._headers(require_auth=True),
        )
        if resp.is_error:
            self._raise_for_error(resp)
        if len(resp.content) > _MAX_EXPORT_BYTES:
            raise MorphyAPIError(413, "Export payload exceeds 10 MiB safety limit.")
        return resp.content

    # --- Staged Workspace AI Provider Settings (PR #89; 503 unless staging flag enabled) ---

    def get_provider_settings(self, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/ai/workspaces/{_validate_uuid(org_id, 'org_id')}/provider",
            require_auth=True,
        )

    def put_provider_settings(
        self,
        org_id: str | UUID,
        *,
        provider: ProviderName,
        model: str,
        api_key: str,
        free_account_confirmed: bool,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        if free_account_confirmed is not True:
            raise ValueError("free_account_confirmed must be explicitly True.")
        body: dict[str, Any] = {
            "provider": provider,
            "model": model,
            "api_key": api_key,
            "free_account_confirmed": True,
        }
        if account_id is not None:
            body["account_id"] = account_id
        return self._request_json(
            "PUT",
            f"/api/v2/ai/workspaces/{_validate_uuid(org_id, 'org_id')}/provider",
            payload=body,
            require_auth=True,
        )

    def delete_provider_settings(self, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "DELETE",
            f"/api/v2/ai/workspaces/{_validate_uuid(org_id, 'org_id')}/provider",
            require_auth=True,
        )

    def probe_provider(self, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/v2/ai/workspaces/{_validate_uuid(org_id, 'org_id')}/provider/probe",
            require_auth=True,
        )

    def list_provider_evaluations(self, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/ai/workspaces/{_validate_uuid(org_id, 'org_id')}/provider/evaluations",
            require_auth=True,
        )

    # --- Privacy preview, receipts, and release review (feature-flagged) ---

    def get_privacy_preview(self, job_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/jobs/{_validate_uuid(job_id, 'job_id')}/privacy-preview",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def get_privacy_receipt(
        self, job_id: str | UUID, receipt_id: str | UUID, org_id: str | UUID
    ) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/jobs/{_validate_uuid(job_id, 'job_id')}/privacy-receipts/{_validate_uuid(receipt_id, 'receipt_id')}",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def get_sanitized_receipt(self, receipt_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/privacy/receipts/{_validate_uuid(receipt_id, 'receipt_id')}",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def get_release_review(self, job_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/jobs/{_validate_uuid(job_id, 'job_id')}/release-review",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def revoke_release_review(self, job_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/v2/jobs/{_validate_uuid(job_id, 'job_id')}/release-review/revoke",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    # --- Federation staging lifecycle (MORPHY_FEDERATION_STAGING=1) ---

    def prepare_federation(self, org_id: str | UUID, plan: dict[str, Any]) -> dict[str, Any]:
        return self._request_json(
            "POST",
            "/api/v2/federation/preparations",
            payload={"org_id": _validate_uuid(org_id, "org_id"), "plan": plan},
            require_auth=True,
        )

    def get_federation_preparation(self, approval_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/federation/preparations/{_validate_uuid(approval_id, 'approval_id')}",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def approve_federation(
        self, approval_id: str | UUID, org_id: str | UUID, *, confirm: bool
    ) -> dict[str, Any]:
        if confirm is not True:
            raise ValueError("Explicit confirm=True is required to approve a federation plan.")
        return self._request_json(
            "POST",
            f"/api/v2/federation/preparations/{_validate_uuid(approval_id, 'approval_id')}/approve",
            payload={"org_id": _validate_uuid(org_id, "org_id"), "confirm": True},
            require_auth=True,
        )

    def submit_federation(
        self, approval_id: str | UUID, org_id: str | UUID, *, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        key = _validate_idempotency_key(idempotency_key or f"morphy-fed-{uuid4().hex}")
        return self._request_json(
            "POST",
            f"/api/v2/federation/preparations/{_validate_uuid(approval_id, 'approval_id')}/submit",
            payload={"org_id": _validate_uuid(org_id, "org_id")},
            headers={"Idempotency-Key": key},
            require_auth=True,
        )

    def get_federation_job(self, job_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/federation/jobs/{_validate_uuid(job_id, 'job_id')}",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def cancel_federation_job(self, job_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/v2/federation/jobs/{_validate_uuid(job_id, 'job_id')}/cancel",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    def get_federation_results(self, job_id: str | UUID, org_id: str | UUID) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/v2/federation/jobs/{_validate_uuid(job_id, 'job_id')}/results",
            params={"org_id": _validate_uuid(org_id, "org_id")},
            require_auth=True,
        )

    # --- MCP discovery & policy validation (staging) ---

    def validate_mcp_query(self, org_id: str | UUID, database_id: str | UUID, sql: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            "/api/v2/mcp/validate-query",
            payload={
                "org_id": _validate_uuid(org_id, "org_id"),
                "database_id": _validate_uuid(database_id, "database_id"),
                "sql": sql,
            },
            require_auth=True,
        )
