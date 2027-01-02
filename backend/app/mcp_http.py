"""Authenticated Streamable HTTP remote MCP router (default off).

Forwards strictly to the governed MORPHY backend via EngineClient with each
request's ordinary bearer token. Never connects directly to customer databases,
never stores user tokens across sessions, never allows self-approval, and keeps
execute_query, get_results, and export_results fail-closed by default until
remote authorization contracts are signed off.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from .mcp_server import (
    EngineClient,
    MCPUnavailable,
    _load_scoped_client,
    _valid_token,
    build_server,
    tool_readiness_catalog,
)

router = APIRouter(prefix="/api/v2/mcp-remote", tags=["Remote MCP"])

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
MAX_REQUEST_BYTES = 65_536
SESSION_TTL_SECONDS = 900
MAX_SESSIONS = 256

REMOTE_DISABLED_TOOLS: dict[str, str] = {
    "execute_query": "execution_disabled_pending_remote_authorization",
    "get_results": "results_disabled_pending_remote_authorization",
    "export_results": "export_disabled_pending_remote_authorization",
}
_REMOTE_DISABLED_SCHEMAS: dict[str, dict] = {
    "execute_query": {
        "name": "execute_query",
        "description": "DISABLED over remote HTTP pending remote authorization contract.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "org_id": {"type": "string"},
                "source_id": {"type": "string"},
                "sql": {"type": "string"},
                "human_approval_id": {"type": "string"},
            },
            "required": ["org_id", "source_id", "sql", "human_approval_id"],
        },
        "_meta": {"enabled": False, "status": "execution_disabled_pending_remote_authorization"},
    },
    "get_results": {
        "name": "get_results",
        "description": "DISABLED over remote HTTP pending remote authorization contract (no raw rows).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "org_id": {"type": "string"},
                "source_id": {"type": "string"},
                "job_id": {"type": "string"},
            },
            "required": ["org_id", "source_id", "job_id"],
        },
        "_meta": {"enabled": False, "status": "results_disabled_pending_remote_authorization"},
    },
    "export_results": {
        "name": "export_results",
        "description": "DISABLED over remote HTTP pending remote authorization contract (no raw bytes).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "org_id": {"type": "string"},
                "source_id": {"type": "string"},
                "job_id": {"type": "string"},
                "format": {"type": "string"},
                "human_approval_id": {"type": "string"},
            },
            "required": ["org_id", "source_id", "job_id", "format", "human_approval_id"],
        },
        "_meta": {"enabled": False, "status": "export_disabled_pending_remote_authorization"},
    },
}

_SECURITY_HEADERS = {
    "Cache-Control": "private, no-store",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'",
}

# Process-local random HMAC key solely to bind opaque session IDs to actor token
# digests without ever storing bearer tokens in memory.
_SESSION_HMAC_KEY = secrets.token_bytes(32)


@dataclass(frozen=True)
class _Session:
    actor_digest: str
    origin: str
    protocol_version: str
    expires_at: float


_SESSIONS: dict[str, _Session] = {}


def _enabled() -> None:
    if os.getenv("MORPHY_MCP_REMOTE_ENABLED") != "1" or os.getenv("VERCEL"):
        raise HTTPException(503, "Remote MCP is disabled.")


def _normalize_origin(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw or any(ord(c) <= 32 or ord(c) >= 127 for c in raw):
        return None
    if raw == "*":
        return None
    try:
        parsed = urlsplit(raw)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            return None
        host = parsed.hostname.lower()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = parsed.port
        default_port = 80 if parsed.scheme == "http" else 443
        if port is not None and port != default_port:
            return f"{parsed.scheme}://{host}:{port}"
        return f"{parsed.scheme}://{host}"
    except ValueError:
        return None


def _allowed_origins() -> frozenset[str]:
    raw = os.getenv("MORPHY_MCP_REMOTE_ALLOWED_ORIGINS", "")
    if not raw.strip():
        return frozenset()
    out = set()
    for part in raw.split(","):
        norm = _normalize_origin(part.strip())
        if norm is not None:
            out.add(norm)
    return frozenset(out)


def _check_origin(request: Request) -> str:
    raw = request.headers.get("origin")
    if raw is None:
        return ""
    norm = _normalize_origin(raw)
    if norm is None or norm not in _allowed_origins():
        raise HTTPException(403, "Untrusted Origin header.")
    return norm


def _actor_digest(token: str) -> str:
    return hmac.new(_SESSION_HMAC_KEY, token.encode("ascii"), hashlib.sha256).hexdigest()


def verify_bearer_token(token: str) -> bool:
    """Validate bearer token format; override/extend with live auth verifier if desired."""
    try:
        _valid_token(token)
    except ValueError:
        return False
    return True


def _extract_bearer_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid bearer token.", headers={"WWW-Authenticate": "Bearer"})
    token = auth[len("Bearer ") :]
    if not verify_bearer_token(token):
        raise HTTPException(401, "Missing or invalid bearer token.", headers={"WWW-Authenticate": "Bearer"})
    verifier = getattr(request.app.state, "mcp_http_token_verifier", None)
    if callable(verifier) and not verifier(token):
        raise HTTPException(401, "Invalid bearer token.", headers={"WWW-Authenticate": "Bearer"})
    return token


def _prune_sessions(now: float) -> None:
    expired = [sid for sid, sess in _SESSIONS.items() if sess.expires_at <= now]
    for sid in expired:
        _SESSIONS.pop(sid, None)
    while len(_SESSIONS) >= MAX_SESSIONS:
        oldest_sid = min(_SESSIONS, key=lambda s: _SESSIONS[s].expires_at)
        _SESSIONS.pop(oldest_sid, None)


def _create_session(actor_digest: str, origin: str, protocol_version: str) -> str:
    now = time.monotonic()
    _prune_sessions(now)
    sid = secrets.token_urlsafe(32)
    _SESSIONS[sid] = _Session(
        actor_digest=actor_digest,
        origin=origin,
        protocol_version=protocol_version,
        expires_at=now + SESSION_TTL_SECONDS,
    )
    return sid


def _require_session(request: Request, actor_digest: str, origin: str) -> tuple[str, _Session]:
    sid = request.headers.get("mcp-session-id", "")
    if (
        not sid
        or len(sid) > 128
        or not sid.isascii()
        or any(ord(c) <= 32 or ord(c) >= 127 for c in sid)
    ):
        raise HTTPException(400, "Missing or invalid Mcp-Session-Id.")
    now = time.monotonic()
    sess = _SESSIONS.get(sid)
    if sess is None or sess.expires_at <= now:
        _SESSIONS.pop(sid, None)
        raise HTTPException(404, "MCP session unavailable or expired.")
    if not hmac.compare_digest(sess.actor_digest, actor_digest) or not hmac.compare_digest(
        sess.origin, origin
    ):
        raise HTTPException(403, "MCP session does not match authenticated caller.")
    header_version = request.headers.get("mcp-protocol-version")
    if header_version is not None and (
        header_version not in SUPPORTED_PROTOCOL_VERSIONS
        or header_version != sess.protocol_version
    ):
        raise HTTPException(400, "Unsupported or mismatched MCP-Protocol-Version.")
    _SESSIONS[sid] = _Session(
        actor_digest=sess.actor_digest,
        origin=sess.origin,
        protocol_version=sess.protocol_version,
        expires_at=now + SESSION_TTL_SECONDS,
    )
    return sid, _SESSIONS[sid]


async def _read_bounded_json(request: Request) -> dict:
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > MAX_REQUEST_BYTES or int(cl) < 0:
                raise HTTPException(413, "Request payload exceeds 64 KB limit.")
        except ValueError:
            raise HTTPException(400, "Invalid Content-Length header.") from None
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > MAX_REQUEST_BYTES:
            raise HTTPException(413, "Request payload exceeds 64 KB limit.")
        buf.extend(chunk)
    if not buf:
        raise HTTPException(400, "Empty JSON-RPC payload.")
    def _reject_constant(_val: str) -> None:
        raise ValueError("Invalid JSON constant.")

    try:
        parsed = json.loads(buf.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HTTPException(400, "Invalid JSON-RPC payload.") from None
    if type(parsed) is not dict:
        raise HTTPException(400, "JSON-RPC batch or non-object payload rejected.")
    return parsed


def load_remote_client(token: str) -> EngineClient:
    """Build a per-request EngineClient without ever persisting static user tokens."""
    if os.getenv("MORPHY_MCP_REMOTE_ENABLED") != "1" or os.getenv("VERCEL"):
        raise MCPUnavailable("Remote MCP is disabled.")
    try:
        origin_url = os.getenv("MORPHY_MCP_ENGINE_URL", "http://127.0.0.1:8000")
        return _load_scoped_client(token, origin_url=origin_url)
    except (KeyError, ValueError, TypeError):
        raise MCPUnavailable("Remote MCP configuration unavailable.") from None


def _jsonrpc_error(req_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _jsonrpc_result(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _wants_sse(request: Request) -> bool:
    accept = request.headers.get("accept", "").lower()
    if "text/event-stream" not in accept:
        return False
    if "application/json" not in accept:
        return True
    return accept.index("text/event-stream") < accept.index("application/json")


def _format_response(request: Request, payload: dict, *, status_code: int = 200, headers: dict[str, str]):
    merged = {**_SECURITY_HEADERS, **headers}
    if _wants_sse(request):
        body = f"event: message\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode("utf-8")

        async def _stream():
            yield body

        return StreamingResponse(
            _stream(),
            status_code=status_code,
            media_type="text/event-stream; charset=utf-8",
            headers=merged,
        )
    return JSONResponse(payload, status_code=status_code, headers=merged)


def _tool_error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _serialize_tool(tool) -> dict:
    entry: dict = {
        "name": tool.name,
        "description": tool.description or "",
        "inputSchema": tool.input_schema if hasattr(tool, "input_schema") else {"type": "object"},
    }
    if getattr(tool, "title", None):
        entry["title"] = tool.title
    if getattr(tool, "annotations", None) is not None:
        entry["annotations"] = tool.annotations.model_dump(exclude_none=True)
    return entry


def _extract_call_result(call_res) -> dict:
    if getattr(call_res, "is_error", False):
        texts = [c.text for c in (call_res.content or []) if getattr(c, "type", None) == "text"]
        # Never leak backend details, tokens, or stack traces.
        msg = "MORPHY request unavailable or denied."
        if texts and texts[0] in {"export_disabled_pending_remote_authorization"}:
            msg = texts[0]
        return _tool_error(msg)
    content = []
    for item in call_res.content or []:
        if getattr(item, "type", None) == "text":
            content.append({"type": "text", "text": item.text})
    out: dict = {"content": content, "isError": False}
    structured = getattr(call_res, "structured_content", None)
    if structured is not None:
        out["structuredContent"] = structured
    return out


async def _handle_list_tools(token: str) -> list[dict]:
    engine = load_remote_client(token)
    server = build_server(engine)
    tools = await server.list_tools()
    by_name: dict[str, dict] = {}
    for tool in tools:
        if tool.name in REMOTE_DISABLED_TOOLS:
            # Always keep execute_query/get_results/export_results marked disabled
            # over remote HTTP until remote authorization contracts are signed off.
            by_name[tool.name] = dict(_REMOTE_DISABLED_SCHEMAS[tool.name])
        else:
            by_name[tool.name] = _serialize_tool(tool)
    for name, stub in _REMOTE_DISABLED_SCHEMAS.items():
        by_name.setdefault(name, dict(stub))
    return [by_name[k] for k in sorted(by_name)]


async def _handle_call_tool(token: str, params: dict) -> dict:
    name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(name, str) or not name or type(arguments) is not dict:
        return _tool_error("Invalid tool call.")
    if name in REMOTE_DISABLED_TOOLS:
        return _tool_error(REMOTE_DISABLED_TOOLS[name])
    if "approve" in name.lower():
        return _tool_error("self_approval_forbidden")
    try:
        engine = load_remote_client(token)
        server = build_server(engine)
        available = {t.name for t in await server.list_tools()}
        if name not in available:
            return _tool_error("Tool unavailable.")
        result = await server.call_tool(name, arguments)
        return _extract_call_result(result)
    except MCPUnavailable as exc:
        msg = str(exc)
        if msg == "export_disabled_pending_remote_authorization":
            return _tool_error(msg)
        return _tool_error("MORPHY request unavailable or denied.")
    except Exception:
        return _tool_error("MORPHY request unavailable or denied.")


def _validate_rpc_id(msg: dict):
    if "id" not in msg:
        return None, False
    req_id = msg["id"]
    if req_id is None or type(req_id) in (str, int):
        return req_id, True
    raise HTTPException(400, "Invalid JSON-RPC id.")


@router.get("/health")
async def remote_health(request: Request):
    _enabled()
    _check_origin(request)
    _extract_bearer_token(request)
    return JSONResponse(
        {
            "status": "ready",
            "transport": "streamable-http",
            "supported_protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "default_protocol_version": DEFAULT_PROTOCOL_VERSION,
            "session_ttl_seconds": SESSION_TTL_SECONDS,
            "max_request_bytes": MAX_REQUEST_BYTES,
            "remote_disabled_tools": sorted(REMOTE_DISABLED_TOOLS),
            "tools_readiness": tool_readiness_catalog(),
        },
        headers=_SECURITY_HEADERS,
    )


@router.delete("/session")
async def delete_session(request: Request):
    _enabled()
    origin = _check_origin(request)
    token = _extract_bearer_token(request)
    digest = _actor_digest(token)
    sid, _ = _require_session(request, digest, origin)
    _SESSIONS.pop(sid, None)
    return Response(status_code=204, headers=_SECURITY_HEADERS)


async def _handle_post(request: Request):
    _enabled()
    origin = _check_origin(request)
    token = _extract_bearer_token(request)
    digest = _actor_digest(token)
    msg = await _read_bounded_json(request)

    if msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str) or not msg["method"]:
        return JSONResponse(
            _jsonrpc_error(None, -32600, "Invalid JSON-RPC request."),
            status_code=400,
            headers=_SECURITY_HEADERS,
        )
    req_id, has_id = _validate_rpc_id(msg)
    method = msg["method"]
    params = msg.get("params", {})
    if type(params) is not dict:
        return JSONResponse(
            _jsonrpc_error(req_id, -32602, "Invalid params."),
            status_code=400,
            headers=_SECURITY_HEADERS,
        )

    if method == "initialize":
        header_version = request.headers.get("mcp-protocol-version")
        if header_version is not None and header_version not in SUPPORTED_PROTOCOL_VERSIONS:
            return JSONResponse(
                _jsonrpc_error(req_id, -32600, "Unsupported MCP-Protocol-Version."),
                status_code=400,
                headers=_SECURITY_HEADERS,
            )
        client_version = params.get("protocolVersion")
        negotiated = (
            client_version
            if isinstance(client_version, str) and client_version in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        sid = _create_session(digest, origin, negotiated)
        resp_headers = {
            "Mcp-Session-Id": sid,
            "MCP-Protocol-Version": negotiated,
        }
        return _format_response(
            request,
            _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "MORPHY", "version": "0.3.0"},
                    "instructions": (
                        "Governed remote MORPHY MCP. execute_query, get_results, and "
                        "export_results are disabled pending remote authorization sign-off."
                    ),
                },
            ),
            headers=resp_headers,
        )

    sid, sess = _require_session(request, digest, origin)
    resp_headers = {
        "Mcp-Session-Id": sid,
        "MCP-Protocol-Version": sess.protocol_version,
    }

    if method == "notifications/initialized" or (not has_id and method.startswith("notifications/")):
        return Response(status_code=202, headers={**_SECURITY_HEADERS, **resp_headers})

    if method == "ping":
        return _format_response(request, _jsonrpc_result(req_id, {}), headers=resp_headers)

    if method == "tools/list":
        try:
            tools = await _handle_list_tools(token)
        except MCPUnavailable:
            return _format_response(
                request,
                _jsonrpc_error(req_id, -32000, "Remote MCP configuration unavailable."),
                status_code=503,
                headers=resp_headers,
            )
        return _format_response(request, _jsonrpc_result(req_id, {"tools": tools}), headers=resp_headers)

    if method == "tools/call":
        result = await _handle_call_tool(token, params)
        return _format_response(request, _jsonrpc_result(req_id, result), headers=resp_headers)

    return _format_response(
        request,
        _jsonrpc_error(req_id, -32601, "Method not found."),
        status_code=404,
        headers=resp_headers,
    )


@router.post("")
async def post_root(request: Request):
    return await _handle_post(request)


@router.post("/")
async def post_slash(request: Request):
    return await _handle_post(request)


@router.post("/message")
async def post_message(request: Request):
    return await _handle_post(request)
