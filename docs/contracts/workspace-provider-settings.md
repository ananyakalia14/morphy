# Workspace BYOK configuration (staging migration 024)

Admin-only GET/PUT/DELETE /api/v2/ai/workspaces/{org_id}/provider, disabled
unless MORPHY_PROVIDER_CONFIG_STAGING=1, never on Vercel. Requires existing
authenticated identity and organization-admin lock. PUT accepts provider,
allowlisted model, Cloudflare account ID only when applicable, API key and
free_account_confirmed=true. The server stores AES-GCM encrypted key bound
to workspace/provider/model/account with an independent derived key.
Get/delete/put responses return configuration metadata, never token, ciphertext
or account ID. Rotation increments revision; removal deletes the configuration.
RLS and grants deny Data API access. Audit events contain no provider keys.

**Stored unverified, not inference enabled.** No provider contact, no automatic
routing, no live generation changes, no paid fallback, no real key required in
test. Free account confirmation is an operator assertion, not verified billing.
Future live usage requires a separate explicit workspace egress consent,
mandatory quota, per-user access, model/tenant cache isolation and provider
retention review. Apply 024 only in disposable staging after 016–023.
