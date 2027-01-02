# MORPHY Consolidated Release Candidate Summary

- **Branch:** `engine/rc-final-gates` (branched from PR #118 `engine/release-candidate-integration` @ `ecf6c62`, includes PR #117 merged cleanly)
- **Date:** 2027-01-02
- **Release Readiness Status:** **NOT production-ready yet** — final engineering gates (CI SDK fix verified green on `ecf6c62`, migrations `032`–`034`, MongoDB TLS/SRV + snapshots, MCP backend human-approval contracts, durable DB-backed privacy receipt/nonce store, independent reviewer attestation verification, synthetic Docker demo stack, and Chrome headless browser E2E suite) are implemented and locally verified. Remaining open items require external access or owner approval: restricted read-only MongoDB Atlas test identity, Docker daemon startup for live local Compose execution, free-tier Snowflake/BigQuery/AI provider sandboxes, live staging Supabase E2E, CI run on `engine/rc-final-gates`, and owner approval before any merge to `main`.

## 1. Deliverables Index

1. **Consolidated Release Candidate:** branch `engine/release-candidate-integration` ([PR Audit](PR_AUDIT_AND_INTEGRATION.md))
2. **Test Evidence & Benchmarks:** this document + [offline_suite_summary.json](benchmarks/offline_suite_summary.json) + [ai_provider_mock_eval.json](benchmarks/ai_provider_mock_eval.json)
3. **Reviewed Migration Chain:** `001`–`008` preserved, **`009` reserved**, `010`–`034` consecutive & unique (33 files; `032` MongoDB typed jobs & snapshots, `033` MCP human approvals, `034` durable privacy receipts & nonces; live PG 17 apply runs in CI `sql-policies`)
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
| GitHub Actions CI (`ecf6c62`, PR #118) | **9/9 jobs SUCCESS** | `repository-checks` run `53323810157` (`website` incl. TS SDK, `backend`, `sql-policies`, 6 CLI matrix jobs) + 3 Vercel previews green |
| Backend (`backend/tests`, excl. `test_mcp_interop.py`) | **715 passed, 28 skipped, 0 failed** *(6 `mcp>=2` version mismatches on local `mcp==1.23.3`)* | 17.27s (local Python lacks `mcp>=2,<3` required by `backend/requirements-mcp.txt`; CI installs `mcp>=2` and passed) |
| CLI + Python SDK (`cli/tests` + `sdk/python/tests`) | **105 passed, 0 failed** (6 Starlette warnings) | 30.84s (`PYTHONPATH=cli;sdk/python`) |
| TypeScript SDK (`sdk/typescript/test`) | **2 passed, 0 failed** | 296.57 ms (`./frontend/node_modules/.bin/tsc` strict build passed) |
| Cloudflare Gateway (`frontend/cloudflare`) | **7 passed, 0 failed** | 233.98 ms (PR #117 fail-closed edge transport) |
| Frontend Build (`tsc --noEmit && vite build`) | **Succeeded** | 8.90s (`2138 modules`) |
| Frontend Chrome Browser E2E (`frontend/tests/e2e/morphy_e2e.py`) | **9/9 passed, 0 page errors** | 14s (auth, DB wizard, BYOK, privacy receipts, job execution, exports, federation, MCP setup, mobile viewport; mocked loopback Supabase & `/api`) |
| `compileall` (`backend/app`, `cli/morphy_cli`, `sdk/python/morphy_sdk`) | **Exit 0** | Clean bytecode compile |
| Migration Chain Check | **33 files** (`001`–`008`, `009` reserved, `010`–`034`) | `tests/mongo-jobs.sql`, `tests/mcp-approvals.sql`, `tests/privacy-receipts-durable.sql` added to CI `sql-policies` |
| Docker Demo Stack (`docker-compose.demo.yml`) | **Created + Compose schema check** | Zero-cost synthetic stack; Docker Desktop daemon stopped locally so live container run awaits daemon start |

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

1. **GitHub Actions CI verification** for new branch `engine/rc-final-gates` (PR #118 @ `ecf6c62` is already **9/9 green**; new migrations `032`–`034` and SQL tests `mongo-jobs.sql`, `mcp-approvals.sql`, `privacy-receipts-durable.sql` require a fresh CI `sql-policies` PG 17 run once pushed).
2. **Owner approval to merge** into `main` (NO merge performed automatically; branches kept separate).
3. **Restricted read-only MongoDB Atlas test identity** for live verification against the existing MongoDB Compass cluster favorite (`morphy-test.uor9ref.mongodb.net`, TLS/SRV). Compass's stored credentials were NOT extracted.
4. **External sandbox provisioning (free-tier only; strictly zero paid APIs/hosting):**
   - Authorized Snowflake and BigQuery free/trial sandboxes (adapters remain `externally_blocked_unverified_sandbox`).
   - ClickHouse 24.8 is CI-verified and included in `docker-compose.demo.yml --profile extra-dbs`.
   - Start Docker Desktop locally to run `./scripts/demo-env.ps1 -Action up` live.
   - Disposable staging Supabase project for live non-mocked browser E2E against real Supabase Auth/Storage.
   - Authorized free-tier AI keys (`MORPHY_ALLOW_PAID_INFERENCE` stays `0`) and `MORPHY_RELEASE_REVIEWER_KEYS` Ed25519 public key provisioning before enabling any attestation or remote MCP flags.
5. **Close superseded PRs #22 and #24**; decide whether to renumber and revisit deferred **PR #23** (`engine/platform-operations`, collides with `008_`).
