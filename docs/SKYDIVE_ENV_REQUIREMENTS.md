# SkyDive Environment & External Access Requirements (Non-Secret)

> **Security rule:** This document contains **variable names, service dependencies, and status only**. Never commit credentials, tokens, API keys, account IDs, or connection strings containing secrets to the repository.

## 1. Core Staging Control Plane

| Variable Name | Required | Purpose | Integration Status |
| --- | --- | --- | --- |
| `MORPHY_SUPABASE_URL` | Yes (live) | Isolated **staging** Supabase HTTPS origin (never production) | Pending disposable staging project |
| `MORPHY_SUPABASE_PUBLIC_KEY` | Yes (live) | Staging Supabase public anon key | Pending disposable staging project |
| `MORPHY_CONTROL_DSN` | Yes (live) | Disposable PostgreSQL control-plane DSN with migrations `001`–`008`, `010`–`031` | CI PG 17 verified; staging pending |
| `MORPHY_ENCRYPTION_KEY` | Yes (live) | Base64-encoded 32-byte AES-256-GCM master key (generate uniquely per env) | Required at runtime |
| `MORPHY_RESULT_KEY` | Yes (worker/results) | Separate base64-encoded 32-byte key for encrypted result artifacts | Required when `MORPHY_RESULTS_ENABLED=1` |
| `MORPHY_RESULT_KEY_VERSION` | Optional | Version tag (default `aesgcm-v1`) for key rotation | Ready |
| `MORPHY_RESULT_ROOT` | Yes (worker/results) | Existing absolute private writable volume path | Required when `MORPHY_RESULTS_ENABLED=1` |
| `MORPHY_TARGET_HOSTS` | Yes (live) | Explicit comma-separated `host:port` allowlist (never wildcards) | Required at runtime |
| `MORPHY_REDIS_URL` | Optional | Redis Stack URL for exact-question cache & semantic search | CI Redis Stack 7.4 verified |
| `MORPHY_AUDIT_REDIS_URL` | Optional | Dedicated private Redis stream for durable audit outbox worker | CI verified |

## 2. Database Connector External Sandbox Access

| Connector | Required Variable / Provisioning | Current Status | Notes |
| --- | --- | --- | --- |
| PostgreSQL | Read-only user + TLS `verify-full` staging instance | CI PG 17 verified | Local Docker offline; CI green |
| MySQL | Read-only user + TLS `verify-full` staging instance | CI MySQL 8.4 verified | Local Docker offline; CI green |
| MariaDB | Read-only user + TLS `verify-full` staging instance | CI MariaDB 11.4 verified | Local Docker offline; CI green |
| SQLite / CSV | None (in-memory) | Locally & CI verified | Ready |
| Parquet | `requirements-parquet.txt` | Locally & CI verified | Ready |
| DuckDB | `requirements-duckdb.txt` + `MORPHY_DUCKDB_ROOT` | Locally & CI verified | Optional extra |
| ClickHouse | `MORPHY_CLICKHOUSE_STAGING=1` + disposable TLS ClickHouse user (`readonly=2`) | Adapter CI-verified (24.8); staging API default OFF | Needs live staging TLS verification |
| MongoDB | `MORPHY_MONGODB_STAGING=1` + disposable `read`-only user | Adapter CI-verified (8.0); loopback v1 only | Remote TLS/SRV design pending |
| **Snowflake** | Authorized free/trial sandbox: account identifier, read-only user/role, warehouse, database, schema (`MORPHY_SNOWFLAKE_TEST_*`) | **Externally blocked** (mock-tested adapter only) | Do NOT enable in prod until live sandbox tests pass |
| **BigQuery** | Authorized free sandbox GCP project + read-only service account (ADC / JSON path outside repo) + synthetic dataset (`MORPHY_BIGQUERY_TEST_*`) | **Externally blocked** (mock-tested adapter only) | Do NOT enable in prod until live sandbox tests pass |

## 3. AI Provider Credentials (Free-Tier Confirmed Only — NO Paid Inference)

| Provider | Env Variable(s) | Status | Action Needed from SkyDive |
| --- | --- | --- | --- |
| Groq | `MORPHY_GROQ_API_KEY` | Mock-tested | Supply authorized free-tier key + confirm `MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED=1` |
| Cloudflare Workers AI | `MORPHY_CF_AI_TOKEN`, `MORPHY_CF_ACCOUNT_ID` | Account discovery HTTP 200 reached; model call blocked on multi-account ambiguity | Select the exact intended free-tier account ID (never Art Media) |
| OpenRouter | `MORPHY_OPENROUTER_API_KEY` | Mock-tested | Supply authorized free-tier key (`:free` models only) |
| Google Gemini | `MORPHY_GEMINI_API_KEY` | Mock-tested | Supply authorized free-tier AI Studio key (`gemini-2.5-flash-lite`) |
| NVIDIA | `MORPHY_NVIDIA_API_KEY` | Mock-tested | Supply authorized free-tier build/NIM key |
| Ollama (local optional) | `MORPHY_OLLAMA_URL`, `MORPHY_OLLAMA_MODEL` | Optional local/private deployment | No cloud credential required |

