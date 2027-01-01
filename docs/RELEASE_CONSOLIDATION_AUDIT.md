# MORPHY Release Consolidation Audit

- **Date:** 2026-12-31
- **Base inspected:** `origin/engine/workspace-provider-settings` (PR #89 @ `9486ff0`)

## 1. Migration Ordering (`001`–`024`)

Verified strictly sequential and additive across PRs #86–#89 — zero collisions:
- `001`–`008`: core control plane, live engine, saved queries, dashboards, lifecycle, trigger, audit outbox, control-plane restore.
- `009`: **intentionally reserved** for legacy PR #23 (`engine/platform-operations`).
- `010`–`015`: jobs/manifests, exports, retention, artifact reservations, API quotas, extended quotas.
- `016`–`023`: typed job sources, federation approvals, legacy SQL kind isolation, weighted quotas, prepared snapshots, atomic enqueue, worker claim, membership invalidation.
- `024`: `workspace_ai_provider` (PR #89).

## 2. PR Stack & Status

- **PR #86** (`engine/federation-staging-release-candidate` → `main`): `CLEAN` (draft).
- **PR #87** (`engine/hosted-provider-benchmark` → `#86`): `CLEAN` (draft).
- **PR #88** (`engine/mcp-local-alpha` → `#87`): `UNSTABLE` (solely GitHub macOS 3.11 runner queue cancellation; all other checks green).
- **PR #89** (`engine/workspace-provider-settings` → `#88`): `CLEAN` (draft).
- **PR #90** (`test/mcp-cli-interop` → `#89`): `CLEAN` (all checks green incl. macOS 3.11/3.12).
- **PR #91** (`engine/sensitivity-classifier` → `#89`): standalone local classifier + synthetic multi-domain fixtures + connector validation matrix.

## 3. Superseded / Conflicting PRs & Intentional Seams

- **PR #22** (`engine/local-duckdb`, `DIRTY`): superseded by `#39` (already inside `#86`). Recommend closing without merge.
- **PR #23** (`engine/platform-operations`, `DIRTY`): collides with `008_restore_missing_control_plane.sql`. Rebase onto `009_` if still wanted.
- **Intentional coexistence seams (not accidental bugs):**
  - `postgres.py`, `mysql.py`, `imported.py` vs `adapters/{postgres,mysql,sqlite_csv}.py` (v1 route compatibility while adapters conform to unified protocol).
  - `evaluate.py` → `evaluate_guarded.py` → `evaluate_guarded_offline.py` → `evaluate_hosted.py` (layered evaluators).
- **Unstable PRs due solely to macOS runner queue cancellations:** `#88`, `#79`, `#71`, `#64`, `#60`.

## 4. Dependency Hygiene

- Core `backend/requirements.txt` unchanged (zero new core dependencies).
- Optional extras cleanly separated: `requirements-parquet.txt`, `requirements-duckdb.txt`, `requirements-mongodb.txt`, `requirements-mcp.txt`.
- Connectors without approved production authorization (`clickhouse`, `mongodb`) remain **unavailable** in the production registry.
