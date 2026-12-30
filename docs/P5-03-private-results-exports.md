# P5-03 - Authenticated results and on-demand exports

Local opt-in only. Depends on P4-03 (#47), job migration 010 (#45),
and actual encrypted store (#43) at runtime. Never deploy to Vercel or
use production data for testing. Apply additive migration 011 on the
disposable database; it creates private RLS-enabled result_exports handles
with a cascading FK to the result manifest. No public grants, additional
artifact copies or plaintext files.

## Routes

- GET /api/v2/jobs/{job_id}/results?org_id=UUID: authenticated JSON result.
- POST /api/v2/exports: org_id, job_id, format (csv or parquet). 201 returns
  id, job_id, format, expires_at and AVAILABLE_ON_DEMAND. Same job/format
  returns the same handle. Handle is not a bearer token or signed URL.
- GET /api/v2/exports/{export_id}/download?org_id=UUID: authenticated
  conversion of original encrypted artifact. CSV or Parquet attachment.

All routes require verified identity, actor ownership, organization membership,
current effective policy, unchanged source credential/schema/compiled plan,
successful state, matching lease epoch, unexpired manifest, AES-GCM AAD and
independent plaintext/ciphertext checksums. Server rechecks current policy and
credential under the org lock and re-reads the manifest after reading or
converting bytes, before authorizing the response. Audit on read/export.
This is a point-in-time authorization decision; a client cannot have bytes
already delivered retroactively revoked. No artifact key or hashes returned.
No-store and nosniff headers on successful data responses.

Use MORPHY_JOBS_ENABLED=1 and MORPHY_RESULTS_ENABLED=1, server-only
MORPHY_RESULT_ROOT (absolute private directory, shared with worker),
MORPHY_RESULT_KEY (base64 32-byte independent AES key), and optionally
MORPHY_RESULT_KEY_VERSION (default aesgcm-v1). No client-supplied paths or keys.
The local store dependency is imported lazily; missing configuration fails
closed. Runtime key rotation / shared cloud storage remain separate tasks.

Only the worker's JSON result format is accepted for transformation. CSV
escapes formula-like string cells and headers, including leading whitespace
or control characters; raw mode is not offered. Numeric JSON values remain
numbers. Parquet preserves homogeneous primitive types; mixed values become
JSON scalar strings; duplicate column names are rejected for Parquet.
Input/output ceiling 10 MiB, 1000 rows, 256 columns. No persisted conversions;
the original manifest expiry governs every handle.

## Tests

tests/test_result_api.py has codec, disabled-by-default and disposable
PostgreSQL HTTP integration tests, including formula-safe CSV, Parquet
round trip, tenant/actor denial, idempotent handles, corrupt ciphertext,
revocation after decrypt and expired manifests. The integration creates a
synthetic AES-GCM artifact in the exact wire format and invokes the real
storage reader when #43 is present. On independent CI checkout without #43,
a test-only AES-GCM fixture reader verifies database/API behavior; this
does not certify the production storage implementation. Actual storage
writer hard-link publication was refused by the Windows sandbox, so worker
write and combined end-to-end runtime require a separate integration run.

Remaining gates: publication-time reauthorization at final DB commit,
concurrent worker cleanup, shared volume/permissions, retention scheduler,
key rotation, quotas and performance tests, CI on combined branches.
