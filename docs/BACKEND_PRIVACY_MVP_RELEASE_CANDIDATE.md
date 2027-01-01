# MORPHY backend privacy MVP — draft release candidate

## Evidence and scope

Consolidates the async worker/result/export MVP, local model pipeline, typed federation staging foundation, privacy receipts, literal and known-value masking/egress screening, permission-aware result assessment, local masking, signed independent review, fail-closed staging release gate and cross-query exposure latch, encrypted provider/BYOK configuration and synthetic evaluation, scoped local MCP tools, and Antigravity independent connector hardening/adversarial regressions.

Verification against the consolidated implementation (PR #115, commit 69cfe3e): repository-checks run 53148463568 — all 9 jobs succeeded, including both macOS, Windows and Ubuntu Python 3.11/3.12 jobs. Backend 564 passed / 26 skipped, CLI 100 passed, SQL-policy live groups 52 + 8 + 10 + 10 + 6 + 9 passed; scoped connector-specific skips remain. Local focused privacy tests: 122 passed. This is evidence of synthetic/disposable fixture testing; not independent certification or a production privacy guarantee.

Migration chain: main's existing 001–008 and 010–015 remain unchanged; 009 reserved. New 016–031 are consecutive and uniquely named. In particular 026 provider catalog is preserved, and unreleased 027–031 review/attestation/gate/latch/evaluation migrations were renumbered in PR #115. Never apply this rename to an environment that has already applied former names without checking its migration history.

## Release boundaries

- Supported adapters: PostgreSQL, MySQL/MariaDB, SQLite/CSV, normalized Parquet, and optional DuckDB. ClickHouse and MongoDB adapter acceptance tests use disposable services but customer API/worker integration is not authorized or registered. Snowflake and BigQuery are unimplemented pending authorized cloud sandboxes. Federation is narrowly scoped staging only, behind an explicit human approval contract.
- Provider configuration, encrypted BYOK probes/evaluation, and hosted benchmark are **synthetic-only**. Hosted providers do not automatically receive a customer prompt, schema or result. The actual inference benchmark requires explicit free-account confirmation, correct provider credentials and observed transport/results. Dedicated run 53149325904 reached Cloudflare account discovery (HTTP 200) but failed closed before model inference because the token maps to multiple accounts. Select the correct account ID before retrying. Never silently select an account or substitute another project's credential.
- Local MCP supports bounded, permission-scoped metadata, validation and protected result metadata. No external agent gets raw result rows, autonomous approval or arbitrary execution. Remote production MCP and client-specific compatibility still require verification and authorization.
- Privacy review and local masking are not authorization. Independent reviewer key provisioning, trusted classification, stronger indirect/cross-query inference accounting, purpose and release scope, and an atomic external dispatch boundary remain production gates. Review candidates require five rows and simple direct projections; this is not a formal privacy proof. Cross-query dry-run exposure latch is deliberately conservative; it is not a full privacy budget.
- No production deployment, migrations, main merge, production flag activation, paid inference or real customer data authorized by this RC.

## Owner staging and merge checklist

1. Review the consolidated diff and independent audit provenance; verify migrations on a fresh disposable database and inspect migration history if upgrading an earlier staging instance.
2. Run repository checks and inspect skips, security regression tests, worker/CLI and supported connector live test evidence.
3. Verify explicit default-off flags in `backend/.env.example`; enable only narrow synthetic staging features needed for each test.
4. Verify isolation, revocation races, denied query/exports, receipts and masking, cross-query latch, reviewer signature freshness and MCP scope against separate test tenants.
5. Verify real hosted inference with an authorized free account, no customer data, bounded request cap and sanitized receipts. Record results honestly; a transport failure is not a passing inference benchmark.
6. Keep unsupported connector registry entries and general external result release disabled until separate contracts, adversarial testing and owner authorization.
7. Obtain explicit owner approval before any production merge, migration, deployment or flag activation.

See `docs/CONNECTOR_INTEGRATION_READINESS_MATRIX.md` and `docs/contracts/privacy-audit-remediation.md` for detailed limitations.
