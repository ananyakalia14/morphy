# Backend architecture and low-level contract (ChatGPT lead + Antigravity)

**Normative distinction:** legacy routes/RPCs below are present at the baseline; everything marked v2/proposed is a contract proposal to implement only in its roadmap phase. Before implementing, pin generated OpenAPI and migrate with additive changes. Do not replace the current engine with a greenfield app.

## HLD and deployment boundaries

```mermaid
flowchart LR
  Web[React Vite web on Vercel] --> API[FastAPI engine]
  CLI[Python CLI] --> API
  Web --> Auth[Supabase Auth and RLS Data API]
  CLI --> Auth
  API --> Auth
  API --> CP[(Supabase control plane)]
  API --> Policy[Identity and deterministic SQL policy compiler]
  Policy --> Workers[Bounded execution: sync v1 / worker v2]
  Workers --> PG[(PostgreSQL)]
  Workers --> My[(MySQL and MariaDB)]
  Workers --> CSV[(CSV SQLite / optional Parquet)]
  API -. local only .-> Models[Local model gateway / three model roles]
  API -. optional .-> Redis[(Redis draft and schema cache)]
  CP -. proposed .-> Jobs[Durable job records and leases]
  Jobs -. proposed .-> Workers
  Workers -. proposed .-> Result[(Private encrypted result objects)]
  CP --> Audit[Audit log and optional outbox stream]
  Workers -. proposed .-> Fed[Federation and analytical adapter]
  Fed -. proposed .-> Future[(Additional certified sources)]
```

- Vercel web proxy /api to engine; dev Vite proxy to localhost:8000. Use same Supabase identity across clients, not separate auth systems.
- Supabase Auth handles sessions, confirmation, OAuth (verify), profile Storage; PostgreSQL handles control-plane metadata/RLS. Secrets in morphy_private, never exposed to clients. Source DBs are separate read-only accounts; source data generally remains at source except encrypted imports/results.
- Vercel engine v1 remains stateless and model-disabled by default. Persistent job worker, Redis, object store are target components; deploy to an approved persistent environment, not a background thread inside serverless requests. No remote inference until authorized.
- Trust zones: untrusted browser/CLI/model; authenticated API; private control plane and worker; allowlisted source endpoints. User-supplied SQL/questions/files are untrusted. No model permission decisions.

## Current modules and target ownership
| Existing path | Role / target change | Owner |
|---|---|---|
| backend/app/main.py | synthetic sample routes and app mounting; preserve | C |
| engine/api.py | identity(), authorized_target(), require_admin(), schema/connect/import/generate/query/render_panel; v2 routers extracted behind compatibility | C |
| engine/security.py | AES-GCM, check_uri, compile_query AST/source policy; preserve and extend guarded dialects | C |
| engine/postgres.py, mysql.py, imported.py | remote connectors, import parsing/SQLite; introduce adapter protocol | A under C review |
| engine/nl2sql.py | select_context, Glossary.restore, draft; provider interface | C |
| engine/retrieval.py, vector_search.py, cache.py | lexical/semantic graph selection, optional Redis, reranker | C |
| engine/audit_worker.py | existing stream publisher; operational validation | A/C |
| engine/config.py | flags and server settings; explicit disabled mode | C |
| migrations/001–008 | current control plane, RLS, policies, lifecycle, audit outbox, restored tables | C |
| proposed engine/jobs/, adapters/, results/, catalog/ | new modules, C owns API/policy/catalog and A owns worker/adapter/storage implementation | C/A |

Suggested package split (not a mandated mass move): engine/contracts.py (Pydantic), engine/catalog/{service,repository}.py, engine/jobs/{routes,service,repository,state,worker}.py, engine/adapters/{base,postgres,mysql,sqlite,duckdb}.py, engine/results/{manifest,store}.py, engine/models/{provider,retriever,reranker,router}.py. Extract only with tests and legacy import compatibility.

