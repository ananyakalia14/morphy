"""End-to-end stdio subprocess interoperability tests for MORPHY local MCP alpha (PR #88).

Launches the REAL `python -m app.mcp_server` subprocess over stdio using the official
MCP Python SDK 2.x client, talking over loopback TCP to the synthetic fixture engine.
Zero real DBs, zero real tokens, zero paid AI providers.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import pytest

pytest.importorskip("mcp")

from mcp import Client, StdioServerParameters

from tests.fixtures.mcp_synthetic_engine import (
    AUTHORIZED_SOURCE_ID,
    DENIED_SOURCE_ID,
    EXPIRED_TOKEN,
    OVERSIZED_SOURCE_ID,
    VALID_TOKEN,
    start_fixture_server,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _extract_payload(result):
    if getattr(result, "structured_content", None) is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


def _stdio_params(port: int, *, token: str, source_ids: str, enabled: str = "1", url: str | None = None, vercel: str = ""):
    env = {
        **os.environ,
        "MORPHY_MCP_LOCAL_ENABLED": enabled,
        "MORPHY_MCP_ENGINE_URL": url or f"http://127.0.0.1:{port}",
        "MORPHY_MCP_SOURCE_IDS": source_ids,
        "MORPHY_MCP_USER_TOKEN": token,
    }
    if vercel:
        env["VERCEL"] = vercel
    else:
        env.pop("VERCEL", None)
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_server"],
        cwd=str(BACKEND_DIR),
        env=env,
    )


def test_stdio_mcp_discovery_schema_draft_and_denials():
    server, requests_log, _ = start_fixture_server()
    port = server.server_address[1]
    allowlist = f"{AUTHORIZED_SOURCE_ID},{DENIED_SOURCE_ID},{OVERSIZED_SOURCE_ID}"
    unlisted_id = str(uuid4())

    async def scenario():
        # 1) Valid user token: discovery, schema retrieval, SQL draft, denials, validation.
        async with Client(_stdio_params(port, token=VALID_TOKEN, source_ids=allowlist)) as client:
            listing = await client.list_tools()
            tool_names = {t.name for t in listing.tools}
            assert tool_names == {"get_schema", "generate_query"}

            # Authorized get_schema strips extra internal fields.
            schema_res = await client.call_tool("get_schema", {"source_id": AUTHORIZED_SOURCE_ID})
            assert not schema_res.is_error
            schema_data = _extract_payload(schema_res)
            assert schema_data["dialect"] == "postgres"
            assert "orders" in schema_data["tables"]
            assert "internal_policy_secret" not in json.dumps(schema_data)

            # Authorized generate_query returns draft-only SQL and strips internal fields.
            gen_res = await client.call_tool(
                "generate_query",
                {"source_id": AUTHORIZED_SOURCE_ID, "question": "total amount by region"},
            )
            assert not gen_res.is_error
            gen_data = _extract_payload(gen_res)
            assert gen_data["requires_execution"] is True
            assert "SELECT" in gen_data["sql"]
            assert "SHOULD_NOT_BE_FORWARDED" not in json.dumps(gen_data)

            # Backend 403 unauthorized data source -> redacted error (no secret marker).
            denied_res = await client.call_tool("get_schema", {"source_id": DENIED_SOURCE_ID})
            assert denied_res.is_error
            assert "FORBIDDEN_SECRET_MARKER" not in json.dumps([c.text for c in denied_res.content])

            # Non-allowlisted source UUID -> rejected locally without HTTP call.
            before_calls = len(requests_log)
            unlisted_res = await client.call_tool("get_schema", {"source_id": unlisted_id})
            assert unlisted_res.is_error
            assert len(requests_log) == before_calls

            # Oversized >2 MiB response rejected cleanly.
            big_res = await client.call_tool("get_schema", {"source_id": OVERSIZED_SOURCE_ID})
            assert big_res.is_error

            # Input validation: empty question, >2000 chars, invalid UUID.
            for tool, args in (
                ("generate_query", {"source_id": AUTHORIZED_SOURCE_ID, "question": "   "}),
                ("generate_query", {"source_id": AUTHORIZED_SOURCE_ID, "question": "x" * 2001}),
                ("get_schema", {"source_id": "not-a-uuid"}),
            ):
                bad = await client.call_tool(tool, args)
                assert bad.is_error

        # 2) Expired / invalid bearer token -> backend 401 redacted cleanly.
        async with Client(_stdio_params(port, token=EXPIRED_TOKEN, source_ids=allowlist)) as client:
            res_401 = await client.call_tool("get_schema", {"source_id": AUTHORIZED_SOURCE_ID})
            assert res_401.is_error
            err_text = json.dumps([c.text for c in res_401.content])
            assert EXPIRED_TOKEN not in err_text
            assert "TOKEN_EXPIRED_SECRET_MARKER" not in err_text

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"enabled": "0", "url": None, "vercel": ""},
        {"enabled": "1", "url": None, "vercel": "1"},
        {"enabled": "1", "url": "https://api.example.com", "vercel": ""},
    ],
)
def test_stdio_mcp_refuses_unsafe_startup(kwargs):
    import subprocess

    params = _stdio_params(
        8000,
        token=VALID_TOKEN,
        source_ids=AUTHORIZED_SOURCE_ID,
        enabled=kwargs["enabled"],
        url=kwargs["url"],
        vercel=kwargs["vercel"],
    )
    proc = subprocess.run(
        [params.command, *params.args],
        cwd=params.cwd,
        env=params.env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode != 0
    assert VALID_TOKEN not in proc.stdout and VALID_TOKEN not in proc.stderr
