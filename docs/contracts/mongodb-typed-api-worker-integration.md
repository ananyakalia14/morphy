# MongoDB Typed API & Worker Integration Contract

- **Status:** Typed compiler (`mongo_policy.py`) + isolated `MongoDbAdapter` live-verified vs MongoDB `v8.0.40` (`pymongo 4.20.3`) in CI (`sql-policies`), **kept `unavailable` (`requires_typed_api_and_worker_integration`) in `registry.py`**.
- **Typed contract:** `backend/app/engine/adapters/contracts.py` (`MongoTypedJobPayload`, `MongoIntegrationContract`).

## Required Pre-Activation Gates (Codex Ownership)
1. **No raw SQL / no arbitrary pipelines:** API and worker must accept ONLY `MongoTypedJobPayload` (`job_kind="mongo_read_v1"`, `operation in {"list","count","group_count"}`), rejecting `$`-prefixed filter keys, dotted paths, null bytes, and nesting depth > 4.
2. **Worker job isolation:** Route `mongo_read_v1` through a dedicated typed worker handler (never the legacy SQL job claim path) and reauthorize `(org_id, database_id, policy_version, schema_snapshot_hash)` before execution.
3. **Read-only driver enforcement:** `collection.aggregate(...)` only with `allowDiskUse=False`, `maxTimeMS`, simple binary collation, `read`-only DB role (`insert`/`$out` denied `code: 13`), and strict runtime BSON scalar type guards (`require_runtime_bson_type_guards=True`).
4. **Remote TLS / SRV gate:** v1 remains strictly loopback-only (`loopback_only_v1=True`); remote TLS `verify-full` and approved CA/host allowlist design must be completed separately before any non-local deployment.
5. **Cancellation gap:** `supports_cancellation=False` truthfully reported (bounded by `maxTimeMS` and client wall deadline; explicit `killOp` support is future work).