## Existing HTTP API (keep backward compatibility)
Base /api on web or engine. Bearer Supabase access token required for live engine routes; sample routes are synthetic and separate. See [API.md](../API.md) for normative details.
| Method & exact path | Body | Success / meaning |
|---|---|---|
| GET /api/health | — | sample health, not readiness of every service |
| GET /api/engine/health | — | control-plane readiness, 503 if unavailable |
| GET /api/sample/schema | — | synthetic schema + examples |
| POST /api/sample/generate | question | curated synthetic SQL |
| POST /api/sample/ask | question | free-form local model (disabled hosted) |
| POST /api/sample/query | sql | synthetic filtered results |
| PUT /api/engine/databases/{database_id}/connection | {uri:string} | status, tables, schema; admin only, no data grant |
| PUT /api/engine/databases/{database_id}/import | raw UTF-8 CSV or optional application/vnd.apache.parquet | records schema/count; admin only; 1 MB cap |
| GET /api/engine/databases/{database_id}/schema | — | dialect, policy-filtered tables/columns/types, optional question_examples |
| POST /api/engine/databases/{database_id}/generate | {question,include_clarification?,require_template?} | {sql,provider,requires_execution,attempts,cache} or opt-in clarification |
| POST /api/engine/databases/{database_id}/query | {sql} | {columns,rows,row_count,sql,elapsed_ms} |
| POST /api/engine/dashboards/{dashboard_id}/panels/{query_id}/render | no body | same query result shape, stored SQL only; VIEW_ONLY allowed if visible |

Legacy grant modes NONE/VIEW_ONLY/QUERY_ONLY/SCHEMA_EDIT: query/schema/generate require explicit QUERY_ONLY or SCHEMA_EDIT; admin is not automatically a data grant. VIEW_ONLY sees allowed shared definitions and renders visible panels only. Error field detail; 401 sign in, 403 denied, 404 unavailable object, 409 conflict/setup, 413 size, 422 validation/unsupported NL, 502 database failure, 503 unavailable. No blind execution retries.
Legacy samples: POST generate with {"question":"average age by city","include_clarification":true}; a clarification response may be {"kind":"clarification","message":"...","choices":[{"column":"city","question":"..."}]}. Re-submit exact choice with require_template:true, then display generated SQL and explicitly POST query after user action. Never automatically execute a draft. Results preserve null and typed cells.

### Supabase control plane (existing)
Use signed-in Supabase JS or CLI client; RPC names and arguments pinned from migrations: claim_profile(handle,full_name,avatar?), username_available(handle), find_people(prefix), org_people(o), create_workspace(title), create_role(o,title), invite_person(o,person,r), accept_invitation(inv), set_member_role(o,person,r), transfer_owner(o,person), register_database(o,title,engine), save_permission(o,d,r,person,level,cols,rules), effective_permission(d), update_profile(full_name,avatar), revoke_invitation(inv). Confirm return shapes from actual migration/runtime before mock generation. Avatar path must be caller UUID/profile.webp, not arbitrary URL. Read current profiles, orgs, memberships, roles, invitations, target_databases, database_permissions, audit_events via RLS. No direct writes to identity/permission tables; use RPC.
Existing saved_queries and dashboards Data API CRUD, author-scoped; optimistic revision filters for edits and deletes, same database for panels, shared definitions separate from shared queries, current viewer policy at render. No duplicate REST wrapper in P1; adapt via client service. See [DASHBOARDS.md](../DASHBOARDS.md). Existing panel primary key dashboard_id/query_id, preserve.

