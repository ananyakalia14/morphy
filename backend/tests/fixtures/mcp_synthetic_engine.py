"""Reusable zero-DB, zero-credential synthetic loopback MORPHY engine for MCP testing.

Run standalone for MCP Inspector / Claude / Cursor / VS Code interoperability tests:
    python tests/fixtures/mcp_synthetic_engine.py --port 8000

Deterministic fixture identifiers (synthetic only — never real credentials):
  - Valid token:         synthetic-valid-user-token
  - Expired/bad token:   synthetic-expired-token   (returns 401)
  - Authorized source:   11111111-1111-4111-8111-111111111111
  - Denied source (403): 22222222-2222-4222-8222-222222222222
  - Oversized source:    33333333-3333-4333-8333-333333333333 (>2 MiB body)
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading
from typing import Any

VALID_TOKEN = "synthetic-valid-user-token"
EXPIRED_TOKEN = "synthetic-expired-token"
AUTHORIZED_SOURCE_ID = "11111111-1111-4111-8111-111111111111"
DENIED_SOURCE_ID = "22222222-2222-4222-8222-222222222222"
OVERSIZED_SOURCE_ID = "33333333-3333-4333-8333-333333333333"

_SCHEMA_RE = re.compile(r"^/api/engine/databases/([^/]+)/schema$")
_GENERATE_RE = re.compile(r"^/api/engine/databases/([^/]+)/generate$")


def make_handler(requests_log: list[dict[str, Any]] | None = None):
    class SyntheticMorphyHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return  # Keep test output clean and never log Authorization headers.

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if auth == f"Bearer {VALID_TOKEN}":
                return True
            if auth == f"Bearer {EXPIRED_TOKEN}":
                self._send_json(401, {"detail": "TOKEN_EXPIRED_SECRET_MARKER"})
            else:
                self._send_json(401, {"detail": "UNAUTHORIZED_SECRET_MARKER"})
            return False

        def do_GET(self) -> None:
            if requests_log is not None:
                requests_log.append({"method": "GET", "path": self.path})
            if self.path == "/api/health":
                self._send_json(200, {"status": "ready", "service": "synthetic-mcp-fixture"})
                return
            match = _SCHEMA_RE.fullmatch(self.path)
            if not match:
                self._send_json(404, {"detail": "Not found"})
                return
            if not self._check_auth():
                return
            source_id = match.group(1)
            if source_id == DENIED_SOURCE_ID:
                self._send_json(403, {"detail": "FORBIDDEN_SECRET_MARKER"})
                return
            if source_id == OVERSIZED_SOURCE_ID:
                self._send_json(
                    200,
                    {
                        "dialect": "sqlite",
                        "tables": {"records": {"note": "text"}},
                        "pad": "x" * 2_100_000,
                    },
                )
                return
            if source_id != AUTHORIZED_SOURCE_ID:
                self._send_json(404, {"detail": "DATABASE_NOT_FOUND_SECRET_MARKER"})
                return
            self._send_json(
                200,
                {
                    "dialect": "postgres",
                    "tables": {
                        "orders": {"id": "bigint", "region": "text", "amount": "numeric"},
                        "customers": {"id": "bigint", "name": "text"},
                    },
                    "internal_policy_secret": "SHOULD_NOT_BE_FORWARDED",
                },
            )

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            body_raw = self.rfile.read(min(length, 65536)) if length > 0 else b"{}"
            if requests_log is not None:
                requests_log.append({"method": "POST", "path": self.path})
            match = _GENERATE_RE.fullmatch(self.path)
            if not match:
                self._send_json(404, {"detail": "Not found"})
                return
            if not self._check_auth():
                return
            source_id = match.group(1)
            if source_id == DENIED_SOURCE_ID:
                self._send_json(403, {"detail": "FORBIDDEN_SECRET_MARKER"})
                return
            if source_id != AUTHORIZED_SOURCE_ID:
                self._send_json(404, {"detail": "DATABASE_NOT_FOUND_SECRET_MARKER"})
                return
            try:
                body = json.loads(body_raw.decode("utf-8"))
                question = body.get("question", "")
                if not isinstance(question, str) or not question.strip():
                    raise ValueError
            except ValueError:
                self._send_json(422, {"detail": "INVALID_QUESTION_SECRET_MARKER"})
                return
            self._send_json(
                200,
                {
                    "sql": "SELECT region, SUM(amount) AS total_amount FROM orders GROUP BY region",
                    "requires_execution": True,
                    "internal_prompt_secret": "SHOULD_NOT_BE_FORWARDED",
                    "provider": "synthetic-fixture",
                },
            )

    return SyntheticMorphyHandler


def start_fixture_server(
    host: str = "127.0.0.1", port: int = 0
) -> tuple[ThreadingHTTPServer, list[dict[str, Any]], threading.Thread]:
    requests_log: list[dict[str, Any]] = []
    server = ThreadingHTTPServer((host, port), make_handler(requests_log))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, requests_log, thread


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    server, _, _ = start_fixture_server(args.host, args.port)
    actual_port = server.server_address[1]
    print(f"Synthetic MORPHY MCP fixture listening on http://{args.host}:{actual_port}")
    print(f"  Authorized source: {AUTHORIZED_SOURCE_ID}")
    print(f"  Denied source:     {DENIED_SOURCE_ID}")
    print(f"  Valid token:       {VALID_TOKEN}")
    print("Press Ctrl+C to stop.")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
