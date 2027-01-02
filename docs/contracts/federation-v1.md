# P5-04 — Federation v1 and typed job envelope contract

Status: design and offline structural parser only; **not executable or deployed**.
Base: quota/source boundaries PR #59, job/result integration #53, adapter protocol #35.
P5-05 implementation owner: Antigravity. Durable/API security and rollout owner: ChatGPT/Codex.
MongoDB (#60) is independently scoped and must not be wired into this executor.

## 1. Scope and threat model

One authenticated actor, one organization, exactly two distinct source UUIDs,
one table per source, one INNER equijoin, explicit output columns. SQL sources
only after adapter-specific certification (start with disposable PostgreSQL
and CSV/SQLite; no MongoDB, ClickHouse, Snowflake or BigQuery by default).
No raw SQL/MQL supplied to federation, subqueries, arbitrary expressions,
cross joins, outer joins, implicit casts, functions, sorting, aggregates,
wildcards, or externally provided credential/path/host. No AI-generated
plan can become trusted merely by parsing. A model may propose an untrusted
draft later; no model is necessary for this v1.

Threats: cross-tenant references, hidden-column join inference, unauthorized rows,
credential substitution, stale approvals, policy/schema changes, unsupported
types/collations, fanout denial of service, partial results, cancellation races,
artifact leaks and SSRF. Treat every argument, source result and model output
as untrusted. Never join on a column the actor cannot independently read,
including columns omitted from the final projection. Source administrators
must explicitly enable federation for each involved source and join column;
normal QUERY_ONLY permission is necessary but not sufficient. No inferred
foreign-key joins. An organization cannot opt in on behalf of another.

## 2. Logical grammar and budgets

`backend/app/engine/federation/plan.py` is the reference strict structural
parser (not an authorization or execution engine). The exact JSON shape:

```json
{
  "version": 1,
  "left": {"database_id":"00000000-0000-4000-8000-000000000001","table":"orders"},
  "right":{"database_id":"00000000-0000-4000-8000-000000000002","table":"customers"},
  "join":{"left_column":"customer_id","right_column":"id","key_type":"int64"},
  "output":[{"side":"left","column":"amount","alias":"amount"},{"side":"right","column":"name","alias":"name"}],
  "limits":{"input_rows_per_source":500,"input_bytes_total":1000000,"output_rows":500,"output_bytes":1000000,"timeout_seconds":15}
}
```

All keys required, unknown keys forbidden at every nesting level. JSON decode
must reject duplicate keys and oversized bodies before parsing at the future
HTTP boundary. UUIDs canonical lowercase; simple ASCII identifiers only
(max 63 chars), output aliases unique case-insensitively. Table names are
unqualified names resolved in each credential's pinned schema; other
identifiers are unsupported pending a reviewed resolver. Max 16 outputs, no
duplicate source IDs. Structural digest is SHA-256 of sorted compact ASCII
JSON, domain-separated. It is not an authorization token and must not be
returned in public job metadata. Immutable parsed objects must round-trip
through the canonical representation; reject untyped dicts at the executor.

Hard ceilings: 999 input rows per source (allow one sentinel row within the
current adapter 1000-row ceiling), 2,000,000 bytes across both inputs,
1000 final rows, 2,000,000 final serialized bytes, 30s elapsed whole attempt.
An additional memory budget of 32 MiB per attempt and 1 concurrent attempt
per worker initially; use a killable isolated process or demonstrably bounded
representation. Retain lower configured limits. Account source bytes as they
arrive (not after join); account decoded memory and encoded output, including
headers, before insertion. Abort entire attempt on any overflow, timeout,
unproven truncation/completeness, malformed output or unsupported key type.
No silent LIMIT truncation: certify each source adapter can report complete
bounded input or detect overflow via a sentinel. If the adapter cannot prove
this, reject. Do not use COUNT then SELECT as a completeness proof.
No cross-source consistent snapshot is promised.

Join semantics: exact signed int64 (bool rejected, range checked) or exact
UTF-8 text bytes (strict UTF-8, no Unicode normalization, trimming, casefold
or locale). Reflected types must match; no float, decimal, date, nested,
binary or implicit coercion of join keys. A NULL key never matches.
Duplicate keys preserve multiplicity. Detect fanout before allocation using
checked counts and the final row limit. Validate returned row shape and each
value with a bounded codec; reject complex or unsupported values, NaN and
infinite floats. No ordering guarantee. Final aliases determine column order.
No spill, shared cache, filesystem temp files or external DuckDB access in v1.
Use a pure typed bounded hash join; if isolation/memory accounting cannot be
proven, do not enable it. Discard buffers on completion/error/cancel.
No partial results or per-source output API.

## 3. Prepare, approve, execute and deliver

1. Auth middleware resolves actor (never trust body actor). Confirm membership,
   both source IDs belong to same org, per-source federation grant, and
   requested join/output columns allowed. Fail uniformly without revealing
   which source exists; do not open unauthorized source connections.
2. Enforce actor/org quotas before reflection and before costly work. Future
   quota category(s) must charge two source reads per federation attempt and
   reserve one shared concurrency budget; no quota bypass on replay/retry.
3. Fresh per-source reflection using existing check_remote_uri/credential
   boundary. Derive positive projection = join key plus requested output
   columns. Build per-dialect internal SELECT with safe identifier construction,
   then existing compile_query enforces table/column access and ALL mandatory
   row rules. Do not interpolate a user string or fetch hidden columns;
   policy predicate fields are server-side only. Certify bounded complete
   execution separately from compiler's legacy row limit. Refuse unresolved
   types, unsupported dialects or policies rather than weakening them.
4. Prepare a server-owned snapshot: org, actor, logical plan, source IDs in
   left/right order, dialects, pinned schema, per-source policy digest, schema
   digest, keyed credential fingerprint, compiler version, source compiled
   plan hashes, federation-grant version and budgets. Hash canonical snapshot
   with dedicated federation domain; never expose credential hash or SQL.
   Recheck both source metadata under organization lock after reflection.
5. Explicit authenticated, single-use approval of that exact snapshot before
   enqueue (preview shows sources, join columns, output, limits and
   non-atomic snapshot warning; no rows). Server stores opaque random approval
   ID with actor, org, bound snapshot hash, expiry of at most 5 minutes; no
   approval by model/tool output. Consume atomically with enqueue,
   idempotency lookup and final locked recheck. Reject changed snapshot,
   revoked grant, other actor, expired/reused approval (exact authorized
   idempotency replay returns original job without consumption).
6. Worker claims fenced job (existing heartbeat/epoch/cancel semantics).
   Dispatch by typed kind; reauthorize every source before reading either,
   recompile from sealed logical plan, compare exact snapshot hashes and
   leases. Check live metadata again before each source read, after input
   reads and before final publication. Abort entire attempt if any source is
   revoked/stale/unavailable, lease lost or cancellation requested.
   Separate heartbeat connection; shared monotonic deadline never restarts
   between scans or join. Read-only credentials; allowlisted hosts, existing
   adapter TLS/SSRF/timeout controls. Always close both connections.
7. Only final bounded result enters existing private encrypted result
   reservation/publication protocol. Retain org/job/object/epoch AAD,
   monotonic fencing, uncertain-commit reconciliation and retention cleanup.
   Source intermediates stay within isolated attempt memory; never store
   or export them. Lock current org metadata and verify every source policy,
   grant and credential immediately before publication transaction.
8. Every job status/list/cancel/result/export/download must check actor,
   membership and ALL involved sources. Re-run source schema/plan validation
   for result access, then final locked metadata verification before returning
   bytes (same semantics as existing v2 result_api). No ownership bypass,
   no public URLs. First version disables federation exports until all-source
   authorization is integrated and tested. Source deletion must invalidate
   dependent job and enqueue artifact cleanup (including non-primary source).
   No guarantees about revocation after bytes have already been delivered.

## 4. Durable typed job contract (future migration, not this PR)

Existing query_jobs/database_id, policy_version, schema_version, job_auth
AAD and visible_job SQL are single-source. Do not overload the first source
or insert federated jobs into existing production queue before these changes.

- Add explicit job_kind discriminator (sql_v1 default for old rows,
  mongo_read_v1 reserved, federation_v1 disabled); all old rows preserve
  their current key/AAD/hash. Unknown kinds fail closed. A migration after
  015 (coordinate number with other work) introduces private job_sources
  with composite (org_id,job_id) FK and (org_id,database_id) FK, unique ordered
  role per job, immutable per-source digests/grant revision. Retain primary
  database_id for old compatibility only. Enforce exact two distinct source
  assignments atomically for federation in enqueue routine; no direct client
  grants; source deletion either atomically cascades **whole job** + existing
  cleanup triggers or marks terminal and revokes all access with durable cleanup.
  Never merely delete a source row and accidentally reduce authorization.
- Sealed envelope v2 uses new HKDF purpose/key version and domain-separated
  AES-GCM AAD containing org, actor, job kind, primary source and role-ordered
  source UUIDs. Bind unique job UUID as well (allocate server-side before
  encryption). No URI/credentials even inside sealed payload. Strict bounded
  tagged payload by kind, only logical input and approved snapshot; authenticate
  before parsing, reject unknown fields/versions and mixed kinds. Never reuse
  v1 decryption fallback for v2. Keep 128 KiB ciphertext bound.
- Bind plan_hash to complete snapshot; aggregate policy_version/schema_version
  use domain-separated ordered source vector digests; store individual full
  digests in source rows and compare against sealed snapshot on every use.
  Credentials use existing domain-separated keyed digest. Approval,
  idempotency, source rows, job record, audit committed atomically. No
  network calls while holding org lock; verify fresh reflected schema
  before lock and current control metadata within it.
- Worker capability gate: old workers must never claim new-kind jobs.
  Add version-aware claim/dispatch before permitting enqueue; reject missing
  executor, and ensure mixed-version deployments cannot dispatch new kinds.
  Worker auth interface needs separate typed variants (SQL AuthorizedExecution,
  mongo reserved, federation multi-source); no duck typing or SQL serialization
  shortcuts. Result access dispatch must use kind-aware ALL-source check.
- Proposed future routes (not registered): POST /api/v2/federation/prepare,
  POST /api/v2/federation/approvals, POST /api/v2/federation/jobs with
  Idempotency-Key; existing /api/v2/jobs/{id} for authorized status/cancel
  only after kind-aware rollout. Keep current v1/v2 SQL contract unchanged.
  New feature defaults off, forbidden on Vercel; local fixtures only first.
  No public OpenAPI changes until actual API implementation.

## 5. Work split and acceptance gates

A — implement offline pure executor/codec over fake preauthorized input
streams, no registry/API/DB changes; fuzz shape, integer boundary, NULL,
Unicode, duplicate fanout, memory/row/byte/deadline caps, cancel and cleanup.
Use strict typed parsed plan; explicitly distinguish validated shape from
authorized source plan. Test sentinel and incomplete stream rejection.
Next separate PR: disposable PostgreSQL + SQLite fixture bridge using
server-owned policy-filtered source readers; no real credentials or network
except numeric loopback. Tests prove masked join keys denied before connection,
row-rule AND pushdown, hidden field exclusion, exact join result and cleanup.

C — review codec/executor, then implement durable typed envelope, source
membership and grants, approval lifecycle, quotas, kind-aware job and result
access, migration and tests on disposable PostgreSQL. Add worker integration
only after typed envelope and adapter gates. No edits to frontend, model
pipeline, or production Supabase; no enabling feature flags in production.

Required integration negative cases: cross-org actor/source, missing/downgraded
membership, hidden output/key, denied federation grant, mismatched type,
altered plan/approval/envelope/AAD/order/source row, approval replay/expiry,
mixed-version worker, credential/schema/policy revocation at each checkpoint,
cancel/heartbeat loss before and during both reads/join/storage, stale epoch,
source deletion on both sides and retained result denial, idempotency race,
quota exhaustion, exact ceiling and cap+1, network allowlist rejection and
no sensitive logs. Positive tests: duplicate/null semantics, same tenant
only, fresh approval, two policy-filtered reads, one fenced encrypted final
artifact, actor-only read, SQL v1 backward compatibility, cleanup.
CI: full unit, live policy tests, race/integration and worker packaging;
security review of final combined diff. Production requires explicit owner
approval, staging migration/restore, runtime role separation and monitoring.