## Proposed v2 HTTP contract (freeze in P3/P4 before code)
Prefix /api/v2, standard Authorization bearer; path organization/source identifiers are untrusted. All API resource lookup binds actor + org + current permission. IDs UUID; timestamps UTC ISO-8601. Default cursor pagination limit 25 max 100, opaque cursor bound to tenant/filters. Read requests do not expose raw secret URI, internal DSN, unrestricted metadata.
| Method & route | Request | Response/status | Auth |
|---|---|---|---|
| GET /api/v2/capabilities | — | 200 {api_version, models:{enabled,mode,providers}, sources:[{dialect,available,reason}], limits, flags} | session (public sanitized separately) |
| GET /api/v2/ready | — | 200/503 {control_plane,queue,models,storage}; no DSNs | sanitized public / detailed operator |
| GET /api/v2/orgs/{org_id}/sources | cursor,limit | {items,next_cursor} | current member + permitted sources |
| POST /api/v2/orgs/{org_id}/sources | {name,dialect} | 201 {id,status} | admin |
| POST /api/v2/orgs/{org_id}/sources/{source_id}/test | {connection:uri} or existing credential reference | {ok,latency_ms,error_code,safe_hint}; no returned credentials | admin |
| PUT /api/v2/orgs/{org_id}/sources/{source_id}/connection | {uri} | {id,status,schema_version} | admin |
| PUT /api/v2/orgs/{org_id}/sources/{source_id}/import | raw CSV/Parquet; capability-specific limit | {id,status,schema_version} | admin |
| POST /api/v2/orgs/{org_id}/sources/{source_id}/schema/refresh | {expected_version?} | {schema_version,refreshed_at} or 202 job | admin + explicit catalog access |
| GET /api/v2/orgs/{org_id}/sources/{source_id}/schema | cursor,search? | allowed schema snapshot | query grant |
| GET /api/v2/orgs/{org_id}/catalog/search | q, source_id?, cursor | matching permitted tables/columns/metrics | query grant on each |
| GET /api/v2/orgs/{org_id}/metrics | cursor,source_id? | allowed definitions + versions | explicit source grants |
| POST /api/v2/orgs/{org_id}/metrics | {name,description,expression,source_id,dimensions,expected_schema_version} | 201 {id,revision} | governed catalog admin + policy |
| PATCH /api/v2/orgs/{org_id}/metrics/{metric_id} | allowed fields,expected_revision | updated or 409 | same |
| DELETE /api/v2/orgs/{org_id}/metrics/{metric_id} | expected_revision | retire, not hard delete history | same |
| POST /api/v2/orgs/{org_id}/drafts | {source_ids,question?,sql?,mode,require_template?}; exactly one input | 201 draft or 202 generating job; clarification variant | query grants |
| GET /api/v2/orgs/{org_id}/drafts/{draft_id} | — | 200 {state,sql,plan_hash,policy_version,schema_versions,provider,expires_at,choices?} | owner + current grants |
| POST /api/v2/orgs/{org_id}/drafts/{draft_id}/validate | {edited_sql?,expected_plan_hash} | 200 validated draft or 422; new hash if edited | owner + grants |
| POST /api/v2/orgs/{org_id}/jobs | {draft_id,plan_hash,acknowledged:true}; Idempotency-Key | 202 {job_id,state,status_url} | current grants, approval enforced |
| GET /api/v2/orgs/{org_id}/jobs | cursor,state?,source_id? | actor's jobs, authorized admin metadata only | member |
| GET /api/v2/orgs/{org_id}/jobs/{job_id} | — | {id,state,created_at,updated_at,stage,error?,result_available,plan_hash} | owner + current scope |
| POST /api/v2/orgs/{org_id}/jobs/{job_id}/approve | {plan_hash,expected_revision} | transition or 409 | authorized approver, policy as configured |
| POST /api/v2/orgs/{org_id}/jobs/{job_id}/cancel | {expected_revision?} | 202/200 idempotent | actor/authorized operator |
| GET /api/v2/orgs/{org_id}/jobs/{job_id}/result | cursor?,limit? | {columns:[{name,type}],rows,next_cursor,row_count,truncated,elapsed_ms,provenance} | actor + current policy |
| POST /api/v2/orgs/{org_id}/jobs/{job_id}/exports | {format:"csv" or "json"} | 201/202 {export_id,expires_at,state} | actor + export grant |
| GET /api/v2/orgs/{org_id}/exports/{export_id} | — | metadata or authenticated download stream; no public object | actor + current policy |
| GET /api/v2/orgs/{org_id}/audit | cursor, action?,from?,to? | metadata only, scoped | admin/auditor |
| GET /api/v2/orgs/{org_id}/dashboards/{id}/layout | — | {revision,panels:[...]} | visible dashboard |
| PUT /api/v2/orgs/{org_id}/dashboards/{id}/layout | {expected_revision,panels:[{query_id,position,chart_type,config}]} | {revision,panels} or 409 | author + current grant |
| POST /api/v2/orgs/{org_id}/dashboards/{id}/panels/{query_id}/render | — | query result or 202 job | current viewer grants, stored SQL only |

P3 uses legacy routes and additive layout/catalog contracts as ready. P4 jobs initially single-source, P5 multi-source. No v2 source deletion until retention, references, ownership and backup policy explicitly approved. Reject invalid IDs without leaking cross-tenant existence. API docs and clients agree on status codes, nullability and JSON shape.

### Proposed response examples and errors
Capabilities: {"api_version":"2","models":{"enabled":false,"mode":"disabled","providers":[]},"sources":[{"dialect":"postgres","available":true},{"dialect":"snowflake","available":false,"reason":"not_configured"}],"limits":{"max_rows":1000,"max_bytes":2000000},"flags":{"async_jobs":false,"federation":false}}. Limits must reflect actual runtime (legacy 2 MB cap; verify exact byte interpretation).
Draft input {"source_ids":["<uuid>"],"question":"Count orders by status","mode":"auto"}. Response {"id":"<uuid>","state":"validated","sql":"SELECT status, COUNT(*) FROM orders GROUP BY status","plan_hash":"<sha256>","policy_version":7,"provider":"morphy-template","requires_execution":true,"expires_at":"<UTC>"}. Example is synthetic. A draft is not authorization to execute. Changed SQL or policy invalidates approval.
Job create requires explicit user's click/CLI confirmation. Idempotency scope = actor, org, key; same canonical request returns same job, different payload yields 409. Store key hash, expiration, original request hash. Avoid retrying non-idempotent legacy execution. Egress/download must re-check access.
v2 error: {"error":{"code":"POLICY_DENIED","message":"Your access changed. Refresh permissions.","request_id":"<uuid>","retryable":false}}. Keep legacy detail. Codes AUTH_REQUIRED 401, POLICY_DENIED 403, NOT_FOUND 404, REVISION_CONFLICT/PLAN_STALE/IDEMPOTENCY_CONFLICT 409, LIMIT_EXCEEDED 413, INVALID_SQL/INFERENCE_DISABLED/AMBIGUOUS_QUERY 422, RATE_LIMITED 429, SOURCE_UNAVAILABLE 502, SERVICE_UNAVAILABLE 503. Clarification is a successful draft state; unsupported templates return 422. Never include stacktrace or driver credentials.

