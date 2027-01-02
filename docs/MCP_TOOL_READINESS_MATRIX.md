# MORPHY MCP Tool Readiness Matrix

- **Updated:** 2027-01-02 (`engine/rc-final-gates` off `engine/release-candidate-integration` @ `ecf6c62`)
- **Backend human-approval contracts:** Implemented in `backend/app/engine/mcp_approvals.py` + `migrations/033_mcp_human_approvals.sql` (default-off `MORPHY_MCP_APPROVALS_STAGING=0`, `MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED=0`, blocked on Vercel, strict `approver_id <> proposer_id` in both API and PostgreSQL `CHECK`, zero raw SQL stored, `withheld_only=True` for result retrieval, `bytes_exposed=False` for exports; verified by `test_mcp_approvals.py`).
- **Transports:**
  - Local **`stdio`** (`backend/app/mcp_server.py`) — verified with pinned MCP SDK `2.x` in CI `backend` job on `ecf6c62` (local host Python currently has `mcp==1.23.3`, so `test_mcp_interop.py` / 6 `mcp>=2` tests require `mcp>=2,<3`).
  - Remote **Streamable HTTP** (`backend/app/mcp_http.py`, prefix `/api/v2/mcp-remote`) — default-off (`MORPHY_MCP_REMOTE_ENABLED=0`), verified in CI on `ecf6c62`. `execute_query`, `get_results`, and `export_results` remain default-disabled on remote HTTP until owner enables staging flags.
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
| `execute_query` | `MORPHY_MCP_EXECUTION_ENABLED` + `MORPHY_MCP_APPROVALS_STAGING` | OFF | **Yes** (`human_approval_id` verified via `/api/v2/mcp/approvals/{id}`) | No | **Default-disabled** (backend approval contract implemented; flag off pending sign-off) |
| `get_results` | `MORPHY_MCP_RESULT_TOOLS_ENABLED` + `MORPHY_MCP_APPROVALS_STAGING` | OFF | **Yes** (`/api/v2/mcp/result-authorizations/{id}`, raw rows blocked) | **No** (`withheld_only=True`) | **Default-disabled** (backend approval contract implemented; flag off pending sign-off) |
| `export_results` | `MORPHY_MCP_EXPORT_ENABLED` + `MORPHY_MCP_APPROVALS_STAGING` + `MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED` | OFF | **Yes** (`/api/v2/mcp/export-authorizations/{id}`) | **No** (`bytes_exposed=False`) | **Default-disabled** (backend approval contract implemented; `remote_authorized` defaults `False`) |

## 2. Client Compatibility Status (Honest Reporting)

| Client | Configuration Template | Actual Verification Status |
| --- | --- | --- |
| **MCP Python SDK 2.x (`stdio`)** | `python -m app.mcp_server` | **Verified** (`test_mcp_interop.py`: 4/4 passed) |
| **Streamable HTTP (`2025-11-25` / `06-18` / `03-26`)** | `POST /api/v2/mcp-remote/message` | **Verified** (`test_mcp_http.py`: 4/4 passed) |
| **Claude Desktop** | Documented in [MCP_CLIENT_SETUP.md](MCP_CLIENT_SETUP.md) | **Untested GUI** (desktop client not installed in CI/dev host) |
| **Claude Code** | Documented in [MCP_CLIENT_SETUP.md](MCP_CLIENT_SETUP.md) | **Untested live call** (skipped to avoid external billing/config mutation) |
| **Cursor** | Documented in [MCP_CLIENT_SETUP.md](MCP_CLIENT_SETUP.md) | **Untested GUI** (desktop client not installed) |
| **VS Code** | `.vscode/mcp.json` documented in [MCP_CLIENT_SETUP.md](MCP_CLIENT_SETUP.md) | **Schema-verified; GUI untested** (headless session) |
