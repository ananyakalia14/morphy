# P4-03 - Job management API and server reauthorization

Status: local opt-in, not deployed. Depends on PR #45 (migration 010).
The v1 routes are unchanged. Set MORPHY_JOBS_ENABLED=1 only on a disposable
local deployment with migration 010 and a configured control DSN. Vercel
always disables this surface. Never run the worker until #35/#43/#46 and
this contract are integrated and tested together.

## Routes

- POST /api/v2/jobs: JSON org_id, database_id, sql (explicit approved read SQL),
  optional max_result_bytes (1..10485760), required Idempotency-Key header
  (8..128 printable non-space ASCII). 202 returns scoped job metadata.
  Same valid request and key returns original job; incompatible request 409.
- GET /api/v2/jobs?org_id=UUID&limit=50&offset=0: bounded actor-owned list,
  default 50 max 100, maximum offset 1000.
- GET /api/v2/jobs/{job_id}?org_id=UUID: job metadata if presently authorized.
- POST /api/v2/jobs/{job_id}/cancel?org_id=UUID: scoped idempotent cancellation,
  returns latest state; terminal jobs are not changed.

All require existing verified Supabase identity. Actor is never accepted from
the body. Current membership/effective QUERY_ONLY or SCHEMA_EDIT policy gates
every request. Foreign/nonexistent/revoked jobs are indistinguishable (404).
SQL validation failures return redacted 422. Source/policy changes during
submission return 409. Feature is disabled by default (503). No public
response contains SQL, credentials, hashes, storage keys or worker identity.

## Reauthorization and payload

Submission reflects the current source, compiles original SQL through the
production policy compiler, calculates canonical policy/schema SHA-256 and
adapter plan-v2 digest, and rechecks policy and credentials under the org lock
before enqueueing. Job ciphertext encrypts only original SQL and a keyed
credential fingerprint, using AES-GCM with a domain-separated HKDF secret
derived from the existing 32-byte engine master key. AAD binds org/source/actor.
Idempotency and request HMACs use independent derived keys.
The source URI or imported CSV is never persisted in the job payload.

WorkerReauthorizer.authorize(job) matches PR #46 protocol. It checks current
membership and policy, decrypts the envelope, compares credential fingerprint,
reflects/recompiles original SQL against live schema and checks all three
digests. It returns a fresh adapter, bound credential lease, compiled plan
and bounded execution limits. Adapter imports are lazy to keep this PR
independent from #35 and #46. Do not call with a raw user-created JobRecord.
Credential or policy changes fail closed. The worker must repeat verification
immediately before publication (after upload) and prevent a policy race at
the publication boundary; the current worker integration and authenticated
download path remain outstanding. Metadata reads return no results.

## Testing and remaining gates

Run backend tests/test_jobs_api.py with MORPHY_INTEGRATION_DSN pointing only
to a disposable migrated PostgreSQL instance. Tests cover encrypted payload
binding, default-off behavior, real submission/replay/conflict, blocked
columns, status/list, cross-user cancellation, cancellation, revocation and
recompilation. CI runs this test in the PostgreSQL integration job.

No rate/quota tuning, result/download API, retention job, production worker
deployment or hosted inference is included. Independent worker and adapter
PRs must be combined with this branch and tested on PostgreSQL/MySQL/CSV;
the live HTTP test uses a synthetic CSV in disposable PostgreSQL.