## LLD: governed query sequence

```mermaid
sequenceDiagram
  actor U as Web or CLI
  participant E as FastAPI
  participant A as Supabase Auth/control
  participant P as Policy and catalog
  participant M as Local model pipeline (optional)
  participant W as Worker / executor
  participant D as Read-only database
  U->>E: bearer + source id + question or SQL
  E->>A: verify session and membership
  E->>P: effective role/user intersection and permitted schema
  alt SQL or deterministic template
    P-->>E: candidate
  else inference enabled locally
    E->>M: permitted masked schema and question
    M-->>E: untrusted draft
  else unsupported hosted NL
    E-->>U: 422 actionable error
  end
  E->>P: restore and AST validate, apply scope policies
  E-->>U: draft / clarification (no execution)
  U->>E: review and explicitly execute, or approve job hash
  E->>A: reauthorize current actor/policy
  E->>W: validated plan + bounds
  W->>A: reauthorize at claim for async
  W->>D: read-only governed query
  D-->>W: bounded result
  W->>A: audit outcome and result manifest
  E-->>U: result only after current access check
```
Existing v1 compiles on live execution, and generation validates draft; preserve that behavior. Model never sees credentials, raw rows, unrestricted schema or executes SQL. For v2 canonical plan includes source IDs, AST hash, dialect/schema/policy version, limits and approval mode. Recompile at execution; treat changes as stale, require fresh draft/approval. Never trust compiled SQL from browser.

### Job state machine (proposed)
Draft: GENERATING → CLARIFICATION_REQUIRED / VALIDATED / FAILED / EXPIRED. Editing creates revision/new hash. Job: CREATED → AWAITING_APPROVAL (if elevated cost) or QUEUED → RUNNING → SUCCEEDED / FAILED / TIMED_OUT / CANCELLED / STALE; CANCEL_REQUESTED from queued/running until worker confirms cancellation. Terminal states immutable; a retry is bounded same job attempt with fresh authorization; no retry after policy denial or user cancel. Explicit SQL submission is baseline approval; elevated approval only if policy requires. A transaction claims one queued job (FOR UPDATE SKIP LOCKED), increments attempt, sets lease owner/expiry and heartbeat; use fencing token CAS for result publication. If worker crashes lease expires; recover only idempotent read executions with max attempts, check cancellation and policy each time. PostgreSQL jobs are durable truth; Redis can signal wakeups. Worker service identity scoped to claim/lease, no global bypass. For long query recheck policy before result and export, revoke stale results. Job cancellation is best effort until source confirms; set source timeout and close session. 
### Logical schema additions (proposed; no destructive migration)
Existing auth.users → profiles, organizations → roles/memberships/invitations/target_databases; target_databases → database_permissions, private connection_secrets, saved_queries, dashboards/panels; audit_events + private outbox. Migration 008 restoration leaves historical orphan metadata unresolved. Preserve all existing rows.
- schema_snapshots(id,org_id,source_id,version,hash,created_at,metadata JSONB private), catalog_entries(id,snapshot_id,kind,canonical_name,description,sensitivity,metadata), metric_definitions(id,org_id,source_id,revision,expression,dimensions,schema_version,retired_at); query-visible projection filtered by current policy. Catalog internal raw identifiers private.
- policy_versions(id,org_id,source_id,version,policy_hash,created_at), immutable snapshot with effective policy fingerprint per actor/role; policy revision increment transactionally with grants; use version plus actor snapshot, not version alone.
- query_drafts(id,org_id,actor_id,source_ids,input_type,state,sql_text,plan_hash,policy_fingerprint,schema_versions,provider,revision,expires_at), avoid storing raw question unless approved and retention defined.
- query_jobs(id,org_id,actor_id,draft_id,plan_hash,policy_fingerprint,status,revision,attempt,lease_owner,lease_until,fencing_token,created_at,finished_at,error_code), job_sources(job_id,source_id,policy/schema versions), idempotency records unique actor+org+key, job_events(job_id,seq,event_type,created_at,safe_meta).
- result_manifests(id,org_id,job_id,actor_id,object_key,content_hash,row_count,bytes,policy_fingerprint,expires_at), exports(id,manifest_id,actor_id,format,expires_at,object_key), private storage object keys not exposed. Do not over-retain rows; default expiring result retention configurable, owner agrees policy.
- dashboard layout addition: chart_type, typed config and position; revision on dashboard; keep existing composite references/cross-database guards.
- Index on org_id + actor_id + created_at, source_id/version, job status + lease_until, manifest expiry; unique constraints, FK pairs tying org/source, revision CAS; no broad SECURITY DEFINER unless minimal search_path and grants reviewed. RLS tests for every policy and private schema access. Backfill via versioned migrations on staging copy; never disable RLS or purge legacy rows.

