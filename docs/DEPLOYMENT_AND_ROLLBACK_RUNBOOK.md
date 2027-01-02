# MORPHY Deployment, Operations, and Rollback Runbook

> **Mandatory boundary:** No production deployment, production Supabase migration, main merge, production flag activation, or paid-service enablement is authorized without explicit owner approval.

## 1. Architecture & Cloudflare Runtime Evaluation

| Component | Runtime Requirement | Cloudflare Workers Free Isolate Fit? | Recommended Staging Host |
| --- | --- | --- | --- |
| React/Vite Studio (`frontend/`) | Static SPA + fail-closed `/api` proxy (`frontend/cloudflare/gateway.mjs`) | **Yes** (Workers Static Assets) | Personal Cloudflare account (PR #117, `morphy-studio-preview`) |
| FastAPI Engine (`backend/app/main.py`) | Python 3.12, `asyncpg`, `sqlglot`, `cryptography`, `duckdb`, `pyarrow`, optional `pymongo`/cloud SDKs | **No** — incompatible with Workers JS isolate memory/CPU/native-extension/TCP limits | Container host (Docker / Fly / Render / Railway / Cloud Run free staging) |
| Job Worker Daemon (`python -m app.engine.jobs`) | Long-running loop, DB advisory locks, fenced heartbeats, shared encrypted volume | **No** | Same container host as API sharing `morphy-private-results` volume |
| Retention Daemon (`python -m app.engine.retention`) | Periodic cleanup of expired artifacts & reservations | **No** | Same container host sharing `morphy-private-results` volume |
| Audit Worker (`python -m app.engine.audit_worker`) | Durable outbox publisher to Redis Streams | **No** | Optional container service |
| Redis Stack | Cache, semantic search, audit stream | **No** | Container / managed free-tier disposable staging |

**Decision:** Do **not** rewrite the Dockerized Python engine to force it onto Cloudflare Workers free runtime. Cloudflare Containers carry paid-plan requirements and must not be enabled without budget approval. Preserve the portable Docker architecture (`backend/Dockerfile.worker`, `backend/docker-compose.worker.yml`, `docker-compose.dev.yml`).

## 2. Fresh Staging Deployment Procedure

1. **Provision isolated staging dependencies:** disposable PostgreSQL 17 (or staging Supabase project), Redis Stack 7.4, private persistent volume for `MORPHY_RESULT_ROOT` (`chmod 0700`, owned by UID `10001`).
2. **Generate independent staging keys (never commit):**
   ```bash
   python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
   ```
   Generate separate values for `MORPHY_ENCRYPTION_KEY` and `MORPHY_RESULT_KEY`.
3. **Apply migrations strictly in order against the DISPOSABLE staging DB only:**
   - Verify `001`–`008`, **`009` reserved (absent)**, `010`–`031` consecutive.
   - Check migration history table before applying; never blindly rename migrations on an already-migrated environment (especially former duplicate `026_` names resolved in PR #115).
4. **Start backend services (non-root, read-only rootfs):**
   ```bash
   docker compose -f backend/docker-compose.worker.yml --env-file .local/staging.env --profile api up -d --build
   ```
5. **Verify health probes:**
   - `GET /api/health/live` → HTTP `200` `{"status":"alive"}`
   - `GET /api/health/ready` → HTTP `200` when control plane configured (`503` if degraded/missing env)
   - `python -m app.engine.jobs --healthcheck` → exit code `0`
6. **Deploy Cloudflare Studio preview (isolated `workers.dev`, no production cutover):**
   - Build `frontend/` with staging `VITE_SUPABASE_URL` & `VITE_SUPABASE_ANON_KEY`, leaving `VITE_ENGINE_URL` unset.
   - Verify default empty `MORPHY_ENGINE_ORIGIN` returns HTTP `503` on `/api/*`.
   - Set `MORPHY_ENGINE_ORIGIN` to the HTTPS staging engine origin and run acceptance checks.

## 3. Backup & Restoration Procedure

1. **Control-plane database:** daily `pg_dump --format=custom --no-owner --no-acl` stored encrypted off-host; test restore weekly into a fresh disposable PostgreSQL 17 instance and verify row counts + RLS policies.
2. **Encrypted result volume (`MORPHY_RESULT_ROOT`):** snapshot consistently alongside the control-plane backup (manifests and object keys must match `manifest_epoch`!).
3. **Encryption keys:** store `MORPHY_ENCRYPTION_KEY` and `MORPHY_RESULT_KEY` separately from backups in an approved secret manager. Without these keys, encrypted target credentials, BYOK keys, and result artifacts are unrecoverable.
4. **Restore verification drill:**
   - Restore DB dump to disposable instance.
   - Mount restored result volume read-only first, then verify `GET /api/v2/jobs/{id}/results` decrypts cleanly against a synthetic job.
   - Run `python -m app.engine.jobs --healthcheck`.

## 4. Encryption-Key Rotation Procedure

Use `backend/app/engine/key_rotation.py` (`rotate_aesgcm_envelope` / `rotate_batch`):

1. Schedule a brief maintenance window with workers paused (`docker compose stop worker retention`).
2. Generate a fresh 32-byte `NEW_KEY` and assign a new `key_version` (e.g. `workspace-provider-aesgcm-v2`).
3. Take a verified encrypted backup of the control-plane DB and result volume.
4. Run rotation in a dry-run batch first, confirming `aad_sha256` verification and self-decrypt check pass for 100% of records.
5. Apply atomically per table inside a transaction, updating `key_version`. Because `rotate_aesgcm_envelope` is idempotent, interrupted runs can safely retry.
6. Swap `MORPHY_ENCRYPTION_KEY` / `MORPHY_RESULT_KEY` in the runtime environment, restart API/workers, confirm readiness + synthetic query + result decryption, then revoke old key copies after rollback window closes.

## 5. Rollback Procedure

1. **Feature-flag rollback (seconds, zero downtime):** set any staging flag (`MORPHY_FEDERATION_STAGING`, `MORPHY_MCP_REMOTE_ENABLED`, `MORPHY_CLICKHOUSE_STAGING`, `MORPHY_MONGODB_STAGING`, etc.) back to `0` and restart. All affected routes immediately fail closed with HTTP `503`.
2. **Cloudflare frontend rollback:** clear `MORPHY_ENGINE_ORIGIN` (fails closed HTTP `503`) or revert to prior Worker version via `wrangler rollback`. Existing Vercel preview remains untouched until full cutover approval.
3. **Backend container rollback:** redeploy the previous signed container image tag (`morphy-worker:<prev-sha>`).
4. **Database rollback:** forward-fix preferred for additive migrations `016`–`031`. For destructive recovery on staging, restore the pre-migration `pg_dump` snapshot taken in step 3.
