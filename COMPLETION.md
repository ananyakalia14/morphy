# Completion status

## MORPHY 2.0 backend MVP integration — 30 December 2026

- Integrated async jobs, encrypted result storage/export, retention, worker runtime and actor/tenant quotas in [#65](https://github.com/ananyakalia14/morphy/pull/65); guarded local model provider/retrieval/reranking/typed draft and tenant-scoped cache in [#66](https://github.com/ananyakalia14/morphy/pull/66).
- Both combined PR CI runs passed 9/9 jobs. Model candidate CI: 222 backend tests passed (16 service-dependent skips), 30 live PostgreSQL integration tests passed, 8 live quota tests passed, MySQL and MariaDB integration checks passed, and worker image/CLI/website checks passed. Main push [52740892258](https://github.com/ananyakalia14/morphy/actions/runs/52740892258) passed.
- Independently verified fresh PostgreSQL 18 fixture + migrations 001–008 and 010–015, five SQL policy/job/artifact checks, and 12 targeted quota/generation tests with no skips. Disposable cluster was stopped.
- Vercel deployment at commit `ecd69d59146f86363211e455242746b3b2b6f90a`: website HTTP 200; sample engine health HTTP 200; async endpoint HTTP 503 with "Asynchronous jobs are disabled." This is the intended default. Authenticated production staging and actual hosted migration history remain separate checks.
- Code integration is not a production go/no-go: persistent API/worker/retention infrastructure, private result storage, backup/restore rehearsal, production migration review/approval and feature-flag activation are still required. Production inference and asynchronous v2 remain disabled. The full local 300-case benchmark remains unfinished; no leaderboard, accuracy or production latency claim.
- CLI hardening and job client parity are under combined review in [#67](https://github.com/ananyakalia14/morphy/pull/67). Extended connectors (ClickHouse, MongoDB, Snowflake, BigQuery), production federation, and platform operations are separate scope.

## Working and tested
- Private and organization-shared saved SQL definitions with current database permissions and revision-checked client edits.
- Dashboard definitions, panel references and viewer-policy result rendering.
- Profile-editing and invitation withdrawal/reissue RPCs, including concurrent accept/revoke checks.
- Neo-brutalist web frontend and six-animal animation package.
- Supabase schema, authenticated RPCs, organization ownership, invitations and custom roles.
- Role and user policy intersections, table/column allowlists and equality row predicates.
- PostgreSQL connections, encrypted CSV imports and optional bounded Parquet imports with read-only execution.
- Non-recursive CTEs, nested SELECTs, correlated EXISTS and UNION/INTERSECT/EXCEPT with source-level policy filtering.
- Real local Qwen inference, semantic pseudonyms, AST restoration and bounded correction.
- Local Spider/BIRD-style execution-agreement runner with read-only SQLite and explicit error/exclusion counts.
- Redis exact-question draft cache, tested against Redis in CI for round-trip storage, policy scoping and 24-hour expiration settings.
- Offline MiniLM anchors and authorized foreign-key graph expansion.
- SQL/result inspection, session history, activity viewer and live-query CLI.
- Full interactive terminal CLI (morphy & sq) with prompt-toolkit, GoTrue Supabase authentication, OS keyring credential storage, context switching, connection & CSV management, profile editing, invitation revocation, saved queries, and terminal dashboard.
- Combined local startup script, stable encryption key and repeatable migrations.

## Implemented with runtime verification still open
- Full local Supabase account, OAuth and Storage journeys. Docker's Linux engine currently cannot start on this machine.
- Hosted email confirmation, OAuth, avatar Storage and the full onboarding form journey. Two-account dashboard and logout checks passed using real Supabase sessions.
- Updated combined launcher requires a working Docker engine before its Supabase stage can be exercised.

## Original requirements still requiring implementation
- Snowflake, BigQuery, ClickHouse and MongoDB connectors; DuckDB is implemented as a tested worker adapter but requires explicit capability and runtime release verification. The MySQL and MariaDB connectors require allowlisted targets and verified TLS for remote use.
- Enable permission-scoped Redis semantic schema search and the Redis audit publisher in production. Fuzzy SQL reuse and Cuckoo-filter username acceleration remain open.
- Dashboard layout/chart configuration and viewer-facing website/terminal integration (CLI integration completed with /dashboard).
- Frontier-provider benchmark mode and opt-in egress controls.
- Official Spider/BIRD dataset runs, official scoring and representative performance measurements.
- Full-screen production database connection wizard and interactive terminal autocomplete.
- Website/terminal settings for profile editing and invitation withdrawal/reissue (CLI commands completed with /profile edit and /withdraw).
- Configure production inference, optional Parquet and Redis services. Add key rotation, monitoring and recovery validation.

The supported live PostgreSQL query subset is SELECTs, joins, aggregates, non-recursive CTEs, nested queries and set operations using a limited function set and public base tables. CSV import creates a records table with TEXT fields. The graph retriever uses authorized foreign keys and bounded anchors. Benchmark leaderboard and latency targets remain unmeasured.

## Privacy-first egress alpha (draft)

- Local pattern-based outbound blocking and runtime receipt metadata at the synthetic hosted benchmark boundary. No live workspace egress enabled; see [privacy egress contract](docs/contracts/privacy-egress-alpha.md).

## Request-scoped literal tokenization (draft)

- Synthetic hosted evaluator can tokenize its built-in fictional customer names, restore exact equality filter literals locally and run the existing governed compiler. See [tokenization contract](docs/contracts/privacy-literal-alpha.md). No live provider routing or customer-data masking is enabled.

## External result privacy projection (draft)

- Staged result preview shares existing artifact authorization and revocation checks, defaults to withholding all real values until trusted classification/lineage and egress approvals exist. Synthetic positional numeric projection tested. See [contract](docs/contracts/privacy-result-preview.md).

- Draft migration 025 persists metadata-only privacy preview receipts, with actor/job/tenant/epoch authorization and manifest-linked deletion. No production migration applied.

## Five-provider synthetic catalog and workspace probe (draft)

- Gemini and NVIDIA adapters extend the free-account-gated synthetic benchmark; migration 026 extends BYOK settings, with a fixed synthetic admin-only connectivity probe. No live workspace query routing or production credential deployment. See [contract](docs/contracts/provider-catalog-probe.md).

## Protected MCP metadata tools (draft)

- Optional local MCP job status and withheld-only preview/receipt tools require exact operator-approved workspace/source/job triples and existing actor authorization. Raw data, SQL submission, execution and exports remain unavailable. See [MCP contract](docs/contracts/mcp-local-alpha.md).

- Optional MCP `validate_query` compiles a bounded draft under current source authorization and mandatory quota, then rechecks policy under lock. No execution or approval grant; no migration.

## Independent privacy audit hardening (draft)

- Hardened synthetic egress patterns, compound known-value rejection, outer-WHERE-only token restoration and nine-digit numeric identifier withholding. See [audit hardening contract](docs/contracts/privacy-adversarial-hardening.md). Real result release remains disabled.