## Adapter interface and policy boundaries
Adapter capabilities: dialect, reflect_allowed, test_connection, validate_plan, execute_readonly, cancel, close; typed ResultChunk/ColumnDescriptor, bounded statement/deadline/row+bytes, no connection material on result. Separate credential resolver from execution. Preserve allowlist, DNS/IP validation and verified TLS for remote targets; reject arbitrary cloud metadata/loopback/private paths unless explicitly provisioned in approved private connector config; defend rebinding by validated destination, no unrestricted redirects; remote dedicated SELECT-only identities. Existing local fixture loopback is explicit exception. New adapters certify AST support, unsupported functions/DDL/DML, quoted identifiers, CTE/correlated/subquery, set operations, type/collation semantics and result limits. Mongo read-only aggregation needs its own compiler, not unsafe SQL-to-pipeline pass-through. Federation filters each source BEFORE joins, requires all grants, approved join keys, bounded rows/bytes/time, no unrestricted intermediate outputs, no cross-tenant joins.
Current limits: live 1,000 rows / 2 MB, PG 10s statement, CSV 1 MB upload/20k rows/64 columns/16KB field, 32 scopes/12 physical references, up to 3 model attempts. Keep unless benchmark and approved contract change. Never silently raise limits.

## Test and deployment plan
- C: unit tests for compile_query and access (role/user intersection, hidden star columns, OR widening, set ops, mutation and unsafe functions, prompt injection, cache poisoning); API 401/403/404, invalid UUID, oversized inputs, wrong source/tenant, auth expiry. P0 current pytest; CI matrix in .github/workflows/checks.yml. 
- A: adapter real integration disposable DB, TLS failure, timeout/cancel, connection release; worker lease race/crash, no duplicate result, retry cutoff, storage expiry, CLI integration; fixtures not customer data.
- C/L: e2e sign-in/profile/org/permissions/connect/schema/SQL/dashboard render, two accounts with distinct row filters, permission revoke after draft and after result. Verify disabled model hosted; sample isolated. No production load testing until authorized.
- Observability: request ID/trace ID, route status, stage duration, queue age, retry attempts, model/provider version, tokens if known, row counts/truncation, audit event id. Never log raw rows, URI, token, prompt/SQL literals by default. Metrics baseline then set SLO. Proposed starter targets: p95 health < 500ms warm and single-source bounded SQL < 2s on fixed fixture (exclude network cold starts, report separately); zero unauthorized rows. No claims until measured.
- Environments: local .local/ and .env.local, staging isolated Supabase+fixtures, production current Vercel web/engine. Server vars MORPHY_SUPABASE_URL, MORPHY_SUPABASE_PUBLIC_KEY, MORPHY_CONTROL_DSN, MORPHY_ENCRYPTION_KEY, MORPHY_TARGET_HOSTS, MORPHY_OLLAMA_URL/MODEL, MORPHY_INFERENCE_ENABLED=0 hosted, MORPHY_EMBEDDINGS, MORPHY_REDIS_URL/SEMANTIC, MORPHY_AUDIT_REDIS_URL. Only client-safe VITE values from frontend/.env.example. Proposed worker/queue/storage variables document in .env.example without values. Rotate encryption keys with key version, migration/backups and re-encryption in staging; no secrets in Git.
- Deploy changes backward compatible: contract snapshot → migrations on staging → engine/worker preview → web/CLI preview → tests → approved production migrations and engine → web/CLI. New features disabled by default; rollback application versions by deployment, preserve additive schema, no destructive rollback. Keep live health and smoke checks, audit/worker recovery runbook.