> `MORPHY_ALLOW_PAID_INFERENCE` defaults to `0` and must remain `0` without explicit written owner approval.

## 4. Feature Flags (ALL Default-Off)

| Flag | Default | Purpose |
| --- | --- | --- |
| `MORPHY_JOBS_ENABLED` | `0` | Durable async SQL jobs |
| `MORPHY_RESULTS_ENABLED` | `0` | Encrypted private results & exports |
| `MORPHY_RETENTION_ENABLED` | `0` | Automated result cleanup daemon |
| `MORPHY_FEDERATION_STAGING` | `0` | Staging PG–SQLite federation lifecycle |
| `MORPHY_CLICKHOUSE_STAGING` | `0` | Staging ClickHouse governed SQL route |
| `MORPHY_MONGODB_STAGING` | `0` | Staging MongoDB typed `mongo_read_v1` route |
| `MORPHY_MONGODB_REMOTE_TLS` | `0` | Opt-in remote TLS/SRV MongoDB connectivity (allowlisted hosts only; rejects TLS downgrade/wildcards) |
| `MORPHY_PROVIDER_CONFIG_STAGING` | `0` | Encrypted BYOK provider config API |
| `MORPHY_PROVIDER_EVALUATION_STAGING` | `0` | Synthetic BYOK model evaluation API |
| `MORPHY_PROVIDER_PROBE_STAGING` | `0` | Admin-only synthetic provider probe |
| `MORPHY_RESULT_PREVIEW_STAGING` | `0` | Withheld-only privacy preview & receipts |
| `MORPHY_PRIVACY_RECEIPTS_STAGING` | `0` | Sanitized privacy receipt & dispatch dry-run API |
| `MORPHY_PRIVACY_RECEIPTS_DURABLE` | `0` | Multi-replica PostgreSQL receipt store & SHA-256 nonce/grant ledger (migration `034`) |
| `MORPHY_RELEASE_REVIEW_STAGING` | `0` | Human disclosure review proposals |
| `MORPHY_RELEASE_ATTESTATION_STAGING` | `0` | Signed independent reviewer attestation (`MORPHY_RELEASE_REVIEWER_KEYS`) |
| `MORPHY_RELEASE_DRY_RUN_STAGING` | `0` | Release gate dry-run with conservative exposure latch |
| `MORPHY_MCP_LOCAL_ENABLED` | `0` | Local stdio MCP server (`MORPHY_MCP_SOURCE_IDS`, `MORPHY_MCP_USER_TOKEN`) |
| `MORPHY_MCP_REMOTE_ENABLED` | `0` | Authenticated remote Streamable HTTP MCP gateway |
| `MORPHY_MCP_APPROVALS_STAGING` | `0` | Backend human-approval contracts for MCP execution, withheld result retrieval, and exports (migration `033`) |
| `MORPHY_MCP_REMOTE_EXPORT_AUTH_ENABLED` | `0` | Permits distinct admin to mark an MCP export authorization `remote_authorized=true` (bytes remain withheld) |
| `MORPHY_MCP_DISCOVERY_ENABLED` | `0` | Scoped `list_workspaces`, `list_data_sources`, `search_schema` |
| `MORPHY_MCP_VALIDATION_ENABLED` | `0` | Policy-only `validate_query` |
| `MORPHY_MCP_RESULT_TOOLS_ENABLED` | `0` | `get_job_status`, `get_privacy_preview`, `get_privacy_receipt`, `get_data_lineage` |
| `MORPHY_MCP_FEDERATION_ENABLED` | `0` | `prepare_federation` (never self-approves) |
| `MORPHY_MCP_EXECUTION_ENABLED` | `0` | `execute_query` (requires explicit `human_approval_id`) |
| `MORPHY_MCP_JOB_SUBMIT_ENABLED` | `0` | `submit_job` (requires explicit `human_approval_id`) |
| `MORPHY_MCP_EXPORT_ENABLED` | `0` | `export_results` (blocked pending remote auth contract) |
| `MORPHY_METRICS_ENABLED` | `0` | Prometheus `/api/metrics` endpoint |
| `MORPHY_ALLOW_PAID_INFERENCE` | `0` | Hard guard against accidental paid model calls |

## 5. Cloudflare Frontend Preview (PR #117)

| Variable Name | Location | Status |
| --- | --- | --- |
| `VITE_SUPABASE_URL` | Build-time (staging) | Never put service-role key here |
| `VITE_SUPABASE_ANON_KEY` | Build-time (staging) | Public anon key only |
| `VITE_ENGINE_URL` | Leave **unset** | Uses same-origin `/api` proxy through fail-closed Worker |
| `MORPHY_ENGINE_ORIGIN` | Worker runtime var | Empty by default (fails closed with HTTP 503); set to HTTPS staging engine origin only |
