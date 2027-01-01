# MORPHY Database Connector Compatibility & Certification Matrix

> All statuses below reflect **actual executed test results** across local Windows 11 (`Python 3.12.6`) and GitHub Actions Linux CI (`sql-policies`). Never mark a connector production-ready without a passing live authorization + CI gate.

| Connector | Registry Status | Auth / Policy Contract | Schema Discovery | Read-Only Enforcement | Cancellation / Timeout | Sensitivity Classification | Live Verified Environment |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **PostgreSQL** | **Available** | `compile_query()` + `row_rules` + TLS `verify-full` + host allowlist | `reflect()` + FK discovery | `READ ONLY` tx + `statement_timeout` + `lock_timeout` | `conn.terminate()` on cancel + timeout | Verified (`test_connector_sensitivity_matrix.py`) | PG **17** (CI `sql-policies`) |
| **MySQL** | **Available** | `compile_query()` (`BINARY` equality) + TLS + allowlist | `information_schema` + FK discovery | `READ ONLY` session + timeouts | Supported | Verified | MySQL **8.4** (CI `sql-policies`) |
| **MariaDB** | **Available** | `compile_query()` (`BINARY` equality) + TLS + allowlist | `information_schema` + FK discovery | `READ ONLY` session + timeouts | Supported | Verified | MariaDB **11.4** (CI `sql-policies`) |
| **SQLite / CSV** | **Available** | `compile_query()` + `csv-v1` TEXT/NULL semantics | `reflect_schema()` | SQLite authorizer + `PRAGMA query_only` | `set_progress_handler` | Verified (`500` rows mean `10.5 ms`) | Local Windows + CI |
| **Parquet** | **Available** *(via `requirements-parquet.txt`)* | Bounded `export_codec` + CSV formula protection | Arrow schema validated | In-memory import/export only | Bounded size (`10 MiB`) | Verified | Local Windows + CI |
| **DuckDB** | **Available** *(when `requirements-duckdb.txt` installed)* | `compile_query()` + path traversal isolation | `reflect_schema()` + FK discovery | `read_only=True`, no external access/extensions/secrets, AST gate | Interruptible | Verified (`test_duckdb_adapter.py`) | Local Windows + CI (`sql-policies`) |
| **ClickHouse** | **Unavailable** (`requires_sql_api_policy_integration`) | Standalone adapter complete (PR #54); AST gate blocks `SETTINGS`, `system.*`, `url`/`s3`/`file`/`remote` | Parameterized `system.columns` | HTTP `readonly=2` fixture + streaming caps | `X-ClickHouse-Query-Id` + `KILL QUERY` + stream abort | Verified (allowlist guard + classifier) | ClickHouse **24.8** (CI `sql-policies`, PR #54/#90) |
| **MongoDB** | **Unavailable** (`requires_typed_api_and_worker_integration`) | Standalone typed compiler & isolated adapter (PR #61); `$type` guards + `$literal` + grammar allowlist | Explicit server snapshot only (no sampling) | `read`-only role (`insert`/`$out` denied `code: 13`) | `False` (`maxTimeMS` bounded) | Verified (`test_connector_sensitivity_matrix.py`) | MongoDB **v8.0.40** + `pymongo 4.20.3` (CI `sql-policies`, PR #61/#90) |
| **Snowflake** | **Unavailable** (`not_implemented`) | Pending approved cloud sandbox | Not verified | Not verified | `False` | N/A | None |
| **BigQuery** | **Unavailable** (`not_implemented`) | Pending approved cloud sandbox | Not verified | Not verified | `False` | N/A | None |

## Known Limitations
- Local Docker Desktop daemon was unavailable on Windows during the 2026-12-31 / 2027-01-01 sessions; all live DB certifications ran in GitHub Actions `sql-policies`.
- `supports_pooling=False` truthfully reported across all adapters until shared pooling is implemented.
- MongoDB v1 intentionally restricts connections to explicit loopback CI fixtures (no remote TLS / Atlas SRV yet).
