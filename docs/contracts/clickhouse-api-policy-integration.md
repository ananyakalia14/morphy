# ClickHouse Typed API & Policy Integration Contract

- **Status:** Adapter hardened & live-verified vs ClickHouse `24.8` in CI (`sql-policies`), **kept `unavailable` (`requires_sql_api_policy_integration`) in `registry.py`**.
- **Typed contract:** `backend/app/engine/adapters/contracts.py` (`ClickHousePolicyBinding`, `ClickHouseIntegrationContract`).

## Required Pre-Activation Gates (Codex Ownership)
1. Wire `compile_query(..., dialect="clickhouse")` and bind `ClickHousePolicyBinding` (`org_id`, `database_id`, `database_name`, `policy_version`, `schema_version`, `credential_hash`, `readonly_role_verified=True`).
2. Enforce `allow_system_schemas=False`, `allow_settings_override=False`, `allow_external_table_functions=False`.
3. Require TLS `verify-full` + explicit target host allowlist for all non-loopback targets; disallow HTTP redirects and env proxies.
4. Keep `reflect_schema()` capped at **4,096 columns** (`LIMIT 4097`) and `execute_readonly()` capped at `HARD_MAX_ROWS=1000`, `HARD_MAX_BYTES=2_000_000`, and `HARD_MAX_TIMEOUT_S=60s`.
5. Keep `X-ClickHouse-Query-Id` + `KILL QUERY WHERE query_id = {qid:String} ASYNC` cancellation verified under live load before enabling `supports_cancellation=True` in the public registry.
6. Reconcile `registry.py`'s `_PLANNED_CAPABILITIES["clickhouse"]` entry with `ClickHouseAdapter.get_capabilities()` only when the SQL API policy route is merged.
