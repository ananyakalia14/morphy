# MORPHY MCP Client Setup (Stdio Local Alpha & Streamable HTTP Remote)

> [!IMPORTANT]
> MORPHY MCP exposes governed metadata, draft SQL, validation, withheld-only
> privacy previews, lineage provenance, and gated preparation/submission tools.
> It **never** connects directly to customer databases, **never** allows
> self-approval, and keeps `execute_query`, `get_results`, and `export_results`
> fail-closed by default pending remote authorization contracts.

## Verification Status (Honest Summary)

| Client / Transport | Status | Notes |
| --- | --- | --- |
| **Python MCP SDK `2.x` (`stdio` subprocess)** | **TESTED** | Verified end-to-end via `backend/tests/test_mcp_interop.py` against `backend/tests/fixtures/mcp_synthetic_engine.py`. |
| **Streamable HTTP router (`/api/v2/mcp-remote`)** | **TESTED** | Verified via `backend/tests/test_mcp_http.py` (503 default-off, 401 auth, 403 Origin, 413 payload, SSE/JSON, session hijack, fail-closed disabled tools). |
| **MCP Inspector CLI (`--config`)** | **TESTED (PR #90 baseline)** | Tested over stdio with `get_schema` and `generate_query`. |
| **Claude Desktop** | **NOT TESTED (GUI)** | Config template below; not installed/automated in this environment. |
| **Claude Code** | **NOT TESTED (Live session)** | CLI command template below; live prompt execution skipped to avoid external model billing. |
| **Cursor** | **NOT TESTED (GUI)** | Config template below; not installed/automated in this environment. |
| **VS Code** | **NOT TESTED (GUI)** | `.vscode/mcp.json` template below; interactive launch not automated in headless CLI. |

---

## Security Rules

- `MORPHY_MCP_ENGINE_URL` must be a **loopback origin** (`http://127.0.0.1:<port>`, `http://localhost:<port>`, or `http://[::1]:<port>`). Remote URLs, embedded credentials, paths, queries, and fragments are rejected.
- `MORPHY_MCP_SOURCE_IDS` is an operator-configured comma-separated allowlist of approved UUIDs. Both this allowlist and backend permissions apply.
- Every feature flag defaults **off** and accepts only `""`, `"0"`, or `"1"` (malformed values fail closed). All modes refuse to start when `VERCEL` is set.
- Never commit bearer tokens in client config files.
- An MCP host may send returned schema/drafts to its own AI provider. Test with synthetic data only.

## Installation

From `backend/`:

```bash
python -m pip install -r requirements-mcp.txt
```

Requires official MCP Python SDK **2.x** (`mcp>=2,<3`).

## Environment Variables (Stdio & Feature Gates)

| Variable | Default | Scope / Purpose |
| --- | --- | --- |
| `MORPHY_MCP_LOCAL_ENABLED` | off | Must be `1` for stdio `python -m app.mcp_server` (`get_schema`, `generate_query`). |
| `MORPHY_MCP_ENGINE_URL` | `http://127.0.0.1:8000` | Loopback MORPHY engine origin. |
| `MORPHY_MCP_SOURCE_IDS` | required | Comma-separated approved source UUIDs (1–100). |
| `MORPHY_MCP_USER_TOKEN` | required (stdio) | Temporary ordinary user access token (never stored in remote HTTP mode). |
| `MORPHY_MCP_DISCOVERY_ENABLED` | off | Enables `list_workspaces`, `list_data_sources`, `search_schema`, `get_data_lineage` with `MORPHY_MCP_DISCOVERY_SOURCES=org/source,...`. |
| `MORPHY_MCP_VALIDATION_ENABLED` | off | Enables `validate_query` with `MORPHY_MCP_VALIDATION_SOURCES=org/source,...`. |
| `MORPHY_MCP_RESULT_TOOLS_ENABLED` | off | Enables `get_job_status`, `get_privacy_preview`, `get_privacy_receipt`, `get_results` (withheld-only), `get_data_lineage` with `MORPHY_MCP_RESULT_JOBS=org/source/job,...`. |
| `MORPHY_MCP_FEDERATION_ENABLED` | off | Enables `prepare_federation` (never exposes approve!) with `MORPHY_MCP_FEDERATION_SOURCES=org/source,...`. |
| `MORPHY_MCP_JOB_SUBMIT_ENABLED` | off | Enables `submit_job` (requires `idempotency_key` + `human_approval_id`) with `MORPHY_MCP_JOB_SOURCES` or `MORPHY_MCP_FEDERATION_SOURCES`. |
| `MORPHY_MCP_EXECUTION_ENABLED` | off | Enables `execute_query` only with verified backend human approval (`MORPHY_MCP_EXECUTION_SOURCES`). Blocked by default over remote HTTP. |
| `MORPHY_MCP_EXPORT_ENABLED` | off | Enables `export_results` metadata handle only when backend confirms remote authorization + human approval (`MORPHY_MCP_EXPORT_JOBS`). Never returns raw bytes. |
| `MORPHY_MCP_REMOTE_ENABLED` | off | Enables Streamable HTTP router `/api/v2/mcp-remote` (blocked on Vercel). |
| `MORPHY_MCP_REMOTE_ALLOWED_ORIGINS` | empty (deny all `Origin`) | Comma-separated exact allowed browser origins (no `*` wildcards). |

## Quick Synthetic Fixture (Zero DB / Zero Credentials)

```bash
python tests/fixtures/mcp_synthetic_engine.py --port 8000
```

---

## Streamable HTTP Remote Config (`/api/v2/mcp-remote`)

Streamable HTTP is default-off behind `MORPHY_MCP_REMOTE_ENABLED=1` and requires:
- `Authorization: Bearer <token>` on every request (tokens are never persisted in sessions or logged)
- Strict `Origin` validation (absent allowed for CLI/non-browser clients; browser `Origin` must match `MORPHY_MCP_REMOTE_ALLOWED_ORIGINS`)
- `MCP-Protocol-Version` negotiation (`2025-11-25`, `2025-06-18`, `2025-03-26`)
- `Mcp-Session-Id` bound per actor token HMAC digest and origin (`DELETE /api/v2/mcp-remote/session` terminates)
- Request body bound `<= 64 KB`
- `execute_query`, `get_results`, and `export_results` exposed as disabled/fail-closed stubs pending remote authorization sign-off.

Endpoints:
- `GET /api/v2/mcp-remote/health` — authenticated capability discovery & tool readiness catalog
- `POST /api/v2/mcp-remote` and `POST /api/v2/mcp-remote/message` — JSON-RPC 2.0 (`application/json` or `text/event-stream` SSE via `Accept`)
- `DELETE /api/v2/mcp-remote/session` — delete caller-bound session (`204`)

Example remote HTTP client entry (where supported by your MCP client):

```json
{
  "mcpServers": {
    "morphy-remote": {
      "type": "http",
      "url": "http://127.0.0.1:8000/api/v2/mcp-remote/message",
      "headers": {
        "Authorization": "Bearer ${MORPHY_MCP_USER_TOKEN}",
        "MCP-Protocol-Version": "2025-06-18"
      }
    }
  }
}
```

---

## 1. MCP Inspector (CLI & UI)

```bash
npx -y @modelcontextprotocol/inspector --cli \
  -e MORPHY_MCP_LOCAL_ENABLED=1 \
  -e MORPHY_MCP_ENGINE_URL=http://127.0.0.1:8000 \
  -e MORPHY_MCP_SOURCE_IDS=11111111-1111-4111-8111-111111111111 \
  -e MORPHY_MCP_USER_TOKEN="$MORPHY_MCP_USER_TOKEN" \
  --cwd /absolute/path/to/backend \
  --method tools/list \
  -- python -m app.mcp_server
```

## 2. Claude Desktop (`claude_desktop_config.json`) — *not GUI-tested*

> Windows: `%APPDATA%\Claude\claude_desktop_config.json`
> macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`

```json
{
  "mcpServers": {
    "morphy": {
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "/absolute/path/to/backend",
      "env": {
        "MORPHY_MCP_LOCAL_ENABLED": "1",
        "MORPHY_MCP_ENGINE_URL": "http://127.0.0.1:8000",
        "MORPHY_MCP_SOURCE_IDS": "11111111-1111-4111-8111-111111111111",
        "MORPHY_MCP_USER_TOKEN": "${MORPHY_MCP_USER_TOKEN}"
      }
    }
  }
}
```

## 3. Claude Code (`.mcp.json` or CLI) — *not live-tested*

```bash
# Stdio local alpha
claude mcp add --transport stdio morphy \
  -e MORPHY_MCP_LOCAL_ENABLED=1 \
  -e MORPHY_MCP_ENGINE_URL=http://127.0.0.1:8000 \
  -e MORPHY_MCP_SOURCE_IDS=11111111-1111-4111-8111-111111111111 \
  -e MORPHY_MCP_USER_TOKEN="$MORPHY_MCP_USER_TOKEN" \
  -- python -m app.mcp_server

# Streamable HTTP remote (when MORPHY_MCP_REMOTE_ENABLED=1)
claude mcp add --transport http morphy-remote \
  http://127.0.0.1:8000/api/v2/mcp-remote/message \
  --header "Authorization: Bearer $MORPHY_MCP_USER_TOKEN" \
  --header "MCP-Protocol-Version: 2025-06-18"
```

## 4. Cursor (`.cursor/mcp.json`) — *not GUI-tested*

```json
{
  "mcpServers": {
    "morphy": {
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "/absolute/path/to/backend",
      "env": {
        "MORPHY_MCP_LOCAL_ENABLED": "1",
        "MORPHY_MCP_ENGINE_URL": "http://127.0.0.1:8000",
        "MORPHY_MCP_SOURCE_IDS": "11111111-1111-4111-8111-111111111111",
        "MORPHY_MCP_USER_TOKEN": "${env:MORPHY_MCP_USER_TOKEN}"
      }
    }
  }
}
```

## 5. VS Code (`.vscode/mcp.json`) — *not GUI-tested*

```json
{
  "servers": {
    "morphy": {
      "type": "stdio",
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "${workspaceFolder}/backend",
      "env": {
        "MORPHY_MCP_LOCAL_ENABLED": "1",
        "MORPHY_MCP_ENGINE_URL": "http://127.0.0.1:8000",
        "MORPHY_MCP_SOURCE_IDS": "11111111-1111-4111-8111-111111111111",
        "MORPHY_MCP_USER_TOKEN": "${input:morphyUserToken}"
      }
    },
    "morphy-remote": {
      "type": "http",
      "url": "http://127.0.0.1:8000/api/v2/mcp-remote/message",
      "headers": {
        "Authorization": "Bearer ${input:morphyUserToken}",
        "MCP-Protocol-Version": "2025-06-18"
      }
    }
  },
  "inputs": [
    {
      "id": "morphyUserToken",
      "type": "promptString",
      "description": "Temporary ordinary MORPHY user access token (never commit)",
      "password": true
    }
  ]
}
```

## Troubleshooting

- **`Local MCP configuration unavailable.`**: Check `MORPHY_MCP_LOCAL_ENABLED=1`, non-empty ASCII token, valid non-nil UUIDs with no trailing commas, and feature flags equal to `0` or `1` only.
- **`Configure a loopback MORPHY engine origin.`**: Ensure `MORPHY_MCP_ENGINE_URL` uses `http://` or `https://` with `localhost`, `127.0.0.1`, or `::1` and no path/query/userinfo.
- **`403 Untrusted Origin header.` (Streamable HTTP)**: Browser requests require an exact origin match in `MORPHY_MCP_REMOTE_ALLOWED_ORIGINS` (wildcards rejected).
- **`export_disabled_pending_remote_authorization`**: Expected until the backend implements signed-off remote export authorization and human approval verification.
