# Phased roadmap and agent task register

Read [start here](README.md) and [handoff](HANDOFF.md). Every row is a PR-sized work package (split further if >2 days of focused implementation). Owners: C = ChatGPT/Codex, A = Antigravity, L = Lovable, O = project owner. Estimates are sequencing suggestions, not commitments. A task is finished only when acceptance evidence is attached to its PR. Tasks with same phase can run in parallel after their listed dependencies; do not begin irreversible rollout before the gate. Checkboxes deliberately start unchecked; existing capability tasks are verification/hardening, not a declaration that nothing exists.

## P0 — Baseline and contract freeze (first 1–2 working days)
| ID | Owner | Action / files | Depends | Acceptance |
|---|---|---|---|---|
| P0-01 | C | Snapshot current main, inventory routes via FastAPI OpenAPI and Supabase RPC migration signatures, map actual UI and CLI callers. Record version/CI and exact missing behavior in docs. | — | route and caller matrix, failing/passing tests with actual logs and commit. |
| P0-02 | C | Verify hosted control-plane relations, migration history and RLS under disposable authorized identities; backup/reconciliation plan for surviving data; never delete legacy records. | P0-01 | fresh signup/profile/org/source + query; two-tenant denial; orphan count only, no personal data. |
| P0-03 | A | Run CLI help and tests on Windows, CLI vs existing engine, test local starter scripts, Ollama availability and Docker; capture config prerequisites. | P0-01 | both aliases, CLI session and query, honest skipped integration tests. |
| P0-04 | L | Audit existing hash routes and responsive screens, capture synthetic-data screenshots, map all states/actions; confirm Lovable can target frontend/ and a non-main branch. | P0-01 | no backend changes; UI inventory and sync plan. |
| P0-05 | C | Freeze v1 legacy contract; publish generated OpenAPI snapshot and representative JSON fixtures under docs/contracts/ with examples, stable errors and source capability fields. No real values. | P0-01 | compare documented routes to code; CLI/web agree, contract tests. |
| P0-06 | O | Confirm staging credentials/network, GitHub branches, model host constraints, product priorities, data recovery owner. | P0-02 | staging isolated; no secrets pasted. |
**Gate:** current main build/tests/smoke recorded; real data preserved; API baseline reviewed. No UI agent edits production schema.

## P1 — UI foundation and working core (days 2–7, parallel)
| ID | Owner | Action | Depends | Acceptance |
|---|---|---|---|---|
| P1-01 | L | Original design system/tokens, motion prototype, responsive shell and navigation, landing + login/signup + sample Explore. | P0-04/05 | 390/768/1440 layouts, reduced motion, keyboard, original brand, build. |
| P1-02 | L | Onboarding wizard, profile and avatar, organization selection/create; handle email confirmation and expired state. | P1-01 | mock states first then real Supabase test; no automatic fake workspace. |
| P1-03 | L | Sources and connection wizard for PostgreSQL/MySQL/MariaDB/CSV + optional Parquet, status and permitted schema. | P1-01 | real API fixtures then live disposable source; connection is not a data grant; unsupported clearly unavailable. |
| P1-04 | L | Query workbench SQL editor, schema panel, question/template draft preview, confirm execution, result grid, nulls, copy/export, error/empty/loading. | P1-03 | deterministic CSV and manual SELECT working on hosted preview; NL disabled state. |
| P1-05 | C | P0 regression fixes, migration/RPC ownership review, auth/Storage/email/onboarding tests, correct masked error mapping, readiness and no-model behavior. | P0-02/05 | repeat live two-account tests and verify revocation. |
| P1-06 | A | Harden CLI parity existing flows and auth token refresh/HTTPS, noninteractive status/output, improve setup scripts. | P0-03/05 | tests on all three OS where CI available; no credentials in flags/history. |
| P1-07 | L | Roles & access editor, People/invites, activity and saved query library/dashboard definition basics. | P1-02/04 | role/user intersections reflected by API; editing conflicts reload; VIEW_ONLY render not arbitrary SQL. |
| P1-08 | C | Contract review of L/A PRs; browser/live CLI E2E for sample + authenticated path; regression against baseline. | P1-04/05/06/07 | preview links, build, test report; unsupported states truthful. |
**Gate:** complete revamp for working product; no additional model or service costs. Landing aesthetics alone is not completion.

