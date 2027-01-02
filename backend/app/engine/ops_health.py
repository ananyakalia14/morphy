"""Operational health, readiness, liveness, redacted logging, and metrics hooks.

Never exposes tenant IDs, secrets, connection strings, SQL text, or raw error
messages through health endpoints, Prometheus metrics, or structured access logs.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

router = APIRouter(tags=["Operations"])
_access_log = logging.getLogger("morphy.http")
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class _MetricsStore:
    """Process-local low-cardinality request counters (no tenant or secret labels)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._requests_total: dict[tuple[str, str, int], int] = {}
        self._duration_ms_sum = 0.0
        self._duration_count = 0

    def record(self, method: str, route_template: str, status_code: int, duration_ms: float) -> None:
        key = (method.upper(), route_template, int(status_code))
        with self._lock:
            self._requests_total[key] = self._requests_total.get(key, 0) + 1
            self._duration_ms_sum += max(0.0, float(duration_ms))
            self._duration_count += 1

    def render_prometheus(self) -> str:
        with self._lock:
            items = sorted(self._requests_total.items())
            dur_sum = self._duration_ms_sum
            dur_cnt = self._duration_count
            uptime = max(0.0, time.time() - self._started_at)
        lines = [
            "# HELP morphy_process_uptime_seconds Process uptime in seconds.",
            "# TYPE morphy_process_uptime_seconds gauge",
            f"morphy_process_uptime_seconds {uptime:.3f}",
            "# HELP morphy_http_requests_total Total HTTP requests by method, route template, and status.",
            "# TYPE morphy_http_requests_total counter",
        ]
        for (method, route, status), count in items:
            safe_route = route.replace("\\", "").replace('"', "")
            lines.append(
                f'morphy_http_requests_total{{method="{method}",route="{safe_route}",status="{status}"}} {count}'
            )
        lines.extend(
            [
                "# HELP morphy_http_request_duration_ms_sum Cumulative HTTP request duration in ms.",
                "# TYPE morphy_http_request_duration_ms_sum counter",
                f"morphy_http_request_duration_ms_sum {dur_sum:.3f}",
                "# HELP morphy_http_request_duration_ms_count Number of timed HTTP requests.",
                "# TYPE morphy_http_request_duration_ms_count counter",
                f"morphy_http_request_duration_ms_count {dur_cnt}",
            ]
        )
        return "\n".join(lines) + "\n"


METRICS = _MetricsStore()


def _route_template(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path.startswith("/"):
        return path
    return "unmatched"


class RedactedAccessLogMiddleware(BaseHTTPMiddleware):
    """Emit structured JSON access logs without auth tokens, bodies, or query params."""

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        req_id = uuid4().hex[:16]
        started = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-Id"] = req_id
            return response
        finally:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            route = _route_template(request)
            METRICS.record(request.method, route, status_code, elapsed_ms)
            record = {
                "event": "http_request",
                "request_id": req_id,
                "method": request.method,
                "route": route,
                "status": status_code,
                "duration_ms": elapsed_ms,
            }
            _access_log.info(json.dumps(record, separators=(",", ":")))


def _feature_flags_summary() -> dict[str, bool]:
    names = (
        "MORPHY_INFERENCE_ENABLED",
        "MORPHY_JOBS_ENABLED",
        "MORPHY_RESULTS_ENABLED",
        "MORPHY_FEDERATION_STAGING",
        "MORPHY_PROVIDER_CONFIG_STAGING",
        "MORPHY_PROVIDER_EVALUATION_STAGING",
        "MORPHY_RESULT_PREVIEW_STAGING",
        "MORPHY_RELEASE_REVIEW_STAGING",
        "MORPHY_RELEASE_ATTESTATION_STAGING",
        "MORPHY_RELEASE_DRY_RUN_STAGING",
        "MORPHY_PRIVACY_RECEIPTS_STAGING",
        "MORPHY_CLICKHOUSE_STAGING",
        "MORPHY_MONGODB_STAGING",
        "MORPHY_MCP_REMOTE_ENABLED",
        "MORPHY_ALLOW_PAID_INFERENCE",
    )
    return {name: os.getenv(name) == "1" for name in names}


def _env_readiness() -> tuple[bool, list[str]]:
    required = (
        "MORPHY_SUPABASE_URL",
        "MORPHY_SUPABASE_PUBLIC_KEY",
        "MORPHY_CONTROL_DSN",
        "MORPHY_ENCRYPTION_KEY",
        "MORPHY_TARGET_HOSTS",
    )
    missing = [name for name in required if not os.getenv(name)]
    return (len(missing) == 0, missing)


@router.get("/api/health/live")
def liveness(response: Response) -> dict[str, Any]:
    response.headers.update(_HEADERS)
    return {"status": "alive", "service": "morphy-engine"}


@router.get("/api/health/ready")
def readiness(response: Response) -> dict[str, Any]:
    response.headers.update(_HEADERS)
    env_ok, missing = _env_readiness()
    flags = _feature_flags_summary()
    body: dict[str, Any] = {
        "status": "ready" if env_ok else "degraded_sample_only",
        "control_plane_configured": env_ok,
        "missing_env_keys": missing,
        "redis_configured": bool(os.getenv("MORPHY_REDIS_URL")),
        "result_root_configured": bool(os.getenv("MORPHY_RESULT_ROOT")),
        "result_key_configured": bool(os.getenv("MORPHY_RESULT_KEY")),
        "serverless_vercel": bool(os.getenv("VERCEL")),
        "flags": flags,
    }
    if not env_ok:
        response.status_code = 503
    return body


@router.get("/api/metrics")
def metrics(response: Response) -> Response:
    if os.getenv("MORPHY_METRICS_ENABLED") != "1":
        return Response(
            content=json.dumps({"detail": "Metrics endpoint disabled."}),
            status_code=503,
            media_type="application/json",
            headers=_HEADERS,
        )
    return Response(
        content=METRICS.render_prometheus(),
        status_code=200,
        media_type="text/plain; version=0.0.4; charset=utf-8",
        headers=_HEADERS,
    )
