# MORPHY SDK Interfaces (Python & TypeScript)

Thin, typed client interfaces matching MORPHY's backend HTTP contracts across v1 and staged v2 routes.

- **Zero independent authorization logic:** all calls forward the caller's bearer token directly to the MORPHY backend.
- **Fail-closed transport:** HTTPS required outside loopback (`localhost`, `127.0.0.1`, `::1`); embedded URL credentials and HTTP redirects are rejected.
- **Explicit consent:** BYOK provider writes require `free_account_confirmed=True`, and federation approval requires explicit `confirm=True`.
- **Never commit tokens or secrets.**

## Endpoint Status

| Endpoint Group | Methods | Status |
| --- | --- | --- |
| Health & Ops | `GET /api/health`, `/api/health/live`, `/api/health/ready`, `/api/sample/schema` | Active (ready returns 503 if control plane unconfigured) |
| Governed Engine v1 | `GET /api/engine/databases/{id}/schema`, `POST .../generate`, `POST .../query` | Active (auth required) |
| Async Jobs & Results v2 | `POST/GET /api/v2/jobs`, `GET /api/v2/jobs/{id}`, `POST .../cancel`, `GET .../results`, `POST /api/v2/exports`, `GET .../download` | Feature-flagged (`503` unless `MORPHY_JOBS_ENABLED=1` / `MORPHY_RESULTS_ENABLED=1`) |
| Workspace AI Provider Settings | `GET/PUT/DELETE /api/v2/ai/workspaces/{org_id}/provider`, `POST .../probe`, `GET .../evaluations` | **Staged** (`503` unless `MORPHY_PROVIDER_CONFIG_STAGING=1`; `groq`, `cloudflare`, `openrouter`, `gemini`, `nvidia`; admin-only) |
| Privacy Receipts & Review | `GET /api/v2/jobs/{id}/privacy-preview`, `GET .../privacy-receipts/{rid}`, `GET /api/v2/privacy/receipts/{rid}`, `GET/POST .../release-review` | **Staged** (default-off; withheld-only until trusted release gates enabled) |
| Federation Lifecycle | `POST/GET /api/v2/federation/preparations`, `POST .../approve`, `POST .../submit`, `GET/POST .../jobs/{id}`, `GET .../results` | **Staged** (`MORPHY_FEDERATION_STAGING=1`; PG–SQLite verified bridge) |
| MCP Validation | `POST /api/v2/mcp/validate-query` | **Staged** (`MORPHY_MCP_VALIDATION_STAGING=1`; policy-only, no execution) |

## Python SDK

```bash
pip install -e ./sdk/python
pytest sdk/python/tests -v
```

## TypeScript SDK

Zero runtime dependencies (uses native `fetch` in Node 22+ / modern browsers).

```bash
cd sdk/typescript
npx tsc --noEmit false --outDir dist
node --test test/sdk.test.mjs
```
