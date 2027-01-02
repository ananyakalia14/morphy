# MORPHY MCP Tool Readiness Matrix

- **Updated:** 2027-01-02 (`engine/release-candidate-integration`)
- **Transports:**
  - Local **`stdio`** (`backend/app/mcp_server.py`) — tested end-to-end with pinned MCP SDK `2.x` subprocess (`test_mcp_interop.py`: **4/4 passed**).
  - Remote **Streamable HTTP** (`backend/app/mcp_http.py`, prefix `/api/v2/mcp-remote`) — default-off (`MORPHY_MCP_REMOTE_ENABLED=0`), tested via FastAPI (`test_mcp_http.py`: **4/4 passed**). Never connects directly to customer databases.
- **Self-approval prohibition:** No `approve_*` tool is exposed over stdio or Streamable HTTP; all `approve*` calls are rejected with `self_approval_forbidden`.

## 1. All 15 Governed MCP Tools

| Tool | Env Flag | Default | Human Approval Required | Raw Rows / Bytes Exposed | Remote HTTP Status |
| --- | --- | --- | --- | --- | --- |
| `get_schema` | `MORPHY_MCP_LOCAL_ENABLED` + `MORPHY_MCP_SOURCE_IDS` | Enabled (allowlist) | No | No (metadata only) | Available when remote enabled |
| `generate_query` | `MORPHY_MCP_LOCAL_ENABLED` + `MORPHY_MCP_SOURCE_IDS` | Enabled (allowlist) | No (draft only) | No | Available when remote enabled |
| `list_workspaces` | `MORPHY_MCP_DISCOVERY_ENABLED` | OFF | No | No (UUIDs only) | Available when gated |
| `list_data_sources` | `MORPHY_MCP_DISCOVERY_ENABLED` | OFF | No | No (UUIDs & dialects only) | Available when gated |
| `search_schema` | `MORPHY_MCP_DISCOVERY_ENABLED` | OFF | No | No (table/col/type triples) | Available when gated |
| `validate_query` | `MORPHY_MCP_VALIDATION_ENABLED` | OFF | No (policy check only) | No | Available when gated |
| `get_job_status` | `MORPHY_MCP_RESULT_TOOLS_ENABLED` | OFF | No (allowlisted triple) | No (state & cancel flag) | Available when gated |
| `get_privacy_preview` | `MORPHY_MCP_RESULT_TOOLS_ENABLED` | OFF | No (withheld-only) | No (canonical withheld bytes) | Available when gated |
| `get_privacy_receipt` | `MORPHY_MCP_RESULT_TOOLS_ENABLED` | OFF | No | No (metadata only) | Available when gated |
| `get_data_lineage` | `MORPHY_MCP_RESULT_TOOLS_ENABLED` or `DISCOVERY` | OFF | No | No (column provenance only) | Available when gated |
| `prepare_federation` | `MORPHY_MCP_FEDERATION_ENABLED` | OFF | Always returns `requires_human_approval=True` | No | Available when gated |
| `submit_job` | `MORPHY_MCP_JOB_SUBMIT_ENABLED` | OFF | **Yes** (`human_approval_id` + `idempotency_key`) | No | Gated / fails closed without backend approval |
| `execute_query` | `MORPHY_MCP_EXECUTION_ENABLED` | OFF | **Yes** (`human_approval_id`) | No | **Disabled** (`execution_disabled_pending_remote_authorization`) |
| `get_results` | `MORPHY_MCP_RESULT_TOOLS_ENABLED` | OFF | **Yes** (raw rows blocked) | **No** (withheld-only metadata) | **Disabled** (`results_disabled_pending_remote_authorization`) |
| `export_results` | `MORPHY_MCP_EXPORT_ENABLED` | OFF | **Yes** (remote auth incomplete) | **No** (metadata handle max) | **Disabled** (`export_disabled_pending_remote_authorization`) |

## 2. Client Compatibility Status (Honest Reporting)

| Client | Configuration Template | Actual Verification Status |
| --- | --- | --- |
| **MCP Python SDK 2.x (`stdio`)** | `python -m app.mcp_server` | **Verified** (`test_mcp_interop.py`: 4/4 passed) |
| **Streamable HTTP (`2025-11-25` / `06-18` / `03-26`)** | `POST /api/v2/mcp-remote/message` | **Verified** (`test_mcp_http.py`: 4/4 passed) |
| **Claude Desktop** | Documented in [MCP_CLIENT_SETUP.md](MCP_CLIENT_SETUP.md) | **Untested GUI** (desktop client not installed in CI/dev host) |
| **Claude Code** | Documented in [MCP_CLIENT_SETUP.md](MCP_CLIENT_SETUP.md) | **Untested live call** (skipped to avoid external billing/config mutation) |
| **Cursor** | Documented in [MCP_CLIENT_SETUP.md](MCP_CLIENT_SETUP.md) | **Untested GUI** (desktop client not installed) |
| **VS Code** | `.vscode/mcp.json` documented in [MCP_CLIENT_SETUP.md](MCP_CLIENT_SETUP.md) | **Schema-verified; GUI untested** (headless session) |
