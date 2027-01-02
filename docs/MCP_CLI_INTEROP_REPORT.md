# MORPHY MCP Interoperability, CLI v2 Compatibility & PR Review Report

- **Branch:** `test/mcp-cli-interop` (branched from PR #89 `engine/workspace-provider-settings` @ `9486ff0551241a12b187561fbb39c9076032d015`)
- **Date:** 2026-12-31
- **Host:** Windows 11 (`x64`), Python `3.12.6`, `mcp 2.4.1`, `httpx 0.28.1`, `pytest 9.0.2`, VS Code `1.151.1`, Claude Code `2.1.266`

---

## 1. Review Summary — PRs #87, #88, #89

| PR | Branch | Merge State | Key Security & Engineering Notes |
| --- | --- | --- | --- |
| **#87** | `engine/hosted-provider-benchmark` | `MERGEABLE / CLEAN` | Fixed HTTPS endpoints (`groq`, `cloudflare`, OpenRouter `:free`), `trust_env=False`, `follow_redirects=False`, no retry/fallback, `RequestBudget` ceiling (default 30, hard max 50), opaque errors. **Note:** `openrouter` regex matches any `vendor/model:free` string, so `MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED=1` remains an operator assertion. Live `/generate` stays local-only. |
| **#88** | `engine/mcp-local-alpha` | `MERGEABLE / UNSTABLE` *(only `CLI on macos-latest 3.11` cancelled by queue timeout; all other checks green)* | Clean loopback-only stdio MCP facade (`mcp>=2,<3`). Blocks remote origins, userinfo, paths, queries, fragments; `trust_env=False`, `follow_redirects=False`, 2 MiB response cap; exposes strictly `get_schema` and `generate_query` (no execute/submit/result tools). **Interop notes:** (1) trailing comma in `MORPHY_MCP_SOURCE_IDS` fails opaquely; (2) `195s` `generate_query` timeout exceeds typical 30s–60s host defaults; (3) MCP SDK `2.4.1` masks `MCPUnavailable` over stdio as `"Error executing tool <name>"` (safe, zero leakage, terse for debugging). |
| **#89** | `engine/workspace-provider-settings` | `MERGEABLE / CLEAN` | Independent HKDF key (`b"workspace-provider-secret"`), canonical AAD `(key_version, org_id, provider, model, account_id)`, `SecretStr` + `StrictBool`, admin-only `require_admin($1)` returning `404` for non-admins, RLS + grants revoked from `public`/`anon`/`authenticated`/`service_role`, zero secret/ciphertext/`account_id` in responses. **Note:** migration `024` checks `length(model) between 1 and 200` in SQL; `:free`/allowlist regex is enforced in Python `validate_settings()`. |

---

## 2. Client Interoperability Matrix

| Client / Tool | Status | Evidence / Exact Notes |
| --- | --- | --- |
| **MCP Python SDK `2.4.1` (real stdio subprocess)** | **PASS** | `backend/tests/test_mcp_interop.py` (`4 passed in 10.49s`): tool discovery (`get_schema`, `generate_query` only), authorized schema (strips extra fields), authorized draft SQL (`requires_execution: true`, strips internal fields), backend `403` denied source, non-allowlisted UUID (zero HTTP calls), backend `401` expired token, >2 MiB oversized response rejection, empty/oversized question & invalid UUID rejection, fail-closed startup (`enabled=0`, `VERCEL=1`, remote URL). |
| **MCP Inspector CLI (`npx @modelcontextprotocol/inspector --cli`)** | **PASS** *(via `--config`)* | All 5 checks exited `0` against live synthetic loopback fixture: `tools/list` (exact 2 tools), `get_schema OK` (`isError: false`, stripped extra fields), `generate_query OK` (`isError: false`, draft-only message), `get_schema 403 denied` (`isError: true`, redacted), `get_schema 401 expired` (`isError: true`, redacted). **Quirk documented:** `@modelcontextprotocol/inspector` v1 CLI via Windows `npx.cmd` mis-parses `--` paths containing spaces as `--tool-arg`; `--config <file.json> --server morphy` avoids this cleanly. |
| **VS Code (`1.151.1`)** | **CONFIG DOCUMENTED / NOT LAUNCHED** | Installed locally; `.vscode/mcp.json` example provided in `docs/MCP_CLIENT_SETUP.md` using `promptString` password input (no stored token). Interactive GUI launch was not automated in this headless CLI session. |
| **Claude Code (`2.1.266`)** | **CLI FLAGS VERIFIED / NOT INVOKED** | Verified `claude mcp add --transport stdio` and `--mcp-config`/`--strict-mcp-config` flags exist. Live prompt session was intentionally skipped to avoid making paid external model calls or altering the user's global Claude config. |
| **Claude Desktop** | **NOT TESTED** | Not installed on this Windows host (`%APPDATA%\Claude` absent). Config example documented in `docs/MCP_CLIENT_SETUP.md`. |
| **Cursor** | **NOT TESTED** | Not installed on this Windows host (`cursor` not on `PATH`). Config example documented in `docs/MCP_CLIENT_SETUP.md`. |

---

## 3. Automated Test Evidence (Local Windows 11)

| Suite | Result | Details |
| --- | --- | --- |
| PR #87 / #88 / #89 unit tests (`test_hosted_benchmark_provider.py`, `test_mcp_server.py`, `test_provider_settings.py`) | **20 passed, 1 skipped, 0 failed** (2.89s) | Skipped: `test_provider_settings.py::test_workspace_admin_byok_storage_and_removal` (requires `MORPHY_INTEGRATION_DSN`; Docker Desktop daemon not running). |
| Real stdio MCP interop (`backend/tests/test_mcp_interop.py`) | **4 passed, 0 skipped, 0 failed** (10.49s) | Live subprocess `python -m app.mcp_server` over stdio talking to `tests/fixtures/mcp_synthetic_engine.py` on loopback TCP. |
| Full CLI suite + v2 contract compat (`cli/tests`, incl. `test_v2_contract_compat.py`) | **103 passed, 0 skipped, 0 failed** (31.23s) | Verifies `MorphyClient` v2 async jobs (`POST/GET /api/v2/jobs`, `GET /api/v2/jobs/{id}`, `POST /api/v2/jobs/{id}/cancel`), `GET /api/v2/jobs/{id}/results`, `POST /api/v2/exports`, `GET /api/v2/exports/{id}/download`, `poll_job`, `Idempotency-Key` & UUID validation, `max_bytes` guard, `401`/`403`/`404`/`409`/`422`/`503` handling, and live PR #89 FastAPI `app` `503` responses with feature flags off. |

---

## 4. Tests That Could Not Be Performed (Exact Reasons)

1. **Live hosted benchmark calls (PR #87 — Groq, Cloudflare Workers AI, OpenRouter `:free`):** No approved free-account API keys or `MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED=1` supplied; paid models must not be enabled.
2. **Live PostgreSQL `provider_settings` integration test (`test_workspace_admin_byok_storage_and_removal`):** Local Docker Desktop daemon (`\\.\pipe\dockerDesktopLinuxEngine`) was not running. Will run in GitHub Actions `sql-policies` on this PR.
3. **Interactive Claude Desktop & Cursor GUI tests:** Neither client is installed on this Windows host.
4. **Live Claude Code MCP tool call:** Skipped to avoid external model traffic/billing and avoid mutating user Claude config.
5. **Interactive VS Code GUI MCP server launch:** Headless CLI session; `.vscode/mcp.json` configuration documented and schema-verified.

---

## 5. Reusable Artifacts Added

- `backend/tests/fixtures/mcp_synthetic_engine.py` — zero-DB, zero-credential loopback fixture engine (`VALID_TOKEN`, `EXPIRED_TOKEN`, `AUTHORIZED_SOURCE_ID`, `DENIED_SOURCE_ID`, `OVERSIZED_SOURCE_ID`).
- `backend/tests/test_mcp_interop.py` — real stdio subprocess MCP SDK `2.x` interoperability suite.
- `cli/tests/test_v2_contract_compat.py` — `MorphyClient` v2 jobs, results, and exports contract verification against PR #89 FastAPI `app`.
- `docs/MCP_CLIENT_SETUP.md` — installation instructions, security rules, troubleshooting, and client configs (MCP Inspector, Claude Desktop, Claude Code, Cursor, VS Code).
- `docs/MCP_CLI_INTEROP_REPORT.md` — this report.

Zero modifications were made to the core provider gateway, backend authorization policies, credential-storage architecture, database migrations, `frontend/`, or production databases.
