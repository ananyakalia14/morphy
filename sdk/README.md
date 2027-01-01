# MORPHY SDK Interfaces (Python & TypeScript)

Thin, typed client interfaces based strictly on MORPHY's **confirmed** backend HTTP contracts.

- **Zero independent authorization logic:** all calls forward the caller's bearer token directly to the MORPHY backend.
- **Fail-closed transport:** HTTPS required outside loopback (`localhost`, `127.0.0.1`, `::1`); embedded URL credentials and HTTP redirects are rejected.
- **Never commit tokens or secrets.**

## Endpoint Status

| Endpoint Group | Methods | Status |
| --- | --- | --- |
| Health & Sample | `GET /api/health`, `GET /api/sample/schema` | Active |
| Governed Engine v1 | `GET /api/engine/databases/{id}/schema`, `POST .../generate`, `POST .../query` | Active (auth required) |
| Async Jobs & Results v2 | `POST/GET /api/v2/jobs`, `GET /api/v2/jobs/{id}`, `POST .../cancel`, `GET .../results`, `POST /api/v2/exports`, `GET .../download` | Feature-flagged (`503` unless enabled on persistent host) |
| Workspace AI Provider Settings | `GET/PUT/DELETE /api/v2/ai/workspaces/{org_id}/provider` | **Staged** (`503` unless `MORPHY_PROVIDER_CONFIG_STAGING=1`; admin-only, metadata-only responses) |

## Python SDK

```bash
pip install -e ./sdk/python
pytest sdk/python/tests -v
```

## TypeScript SDK

Zero runtime dependencies (uses native `fetch` in Node 20+ / modern browsers).

```bash
cd sdk/typescript
npx tsc --noEmit
```
