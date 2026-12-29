# P4-01 / P5-02 - durable job and private result contract

Status: approved design with amendments; migration 010 in draft review.
Do not deploy or use production data until CI and live integration pass.
Migration 009 is deliberately reserved for the old platform-operations PR #23,
which currently collides with migration 008 and needs a separate rebase.

## Ownership

ChatGPT: migration, state transitions, API/repository, reauthorization,
idempotency, auditing, download authorization. Antigravity: worker loop,
adapter execution, encrypted storage, cleanup, integration/race tests.
No frontend or production Supabase changes.

## Database contract

The authoritative DDL is migrations/010_query_jobs_result_manifests.sql.
Both tables are in morphy_private; RLS is enabled without client policies.
Direct DB functions are invoker-only, no PUBLIC/anon/authenticated/service_role
grants. Only the trusted backend/worker DB owner may call them pending a
dedicated least-privilege runtime role. Never expose the DSN to clients.

query_jobs: UUID id/org_id/database_id/actor_id, SHA-256 hex plan_hash,
policy_version, schema_version, request_hash and idempotency_key_hash,
encrypted request_ciphertext and key_version; state, attempt, max_attempts,
monotonic bigint lease_epoch, worker_id UUID, lease_expires_at, cancel_requested,
max_result_bytes, redacted error_code, created_at, available_at, updated_at,
finished_at. No credentials are persisted. actor_id is an immutable historical
identifier without a profile FK so account deletion is not blocked; membership
and current permissions must be checked again before execution and reads.
The composite org/source FK prevents cross-tenant source assignment.

Result manifests: job_id primary key, org_id FK, lease_epoch, opaque unique
object_key, plaintext_sha256 and ciphertext_sha256, plaintext_bytes,
ciphertext_bytes, content_type, key_version, created_at, expires_at.
One manifest per successful job. Neither SQL nor object keys are included in
public API responses. Expired results are not downloadable.

Idempotency is integrated into query_jobs, not a separate idempotency_keys
table: unique (org_id, actor_id, idempotency_key_hash), with request_hash
comparison and source check. Use keyed HMAC-SHA256 on a canonical server-side
request and key rather than exposing raw keys or guessable payload hashes.
Same request returns original job; different request gives HTTP 409. Replay
is authorized again. Maintain job/idempotency metadata for a proposed 7 days,
subject to tenant deletion and retention policy (purge implementation pending).

## Worker-facing SQL transitions

All calls use parameterized SQL and return a row or boolean, not a raw error.
Use a new UUID for each worker instance. Do not reuse workers across restarts.
- enqueue_query_job(o,d,a,idem,req,payload,kv,plan,policy,schema_hash,byte_limit)
- claim_query_job(w): zero/one job; SKIP LOCKED; attempt + 1 and epoch + 1.
- heartbeat_query_job(jid,w,epoch): false means cancel/lost/expired; interrupt now.
- cancel_query_job(jid,o,a): actor-scoped. Queued cancels immediately; running
  sets cancel_requested. API must independently resolve current identity.
- fail_query_job(jid,w,epoch,code): fenced, cancel wins, only ADAPTER_UNAVAILABLE
  retries. 2/4s backoff; max attempts 3 total. All other errors terminal.
- publish_query_result(jid,w,epoch,obj,plain_sha,cipher_sha,plain_bytes,
  cipher_bytes,mime,kv,expiry): publish and success atomically; false on stale
  or cancelled lease; rejects oversized or malformed manifests.
- reclaim_query_jobs(): bounded batch of at most 100 expired running jobs;
  cancel or fail exhausted jobs; otherwise requeue.

Lease TTL 30s; heartbeat every 10s using a separate connection, never block on
adapter calls. Keep heartbeating while uploading. Fail closed if heartbeat
fails or DB goes away, interrupt the adapter. Expired leases cannot revive.
Cancel and publication serialize on the same row: whichever commits first
wins; a cancelled job never publishes. Do not count lease epochs as retries.
PostgreSQL polling is mandatory; Redis wakeups are optional.
A worker may execute again after crash (at-least-once execution), but only
one successful fenced publication is possible. Do not promise exactly-once
external execution. No write-capable source operations are allowed.

Before execution: retrieve current membership/effective policy, source and
credentials, fresh reflected schema, recompile and compare plan, policy and
schema fingerprints. Never trust client-supplied versions. Use full canonical
SHA-256 digests for policy and schema; adapter PR #35 currently types these as
optional integers: coordinate a follow-up adapter change to str|None and
hash the full digest into CompiledPlan. No truncation to int or trusting stale
stored versions. Recheck before publication and every metadata/download access.
Policy/schema/credential changes or revocation fail closed. API and
reauthorization services are not implemented by this migration.

## Storage amendments

Worker preallocates a random unique lowercase UUID object key
results/<uuid>.enc BEFORE constructing AAD. Use UTF-8 compact canonical JSON
array ["morphy-result-v1", org_uuid, job_uuid, object_key, lease_epoch] as AAD
(no whitespace, ASCII lowercase canonical UUIDs). Supply object_key explicitly
to put_encrypted; store must never silently choose a different key. Include
key_version in authenticated metadata / derive correct key from trusted keyring.
AES-256-GCM random 96-bit nonce; serialize nonce || ciphertext || 16-byte tag.
Separate SHA-256 digests of exact plaintext and complete encrypted blob,
verify both plus GCM authentication on read. 10 MiB plaintext cap (lower per
job); ciphertext cap 10 MiB + 28 bytes. Bound buffers before encryption/read
and use atomic local write with symlink-safe containment. Never log data,
credentials, keys, AAD with user-supplied material or raw driver errors.
Use fresh object key per attempt; no overwrites; 24h max TTL. No public URLs
or unauthenticated signed URLs. On stale publication/cancel delete only that
attempt's unpublished object. If DB commit outcome is uncertain, reconcile
manifest by job/epoch/object key before deleting; NEVER delete committed data.
Retention cleanup must delete storage object before manifest removal, safely
retry on failure, and discover orphan/expired ciphertext even after tenant
or source cascade. Do not purge in-flight nonexpired objects.
CSV exports formula-safe by default; raw mode not authorized yet (requires
explicit API semantics, permission and audit). Start JSON only; CSV/Parquet
require independent encoding/size tests.

## Gates

SQL transaction tests: tests/query-jobs.sql. Run after every migration on
disposable PostgreSQL. CI verifies private grants and state transitions.
Still needed: simultaneous multi-connection claim and idempotency tests,
live adapter cancellation, revocation between enqueue/claim/publish/read,
storage failure and uncertain commit recovery, expiry/orphan cleanup, key
rotation and HTTP cross-tenant authorization. Audit events for enqueue,
worker fail/retry and success exist; cancellation/recovery/read audits
and runtime role separation remain API/repository work.

API follows additive v2 (create/status/cancel/results), v1 untouched.
Production is not ready until all dependency PRs and integration tests pass.
