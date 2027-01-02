# Cloudflare hosting migration — preview only

Target: the project owner's Ananya 2704 Cloudflare account, not any client account. No account identifier or credential belongs in the repository. This branch prepares the React/Vite frontend for Workers Static Assets, a same-origin API transport, and staged validation. It does not deploy or alter the live Vercel application, Supabase, or production flags.

## Frontend

Build from `frontend/` with Node 22, `npm ci` and `npm run build`. Use Workers static asset deployment with the checked-in `frontend/wrangler.jsonc` (name `morphy-studio-preview`). Do not configure automatic deployment of main before owner approval. Configure the approved **staging** Supabase URL and public anon key at build time; never put the service-role key into Vite variables. Keep `VITE_ENGINE_URL` unset so the client uses same-origin `/api` routes.

The Worker serves static SPA assets and forwards API requests to one operator-defined HTTPS engine origin. The default is empty and fails closed with HTTP 503. It does not implement authentication, SQL, worker jobs or privacy policy; those remain the Python engine's responsibility. It does not forward cookies or arbitrary headers, follow redirects, cache API responses or expose upstream errors/origin redirects. Keep invocation logs off; review trace metadata/retention before real customer traffic. Use synthetic staging data only.

## Engine and workers

The Dockerized Python/FastAPI API, persistent workers, encrypted file result store, retention and PostgreSQL adapters are not a drop-in Workers isolate. Preserve the current engine until a staging container/runtime has passed parity and security checks. Cloudflare Containers have a paid plan requirement; do not activate it without a separate budget approval. A portable container host remains an option for a free-budget staging environment; persistent production storage and database connectivity must be verified separately. Never expose a local Docker port or customer database directly to the public internet.

## Promotion checklist

- Confirm correct Cloudflare account and no paid-plan upgrade. Use a repository-specific integration or scoped deployment credential only.
- Deploy an isolated preview from this branch, use the workers.dev hostname, verify SPA routes and HTTP 503 fail-closed API behavior.
- Configure a disposable staging engine and separate staging Supabase credentials, then test bearer authentication, tenant isolation, query validation, downloads, error paths and privacy receipts.
- Validate staging browser auth redirects/CORS and callback URL allowlists; preserve old origins until new one is proven.
- Test mobile/desktop and accessibility; no visual changes are introduced here.
- Review runtime parity, security, operational costs and rollback; only after approval change the public endpoint and retire Vercel. No custom domain required for the preview.
