"""Shared HTTP client for the MORPHY engine."""

import os
import time
from typing import Any, Callable, Optional, Union
from uuid import UUID, uuid4
from urllib.parse import urlsplit
import httpx


class EngineError(Exception):
    """Error returned by the MORPHY engine with an actionable message."""

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


_STATUS_HINTS = {
    401: "Sign in again — your session may have expired.",
    403: "Access denied. Check your database permissions.",
    409: "An administrator must connect this database first.",
    413: "The input or result is too large. Narrow your query or CSV.",
    422: "Validation or generation failed. Check the SQL syntax or permitted schema.",
    502: "The database is unreachable. Check the connection and credentials.",
    503: "The engine or a required service is unavailable.",
}


class MorphyClient:
    """Thin wrapper around httpx for the MORPHY engine API."""

    def __init__(
        self,
        base_url: str,
        database: Optional[Union[UUID, str]] = None,
        token: Optional[Union[str, Callable[[], str]]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.database: Optional[UUID] = UUID(str(database)) if database else None
        self._token_source = token
        self._validate_endpoint(self.base_url)

        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=195.0,
            follow_redirects=False,
        )

    def _validate_endpoint(self, url: str) -> None:
        endpoint = urlsplit(url)
        if endpoint.username is not None or endpoint.password is not None:
            raise SystemExit(
                "Engine URL must not include embedded credentials (userinfo)."
            )
        if endpoint.scheme not in {"http", "https"} or not endpoint.hostname:
            raise SystemExit("Engine URL must be a valid http(s) URL.")
        if endpoint.scheme != "https" and endpoint.hostname.lower() not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise SystemExit(
                "Use HTTPS or a loopback address (localhost/127.0.0.1) for remote engines."
            )

    @staticmethod
    def _safe_url_label(url: str) -> str:
        endpoint = urlsplit(url)
        if endpoint.scheme and endpoint.netloc:
            host = endpoint.hostname or ""
            port = f":{endpoint.port}" if endpoint.port else ""
            return f"{endpoint.scheme}://{host}{port}"
        return "(invalid URL)"

    def _get_token(self) -> Optional[str]:
        if callable(self._token_source):
            try:
                return self._token_source()
            except Exception:
                return None
        if self._token_source:
            return str(self._token_source)
        return os.getenv("MORPHY_ACCESS_TOKEN")

    def set_token_source(self, source: Union[str, Callable[[], str], None]) -> None:
        self._token_source = source

    def set_database(self, database: Optional[Union[UUID, str]]) -> None:
        if database is None:
            self.database = None
        else:
            self.database = UUID(str(database))
        self._validate_endpoint(self.base_url)

    @property
    def prefix(self) -> str:
        return f"/api/engine/databases/{self.database}" if self.database else "/api/sample"

    @property
    def is_live(self) -> bool:
        return self.database is not None

    def close(self) -> None:
        self._http.close()

    def _build_headers(self, *, require_auth: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.database or require_auth:
            token = self._get_token()
            if not token:
                raise SystemExit(
                    "Set MORPHY_ACCESS_TOKEN or run /login to authenticate live database queries."
                )
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _raise_for_response(self, response: httpx.Response) -> None:
        try:
            detail = response.json().get("detail", response.text)
        except Exception:
            detail = response.text
        hint = _STATUS_HINTS.get(response.status_code, "")
        message = str(detail)
        if "suspended" in message.lower() or "suspension" in message.lower():
            hint = ""
        if hint and hint not in message:
            message = f"{message}\n{hint}"
        raise EngineError(response.status_code, message)

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Any] = None,
        content: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
        params: Optional[dict[str, Any]] = None,
        retryable: bool = False,
        retry_connect_only: bool = False,
        timeout: Optional[float] = None,
        require_auth: bool = False,
    ) -> Any:
        req_headers = self._build_headers(require_auth=require_auth)
        if headers:
            req_headers.update(headers)

        req_timeout = (
            timeout
            if timeout is not None
            else (195.0 if path.endswith("/generate") else 30.0 if method == "GET" else 75.0)
        )
        max_attempts = 2 if (retryable or retry_connect_only) else 1
        response = None
        for attempt in range(max_attempts):
            try:
                if method == "GET":
                    response = self._http.get(path, headers=req_headers, params=params, timeout=req_timeout)
                elif method == "POST":
                    response = self._http.post(path, json=payload, headers=req_headers, params=params, timeout=req_timeout)
                elif method == "PUT":
                    if content is not None:
                        response = self._http.put(path, content=content, headers=req_headers, params=params, timeout=req_timeout)
                    else:
                        response = self._http.put(path, json=payload, headers=req_headers, params=params, timeout=req_timeout)
                else:
                    raise ValueError(f"Unsupported method: {method}")
            except httpx.ConnectError as err:
                if attempt + 1 < max_attempts:
                    time.sleep(0.25)
                    continue
                raise EngineError(
                    503,
                    f"Cannot connect to engine at {self._safe_url_label(self.base_url)}. Service unavailable.",
                ) from err
            except httpx.TimeoutException as err:
                if retryable and not retry_connect_only and attempt + 1 < max_attempts:
                    time.sleep(0.25)
                    continue
                raise EngineError(504, "Engine request timed out.") from err
            except httpx.HTTPError as err:
                raise EngineError(500, f"HTTP communication failed: {err}") from err

            if (
                retryable
                and not retry_connect_only
                and response.status_code in {502, 503, 504}
                and attempt + 1 < max_attempts
            ):
                time.sleep(0.25)
                continue
            break

        assert response is not None
        if response.is_error:
            self._raise_for_response(response)
        return response.json()

    def _request_bytes(
        self,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        max_bytes: int = 10 * 1024 * 1024,
        timeout: float = 75.0,
    ) -> bytes:
        req_headers = self._build_headers(require_auth=True)
        try:
            response = self._http.get(path, headers=req_headers, params=params, timeout=timeout)
        except httpx.ConnectError as err:
            raise EngineError(
                503,
                f"Cannot connect to engine at {self._safe_url_label(self.base_url)}. Service unavailable.",
            ) from err
        except httpx.TimeoutException as err:
            raise EngineError(504, "Engine request timed out.") from err
        except httpx.HTTPError as err:
            raise EngineError(500, f"HTTP communication failed: {err}") from err
        if response.is_error:
            self._raise_for_response(response)
        if len(response.content) > max_bytes:
            raise EngineError(413, f"Downloaded export exceeds {max_bytes} bytes.")
        return response.content

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/api/health", retryable=True)

    def schema(self) -> dict[str, Any]:
        return self._request("GET", self.prefix + "/schema", retryable=True)

    def generate(
        self,
        question: str,
        include_clarification: bool = False,
        require_template: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"question": question}
        if self.is_live:
            if include_clarification:
                payload["include_clarification"] = True
            if require_template:
                payload["require_template"] = True
        return self._request(
            "POST",
            self.prefix + "/generate",
            payload=payload,
            retry_connect_only=True,
        )

    def query(self, sql: str) -> dict[str, Any]:
        return self._request("POST", self.prefix + "/query", payload={"sql": sql})

    def connect_database(self, uri: str) -> dict[str, Any]:
        """Save and test PostgreSQL connection URI on the active database."""
        if not self.database:
            raise EngineError(400, "Select a database first using /use-db <id>")
        return self._request(
            "PUT",
            f"/api/engine/databases/{self.database}/connection",
            payload={"uri": uri},
        )

    def import_file(
        self, file_data: Union[str, bytes], is_parquet: bool = False
    ) -> dict[str, Any]:
        """Import UTF-8 CSV or Parquet data into the active SQLite/CSV database."""
        if not self.database:
            raise EngineError(400, "Select a database first using /use-db <id>")
        raw_bytes = file_data.encode("utf-8") if isinstance(file_data, str) else file_data
        if len(raw_bytes) > 1_048_576:
            raise EngineError(413, "Choose a CSV or Parquet file up to 1 MB.")
        content_type = (
            "application/vnd.apache.parquet"
            if is_parquet
            else "text/csv; charset=utf-8"
        )
        return self._request(
            "PUT",
            f"/api/engine/databases/{self.database}/import",
            content=raw_bytes,
            headers={"Content-Type": content_type},
        )

    def import_csv(
        self, csv_data: Union[str, bytes], is_parquet: bool = False
    ) -> dict[str, Any]:
        """Backward-compatible wrapper for import_file."""
        return self.import_file(csv_data, is_parquet=is_parquet)

    def render_panel(
        self, dashboard_id: Union[UUID, str], query_id: Union[UUID, str]
    ) -> dict[str, Any]:
        """Render a saved dashboard panel under the caller's RLS policy."""
        return self._request(
            "POST",
            f"/api/engine/dashboards/{dashboard_id}/panels/{query_id}/render",
        )

    # --- V2 Async Jobs & Private Result Exports (PR #47 / PR #49) ---

    @staticmethod
    def _validate_idempotency_key(key: str) -> str:
        if (
            not (8 <= len(key) <= 128)
            or not key.isascii()
            or not all(33 <= ord(ch) <= 126 for ch in key)
        ):
            raise ValueError(
                "Idempotency-Key must be 8–128 printable non-space ASCII characters."
            )
        return key

    def submit_job(
        self,
        org_id: Union[UUID, str],
        database_id: Union[UUID, str],
        sql: str,
        *,
        idempotency_key: Optional[str] = None,
        max_result_bytes: Optional[int] = None,
    ) -> dict[str, Any]:
        """Submit an explicit read-only SQL query as a durable v2 async job."""
        key = self._validate_idempotency_key(
            idempotency_key or f"morphy-cli-{uuid4().hex}"
        )
        payload: dict[str, Any] = {
            "org_id": str(UUID(str(org_id))),
            "database_id": str(UUID(str(database_id))),
            "sql": sql,
        }
        if max_result_bytes is not None:
            payload["max_result_bytes"] = max_result_bytes
        return self._request(
            "POST",
            "/api/v2/jobs",
            payload=payload,
            headers={"Idempotency-Key": key},
            require_auth=True,
        )

    def list_jobs(
        self, org_id: Union[UUID, str], *, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """List actor-owned async jobs in the specified organization."""
        return self._request(
            "GET",
            "/api/v2/jobs",
            params={"org_id": str(UUID(str(org_id))), "limit": limit, "offset": offset},
            retryable=True,
            require_auth=True,
        )

    def get_job(self, job_id: Union[UUID, str], org_id: Union[UUID, str]) -> dict[str, Any]:
        """Fetch current status for an actor-owned async job."""
        return self._request(
            "GET",
            f"/api/v2/jobs/{UUID(str(job_id))}",
            params={"org_id": str(UUID(str(org_id)))},
            retryable=True,
            require_auth=True,
        )

    def cancel_job(self, job_id: Union[UUID, str], org_id: Union[UUID, str]) -> dict[str, Any]:
        """Request idempotent cancellation of an actor-owned async job."""
        return self._request(
            "POST",
            f"/api/v2/jobs/{UUID(str(job_id))}/cancel",
            params={"org_id": str(UUID(str(org_id)))},
            require_auth=True,
        )

    def get_job_results(
        self, job_id: Union[UUID, str], org_id: Union[UUID, str]
    ) -> dict[str, Any]:
        """Retrieve authorized JSON results for a succeeded async job."""
        return self._request(
            "GET",
            f"/api/v2/jobs/{UUID(str(job_id))}/results",
            params={"org_id": str(UUID(str(org_id)))},
            require_auth=True,
        )

    def create_export(
        self, org_id: Union[UUID, str], job_id: Union[UUID, str], fmt: str
    ) -> dict[str, Any]:
        """Create an on-demand private CSV or Parquet export handle."""
        normalized = fmt.strip().lower()
        if normalized not in {"csv", "parquet"}:
            raise ValueError("Export format must be 'csv' or 'parquet'.")
        return self._request(
            "POST",
            "/api/v2/exports",
            payload={
                "org_id": str(UUID(str(org_id))),
                "job_id": str(UUID(str(job_id))),
                "format": normalized,
            },
            require_auth=True,
        )

    def download_export(
        self, export_id: Union[UUID, str], org_id: Union[UUID, str]
    ) -> bytes:
        """Download authenticated on-demand CSV or Parquet export bytes."""
        return self._request_bytes(
            f"/api/v2/exports/{UUID(str(export_id))}/download",
            params={"org_id": str(UUID(str(org_id)))},
        )

    def poll_job(
        self,
        job_id: Union[UUID, str],
        org_id: Union[UUID, str],
        *,
        interval_s: float = 1.0,
        max_wait_s: float = 120.0,
    ) -> dict[str, Any]:
        """Poll an async job until it reaches a terminal state or max_wait_s elapses."""
        deadline = time.monotonic() + max_wait_s
        while True:
            job = self.get_job(job_id, org_id)
            if job.get("state") in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                return job
            if time.monotonic() >= deadline:
                return job
            time.sleep(interval_s)
