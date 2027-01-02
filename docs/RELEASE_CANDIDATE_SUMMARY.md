# MORPHY Consolidated Release Candidate Summary

- **Branch:** `engine/release-candidate-integration` (branched from PR #116 @ `d565b56`, includes PR #117 merged cleanly)
- **Date:** 2027-01-02
- **Release Readiness Status:** **NOT production-ready yet** — all independently actionable engineering work is implemented and locally verified, while mandatory live external gates (disposable staging Supabase, Docker live connector runs, Snowflake/BigQuery sandboxes, confirmed free-tier AI provider inference, remote MCP authorization contracts, multi-replica durable receipt/nonce storage, and owner merge approval) remain open.

## 1. Deliverables Index

1. **Consolidated Release Candidate:** branch `engine/release-candidate-integration` ([PR Audit](PR_AUDIT_AND_INTEGRATION.md))
2. **Test Evidence & Benchmarks:** this document + [offline_suite_summary.json](benchmarks/offline_suite_summary.json) + [ai_provider_mock_eval.json](benchmarks/ai_provider_mock_eval.json)
3. **Reviewed Migration Chain:** `001`–`008` preserved, **`009` reserved**, `010`–`031` consecutive & unique (30 files; live PG 17 fresh apply runs in CI `sql-policies`)
4. **Connector Readiness Matrix:** [CONNECTOR_INTEGRATION_READINESS_MATRIX.md](CONNECTOR_INTEGRATION_READINESS_MATRIX.md)
5. **AI Provider Readiness Matrix:** [AI_PROVIDER_READINESS_MATRIX.md](AI_PROVIDER_READINESS_MATRIX.md)
6. **MCP Tool Readiness Matrix:** [MCP_TOOL_READINESS_MATRIX.md](MCP_TOOL_READINESS_MATRIX.md)
7. **Security & Privacy Regression Report:** [SECURITY_AND_PRIVACY_REGRESSION_REPORT.md](SECURITY_AND_PRIVACY_REGRESSION_REPORT.md)
8. **Frontend Acceptance Report:** [FRONTEND_ACCEPTANCE_REPORT.md](FRONTEND_ACCEPTANCE_REPORT.md)
9. **Deployment & Rollback Runbook:** [DEPLOYMENT_AND_ROLLBACK_RUNBOOK.md](DEPLOYMENT_AND_ROLLBACK_RUNBOOK.md)
10. **SkyDive Env Requirements & External Blockers:** [SKYDIVE_ENV_REQUIREMENTS.md](SKYDIVE_ENV_REQUIREMENTS.md)

## 2. Final Verification Results (Exact Local Measurements, Windows 11 / Python 3.12.6 / Node 22.13.1)

| Suite | Result | Duration / Notes |
| --- | --- | --- |
| Backend (`backend/tests`) | **722 passed, 27 skipped, 0 failed** | 28.48s (skips = live PG/MySQL/MariaDB/ClickHouse/MongoDB/Redis/Ollama fixtures; local Docker offline) |
| CLI (`cli/tests`) | **103 passed, 0 failed** (5 Starlette deprecation warnings) | 27.33s (includes `test_v2_contract_compat.py`) |
| Python SDK (`sdk/python/tests`) | **2 passed, 0 failed** | 0.81s |
| TypeScript SDK (`sdk/typescript/test`) | **2 passed, 0 failed** | 207 ms (`tsc` strict build passed) |
| Cloudflare Gateway (`frontend/cloudflare`) | **7 passed, 0 failed** | 209 ms (PR #117 fail-closed edge transport) |
| Frontend Build (`tsc --noEmit && vite build`) | **Succeeded** | 7.74s (`2138 modules`) |
| `compileall` (`cli`, `backend/app`, `sdk/python`) | **Exit 0** | Clean bytecode compile |
| Migration Chain Check | **30 files OK** | `001`–`008`, `009` reserved, `010`–`031` unique & consecutive |
| Secret Scan (changed/new non-test files) | **65 files checked, 0 hits** | Clean |

## 3. Reproducible Offline Benchmarks

All measurements below are from local offline/synthetic runs (never labeled as leaderboard scores or live model quality):

- **Sensitivity classifier (60 fields):** metadata-only F1 `0.9688` (P `1.0`, R `0.9394`, `5.182 ms`); metadata+sample F1 `1.0` (`7.459 ms`).
- **Large schema scan (200 tables, 2,000 cols):** `144.43 ms` (`13,847.5` cols/sec).
- **SQLite CSV connector (500 rows, 5 iterations):** mean `14.46 ms`, p50 `8.452 ms`, p95 `28.362 ms`.
- **Concurrent connector reads (20 × 200 rows):** `198.33 ms` (`100.8` req/s).
- **Query compile overhead (25 iterations):** mean `5.002 ms`, p50 `4.703 ms`, p95 `5.539 ms`.
- **Federation hash join (500 rows/side → 500 joined):** `25.33 ms`, peak memory `340,780` bytes.
- **Worker cancel overhead (simulated, 500 ops):** `4.605 ms` (`108,577.6` ops/sec).
- **MCP in-memory overhead (10 iterations):** mean `0.937 ms`, p50 `0.503 ms`, p95 `4.668 ms`.
- **AI gateway 6-provider mock eval:** `egress_blocked_on_email_pii=true`, `cross_provider_fallback_blocked=true`, `paid_model_refused=true`, `quota_enforced=true`, `key_redacted_in_errors=true` (`synthetic_mock_transport` only).

## 4. Exact Remaining Owner Decisions & External Blockers

1. **GitHub Actions CI verification** on the new draft RC PR (live PG 17, MySQL 8.4, MariaDB 11.4, ClickHouse 24.8, MongoDB 8.0, Redis Stack 7.4, Ubuntu/macOS/Windows CLI matrix).
2. **Owner approval to merge** into `main` (NO merge performed automatically).
3. **Close superseded PRs #22 and #24**; decide whether to renumber and revisit deferred **PR #23** (`engine/platform-operations`, collides with `008_`).
4. **SkyDive external sandbox provisioning:**
   - Disposable staging Supabase project + container host for FastAPI/worker/retention.
   - Authorized Snowflake and BigQuery free/trial sandboxes (adapters remain `externally_blocked_unverified_sandbox`).
   - Exact Cloudflare personal account ID (`MORPHY_CF_ACCOUNT_ID`) for Workers AI smoke & Studio preview deployment (never Art Media).
   - Authorized free-tier API keys for Groq, OpenRouter, Gemini, NVIDIA (`MORPHY_ALLOW_PAID_INFERENCE` stays `0`).
5. **Pre-production contracts still gated:**
   - Additive migration `032` for `mongo_read_v1` in `morphy_private.query_jobs` + server-owned MongoDB `MongoSchemaSnapshot` loader + remote TLS/SRV design.
   - Backend single-source MCP approval & remote export-authorization endpoints (until built, `execute_query` and `export_results` fail closed).
   - Durable DB-backed `ReceiptStore` and nonce ledger for multi-replica privacy dispatch.
   - Live browser E2E tests (auth/OAuth/Storage/accessibility/mobile screenshots) against disposable staging.
   - Provision independent reviewer Ed25519 keys (`MORPHY_RELEASE_REVIEWER_KEYS`) before enabling release attestation.
