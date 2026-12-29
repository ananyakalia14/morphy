# MORPHY v1 contract baseline — 23 December 2026

Baseline main: `2ccf710f75d949a3da02181e03d7c4c6ae579c50`, engine `0.3.0`. P0-01 / P0-05, Codex. This freezes the **existing** contract, not the planned v2 jobs/catalog/agent API. No production data or secrets included.

- [Raw OpenAPI](openapi.v1.json) generated from `app.main:app.openapi()`. Snapshot reflects real routes/request models; existing Python handlers return dicts without response models, so OpenAPI does **not** fully describe output schemas, error statuses, authorization or raw import body. Do not use empty response schema to infer no response body. [Fixtures](fixtures.v1.json) and [API.md](../API.md) supplement it.
- [Contract regression tests](../../backend/tests/test_v1_contract.py) preserve legacy operation/request shape, check sample and mock-boundary CSV responses and missing bearer. Additive routes are allowed; changing existing request shape requires coordinated review. Rebuild snapshot deliberately with `python backend/scripts/export_openapi.py` from repo root.
- Actual runtime baseline (local Python 3.12.6, FastAPI installed locally, SQLGlot installed locally, embeddings off): **60 passed, 6 skipped** before these additions; **72 passed, 6 skipped** after (12 new contract checks). Skips include unconfigured external integration services. No staging Auth/Storage, real source isolation, hosted model, or production verification claimed. CI on the CLI PRs was queued at review time.

## HTTP operations (12)

All paths include /api. Source IDs and dashboard/query IDs are UUIDs. App routes are in backend/app/main.py, live in backend/app/engine/api.py. Public sample is synthetic APAC-only, excludes customer email, max 100 rows. Live returns only current effective policy scope; compiler caps at 1000 rows; response size is bounded. Client policy/permission hints are not authority.

| Method and path | Request | Success body | Caller and behavior |
|---|---|---|---|
| GET /api/health | none | status, service=sample, version | CLI health (not live readiness); public |
| GET /api/engine/health | none | status, service=live-control-plane | separate live control-plane schema readiness; public, 503 unavailable/incomplete; does not check source or model |
| GET /api/sample/schema | none | name, dialect, tables, examples, policy, generation, freeform_available | QueryWorkbench / CLI schema; public |
| POST /api/sample/generate | question 1–200 chars | sql, provider | curated exact examples; public; 422 unsupported |
| POST /api/sample/ask | question 1–200 chars | sql, provider, requires_execution, attempts | QueryWorkbench local Ollama free-form, public; 422 disabled/invalid, 429 busy, 503 unreachable |
| POST /api/sample/query | sql 1–8000 chars | id, columns, rows, sql, elapsed_ms, row_count, row_cap | QueryWorkbench/CLI; public; 422 rejected |
| PUT /api/engine/databases/{database_id}/connection | JSON uri 8–2048 chars, write-only | status, tables (count), schema (map) | ConnectWizard / CLI; organization admin, registered postgres/mysql/mariadb, host allowlist, encrypted storage |
| PUT /api/engine/databases/{database_id}/import | raw UTF-8 CSV or Parquet MIME, <=1,048,576 bytes | table=records, columns, rows (count) | ConnectWizard / CLI; organization admin, registered sqlite. Not multipart; Parquet optional server dependency |
| GET /api/engine/databases/{database_id}/schema | bearer | dialect, tables, optional question_examples (CSV) | LiveEngine / CLI; policy maps permit columns only |
| POST /api/engine/databases/{database_id}/generate | bearer + question 1–2000 chars, optional include_clarification/require_template = false | sql, provider, requires_execution, attempts, cache; OR kind=clarification, message, choices | LiveEngine/CLI; deterministic CSV supported when inference off; no remote NL fallback; draft only |
| POST /api/engine/databases/{database_id}/query | bearer + sql 1–12000 chars | columns, rows, row_count, sql, elapsed_ms | LiveEngine/CLI; reauthorizes every call, query-intent audit, validated read-only SQL |
| POST /api/engine/dashboards/{dashboard_id}/panels/{query_id}/render | bearer, no user SQL | same live query result | Library / CLI; stored definition must be visible under viewer RLS, VIEW_ONLY allowed for saved panel only |

### Status and capability rules
- 401 missing/invalid/expired bearer; 403 current effective permission/admin denial; 404 panel unavailable; 409 unconfigured/stale encrypted source; 413 import or certain oversized result paths; 422 invalid/unsupported input/SQL/generation. 422 may carry a string detail or FastAPI validation array; CSV oversized result currently maps through ValueError to 422 rather than remote-source 413. 429 sample model busy; 502 source/control plane failures; 503 missing server config, control-plane readiness or model/service dependency. Status meanings vary by endpoint, do not assume every status on every route.
- Sample `freeform_available` reflects configuration, not Ollama reachability. Vercel defaults to disabled and local defaults enabled; explicit configured flag wins. Do not infer capabilities from sample liveness. Live schema has no inference capability field yet. SQLite CSV examples and deterministic templates may work while remote generation is disabled.
- Live response can contain nulls, typed SQL values, empty rows. Never execute generated SQL implicitly; user must authorize execution. Do not retry query/import/connect/render blindly; generation retries require care since inference can be costly. Current live generation cache is not a general idempotency protocol.
- No new routes are authorized by this baseline. Add versioned v2 in later phases.

## Supabase RPC contract and callers (migration 001, lifecycle 005; repaired relations 008)
Web uses frontend/src/client.ts + main/Workspace/ConnectWizard; CLI uses cli/morphy_cli/control.py. Auth, avatar storage, tables, RPCs go directly to Supabase with user session; RLS and SQL grants are authoritative. Not FastAPI routes. Signatures below use exact named arguments, not positional guesses.

| RPC | Arguments | Caller |
|---|---|---|
| claim_profile | handle, full_name, avatar (optional null) | Web/CLI |
| username_available | handle | Web |
| update_profile | full_name, avatar | Web/CLI |
| find_people | prefix | Web/CLI |
| org_people | o | Web/CLI |
| create_workspace | title | Web/CLI |
| create_role | o, title | Web |
| invite_person | o, person, r | Web/CLI |
| accept_invitation | inv | Web/CLI |
| revoke_invitation | inv | Web/CLI |
| set_member_role | o, person, r | Web/CLI |
| transfer_owner | o, person | Web |
| register_database | o, title, engine | Web/CLI |
| save_permission | o, d, r, person, level, cols, rules | Web/CLI |
| effective_permission | d | Engine/CLI |

Direct public data API surfaces: profiles, organizations, memberships (policy relationships), roles, invitations, target_databases, database_permissions, saved_queries, dashboards, dashboard_panels, audit_events. Private connection_secrets and audit outbox are server-only. Auth and Storage avatar lifecycle are not certified by unit tests. Verify actual RLS/roles using migration replay and disposable two-tenant staging identities; keep surviving records intact.

## Integration review and follow-up
- Antigravity #29: useful HTTPS, export safety and retry PR; masked prompt uses existing REPL history, inline deprecated URI still retains credentials; generation retries can replay expensive POST after timeout. Review posted; hold for fix/CI.
- Antigravity #30: useful doctor; separate sample liveness from live readiness, validate capability flags, sanitize URLs and align local model config; review posted; hold for fix/CI. Shared CLI files should be rebased after #29.
- P0-02 and P1-05 still require staging migration and two-identity RLS/Auth tests; no production reset. Pending hardening: validation error masking for secret URI inputs, readiness/capability contract, consistent result-too-large mapping. Keep model provider P2-01 behind freeze and existing hosted inference disable.
