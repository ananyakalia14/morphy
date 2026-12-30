# MORPHY Worker & Retention Operations Runbook

> Applies to the Phase 4/5 backend runtime (`PR #48`, `#49`, `#50`, `#53`, and `ops/worker-runtime-hardening`). Do not enable in production without explicit owner authorization and green CI.

## Required Environment

Both the worker daemon and the retention daemon must run on a **persistent, non-serverless host** (never Vercel) with a shared private encrypted result volume:

| Variable | Purpose |
| --- | --- |
| `MORPHY_JOBS_ENABLED=1` | Enables async v2 job processing. |
| `MORPHY_RESULTS_ENABLED=1` | Enables private encrypted result reads/writes. |
| `MORPHY_RETENTION_ENABLED=1` | Required for `python -m app.engine.retention`. |
| `MORPHY_RESULT_ROOT` | Existing absolute path to the private encrypted volume. |
| `MORPHY_RESULT_KEY` | Standard or URL-safe base64 encoding **32 bytes** (AES-256-GCM). |
| `MORPHY_RESULT_KEY_VERSION` | Active key identifier (1–64 chars, e.g. `aesgcm-v1`). |
| `MORPHY_SUPABASE_URL` | HTTPS Supabase URL (HTTP allowed only for loopback dev). |
| `MORPHY_SUPABASE_PUBLIC_KEY` | Supabase anon/public key. |
| `MORPHY_CONTROL_DSN` | PostgreSQL control-plane DSN (server-only, never logged). |
| `MORPHY_ENCRYPTION_KEY` | Base64 32-byte key for `morphy_private.connection_secrets`. |
| `MORPHY_TARGET_HOSTS` | Comma-separated allowlist of `host:port` target DBs. |

## Startup & Readiness

```bash
# 1) Verify config, private volume writability, and migrations 010-013:
python -m app.engine.jobs --healthcheck

# 2) Smoke-test a single job cycle:
python -m app.engine.jobs --once

# 3) Run the worker daemon (graceful SIGTERM/SIGINT shutdown):
python -m app.engine.jobs --poll-interval 1.0 --heartbeat-interval 10.0

# 4) Run the dedicated durable retention daemon (separate process):
python -m app.engine.retention
```

## Container Packaging (Docker)

```bash
# Build non-root worker image (includes Parquet & DuckDB extras):
docker build -f backend/Dockerfile.worker -t morphy-worker:local backend

# Start paired worker + retention sharing the private morphy-private-results volume:
docker compose -f backend/docker-compose.worker.yml --env-file worker.env up -d --build
```

The container runs as UID/GID `10001` (`morphy`) with a read-only root filesystem, `cap_drop: [ALL]`, `no-new-privileges:true`, zero exposed ports, and `0700` permissions on `/var/lib/morphy/results`.

All worker logs are single-line redacted JSON (`ts`, `level`, `logger`, `message`) stripping connection URIs, bearer tokens, JWTs, and secret key-value pairs.

### Optional persistent API service

The Vercel API disables asynchronous jobs regardless of environment flags. For approved staging/production infrastructure, the optional Compose profile adds a persistent FastAPI service using the **same worker image (UID/GID 10001)**, dependencies, and private result volume. It publishes only to loopback; configure a separate authenticated TLS reverse proxy and approved web/CLI endpoint configuration. Model inference and request quotas default off in this profile; only enable quotas after migrations 014–015 and capacity review.

```bash
docker compose -f backend/docker-compose.worker.yml --profile api --env-file worker.env up -d --build
```

Do not run this against an existing production control plane until its backup/restore exercise, migration dry-run, and owner go/no-go have completed. The worker and API must share the same private storage and key version. The profile provides packaging, not a hosted service or automatic deployment.

## Crash & Lease Recovery

- Uncommitted uploads are reserved in `morphy_private.result_artifact_reservations` (`state='RESERVED'`) **before** `put_encrypted()` writes to storage.
- If a worker crashes mid-upload or mid-query, its lease expires (`lease_expires_at <= clock_timestamp()`).
- On the next sweep, `reclaim_query_jobs()` requeues/fails the job, and `reclaim_stale_reservations()` moves the abandoned `RESERVED` row to `CLEANUP_PENDING` and queues a durable ticket in `result_cleanup_queue`.
- Retention **never** deletes active `RESERVED` objects solely by age.
- If `publish_reserved_result()` loses its TCP response after commit, the worker reconciles both `result_manifests` and `result_artifact_reservations (state='PUBLISHED')` before ever deleting an artifact.

## Key Rotation

The storage primitive accepts a versioned keyring, but the current API and worker runtime configuration loads only one active key. Do **not** rotate a live result key while older artifacts are readable.

1. Disable new job submissions at the API and allow active jobs to finish or cancel them through the authorized controls.
2. Keep the old key and retention daemon available; let the maximum 24-hour result TTL and cleanup queue drain, confirming no old-key manifests or reserved artifacts remain.
3. Stop API, worker and retention. Change `MORPHY_RESULT_KEY` and `MORPHY_RESULT_KEY_VERSION` together across all three services using the secret manager.
4. Restart on the approved staging host and run a synthetic submit/result/export/cleanup smoke test before re-enabling production. Retain the old key securely until recovery is verified.

Dual-key runtime configuration and no-downtime rotation are future work; never overwrite the engine credential encryption key for this rotation.

## Rollback

1. Stop worker processes (`SIGTERM` allows in-flight jobs to exit cleanly).
2. Set `MORPHY_JOBS_ENABLED=0` and `MORPHY_RESULTS_ENABLED=0` on the API.
3. Keep `python -m app.engine.retention` running until existing `result_manifests` and `result_cleanup_queue` drain cleanly.
4. Migrations `010`–`013` are strictly additive and do not alter v1 tables or routes.
