# Staging federation v2 API

Routes are separate from legacy SQL jobs under /api/v2/federation. Require
MORPHY_JOBS_ENABLED=1 and MORPHY_FEDERATION_STAGING=1, reject Vercel;
results additionally require MORPHY_RESULTS_ENABLED=1. All use authenticated
actor identity. No production configuration has changed.

- POST /preparations: org_id and typed plan; returns sanitized preview.
- GET /preparations/{id}?org_id=...: actor-scoped current preview.
- POST /preparations/{id}/approve: org_id plus explicit confirm=true.
- POST /preparations/{id}/submit: org_id plus Idempotency-Key header.
- GET /jobs/{id}?org_id=...: sanitized status.
- POST /jobs/{id}/cancel: org_id.
- GET /jobs/{id}/results?org_id=...: encrypted manifest backed JSON result.
- GET /jobs/{id}/export?org_id=...&format=csv|parquet: on-demand conversion,
  no plaintext export storage.

Result/export requests authenticate the actor and both sources against the
sealed snapshot and consumed approval, charge mandatory shared quota, reflect
both current schemas, verify encrypted artifact integrity, then recheck
current metadata and manifest under the org lock before responding. No-store
headers and audit events. Legacy SQL API remains blind to typed jobs. The
human preview/confirmation UI and persistent staging worker entrypoint remain
separate rollout work; never have a model invoke explicit approval itself.