## P2 — Model pipeline & evaluation (local, days 5–12)
| ID | Owner | Action | Depends | Acceptance |
|---|---|---|---|---|
| P2-01 | C | Define model-provider interface, pinned manifests, offline loader, local Ollama timeout/capability flags. Preserve existing nl2sql.draft and hosted disable. | P0-05 | local and disabled tests, no hidden remote fallback. |
| P2-02 | C | Retrieval: lexical+MiniLM authorized schema anchors, deterministic top-k/graph expansion. Benchmark BGE-M3 alternative and cache invalidation. | P2-01 | schema recall report; no unauthorized identifier in prompt/index. |
| P2-03 | C | Introduce MiniLM cross-encoder reranker adapter, BGE reranker alternative behind flag; bound tokens/candidates and lexical fallback. | P2-02 | measurable retrieval comparison against fixture baseline. |
| P2-04 | C | Tighten pseudonymization, prompt construction, structured SQL draft, bounded three corrections, AST restore/validate; clarify instead of guessing. | P2-02/03 | synthetic NL-to-SQL success and denied bypass tests; no rows/credentials in model context. |
| P2-05 | A | Local model setup/doctor command, environment manifest and repeatable benchmark runner invocation, CPU/GPU memory and latency capture. | P2-01 | clean-machine instructions; no weights in repo; missing models actionable. |
| P2-06 | C | Run baseline/ablation and Spider/BIRD-style sample, evaluate SQL execution agreement and safety. Report official vs diagnostic metrics separately. | P2-04/05 | artifact with counts, errors, latency, model hashes; see MODELS. |
| P2-07 | L | Show provider capability, truthful generation stages and clarification UX, no invented percentages; consume backward-compatible fixture. | P1-04/P2-01 | optional local NL preview and disabled remote state, no direct Ollama browser calls. |
| P2-08 | O/C | Choose models by results; approve only local development inference unless explicitly authorizing external/customer-managed provider. | P2-06 | model selection ADR, acceptable latency and accuracy gate. |
**Gate:** verified local 3-role pipeline; no automatic arbitrary SQL execution; no production inference enabled.

## P3 — Governed catalog, collaboration and data operations (days 10–18)
| ID | Owner | Action | Depends | Acceptance |
|---|---|---|---|---|
| P3-01 | C | Append-only migrations for proposed catalog snapshots, versioned policies, query/run metadata and capability flags; RLS + privilege tests. | P1-05 | migration dry-run against copy, no 008 replacement, API version note. |
| P3-02 | A | Uniform adapter protocol and connector contract tests using existing postgres/mysql/imported behavior. Implement bounded discovery and ping. | P0-05/P3-01 | adapters preserve existing policy/dialect behavior; unsafe endpoint denied. |
| P3-03 | C | Permission-scoped catalog search, semantic metrics with explicit definition and lineage; version-aware invalidation. | P3-01/02 | only authorized fields, stale versions fail or refresh safely. |
| P3-04 | L | Source details/schema catalog/metric studio, browsing search, governance readouts and edit conflict states. | P3-03 contract | disabled unsupported controls; accessible search. |
| P3-05 | C | Saved queries/dashboard chart/layout schema and validation; versioned CRUD, export authorization, viewer-policy rendering. | P3-01 | permission revoke and private query hidden; revision race tests. |
| P3-06 | L | Dashboard builder: table, number, line, bar, scatter where type-supported; responsive layouts, refresh and permission-aware panels. | P3-05 contract | actual panel render with viewer policy; chart data drawn from results, no placeholder claims. |
| P3-07 | A | CLI parity for catalog search, saved definitions/chart metadata, dashboard render and safe local export; command docs. | P3-03/05 | scriptable output, consistent denial and exit codes. |
| P3-08 | C/O | Audit stream migration 007 worker exercised; private Redis config and health, tenant cache scoping, key rotation procedure. | P3-01 | fault injection, consumer dedupe, encrypted secret rotation/restoration in staging. |
**Gate:** catalog and collaboration verified on real disposable sources, access revocation works at every surface.

## P4 — Async jobs, result delivery and operations (days 16–25)
| ID | Owner | Action | Depends | Acceptance |
|---|---|---|---|---|
| P4-01 | C | Commit v2 API/job/error contracts and additive migrations; state transitions, idempotency, policy snapshot/hash, result manifests, RLS. | P3-01 | contract tests including duplicate keys, transition races. |
| P4-02 | A | Implement durable worker claim/lease/heartbeat/retry/cancellation; queue abstraction backed by PostgreSQL; optional Redis notification (not source of truth). | P4-01 | crash recovery, stale lease, bounded retries, no duplicate result publication. |
| P4-03 | C | Job create/approve/status/cancel/result/exports routes; verify current policy and identity server-side at creation/claim/result access. | P4-01/02 | expired/revoked access and changed plan denied; audit all outcomes. |
| P4-04 | A | Connector execution in worker with timeouts, read-only sessions, row/byte limits, safe close; object storage manifest implementation behind interface. | P4-02/P3-02 | timeout cancellation tests; encrypted object retention; no public URL. |
| P4-05 | L | Job history/state/progress UI, polling or supported SSE, cancel/approve/errors, export expiration, reconnect. | P4-01/03 | actual status and no optimistic unauthorized output; legacy fallback. |
| P4-06 | A | CLI job submit/poll/cancel and export via v2 client, resume by job id, preserve existing --sql. | P4-03 | signal/cancel semantics, script exit codes. |
| P4-07 | C/A | Observability, rate/quota policy, tracing, durable audit, runbooks; staging worker service deploy only after owner authorization. | P4-02/03/04 | load and outage tests, health/alert evidence; rollback. |
**Gate:** no sync-flow regression; target worker service requires a real persistent host and cost/ops approval; v2 feature flag defaults off until verified.

## P5 — Connector expansion and safe federation (days 24–40+, optional enterprise)
| ID | Owner | Action | Depends | Acceptance |
|---|---|---|---|---|
| P5-01 | A | DuckDB/Parquet analytical adapter with bounded local files, no arbitrary file/URL access or extension installation. | P4-04 | fixture, resource exhaustion and path traversal tests; policy gates. |
| P5-02 | A | Add Snowflake, BigQuery, ClickHouse one at a time behind capability registry and driver extras. | P3-02/P4-04 | each PR independent; credential boundaries and SELECT subset; real sandbox or explicitly unverified. |
| P5-03 | A/C | MongoDB connector only after separate read-only aggregation allowlist and policy compiler design; do not pretend SQL translates automatically. | P5-02 | restricted stages, projection/filter tests and tenant isolation. |
| P5-04 | C | Logical federation plan (per-source scopes, authorized join keys, type normalization, cost caps, approval), no cross-tenant source references. | P4-03/P5-01 | negative tests before execution; plan hash and policy revision bound to approval. |
| P5-05 | A | Worker federation executor: push down source filters, materialize bounded encrypted intermediate data, join in isolated analytical engine, cleanup. | P5-04 | test duplicate/null join semantics, time/row/bytes cap, cancel, no unauthorized intermediate leakage. |
| P5-06 | L | Multi-source selection and plan review, cost/limit disclosure, federated result provenance. | P5-04 contract | capability-controlled; no connector shown as live unless ready. |
| P5-07 | C | Egress controls, optional NER/PII detection, intent classifier experiment, remote provider adapter only with approved privacy safeguards. | P2-08/P4-07 | adversarial leakage evaluation, fail-closed for egress, owner approval. |
**Gate:** all individual connector certifications, federation isolation and performance tests; no automatic broad rollout.

## P6 — Release, productization and continuous hardening
| ID | Owner | Action | Depends | Acceptance |
|---|---|---|---|---|
| P6-01 | C | Threat model + security review, dependency scan, RLS/SSRF/policy bypass and prompt injection regression, rate limiting. | P1/P2/P3/P4 gates | zero unresolved critical/high security defects; medium findings tracked. |
| P6-02 | A | Packaging release, CLI migration notes, install on Windows/macOS/Linux, worker container/reproducible dependency locks. | P4 gate | clean installs/upgrade and rollback tested. |
| P6-03 | L | Accessibility, mobile/browser QA, image/motion performance, original assets, help/error states. | P1/P3/P4 gates | WCAG-oriented keyboard/reduced motion, JS errors zero, objective perf report. |
| P6-04 | C/A | CI test gates, staging restore/migration replay, DB backup, secrets rotation, queue recovery, version compatibility, release checklist. | P6-01/02 | rollback and disaster-recovery dry run, signed off. |
| P6-05 | O/C | User acceptance, paid-service/hosting decision, release go/no-go, staged canary with monitoring. | P6-01–04 | explicit approval; supported capability catalog; published release notes. |

## Milestones / sequencing
- M0 contract freeze, M1 working redesigned product, M2 locally benchmarked AI, M3 governed dashboards and catalog, M4 async platform, M5 enterprise expansion, M6 release.
- In the first week, run L P1-01 and C P0/P1-05 and A P0/P1-06 simultaneously only after shared contract snapshot. Do not block UI core on models, federation, or paid infrastructure.
- Estimate milestones with actual PR throughput; P5 is not a requirement for the first useful release. P6 has a minimum release gate per milestone, not only at final completion.
- Weekly status: task ID | branch/PR | current/blocked/ready | test evidence | next dependency | owner decision. Update this register through docs-only PR, not unchecked claims.
