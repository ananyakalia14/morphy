# Staging provider catalog and synthetic connectivity probe

The fixed endpoint synthetic benchmark adapter supports Groq, Cloudflare
Workers AI, OpenRouter named :free models, Google Gemini 2.5 Flash-Lite and
NVIDIA Nemotron 3.5 Lightning. Model names/endpoints are intentionally narrow.
Provider/model availability, quota and account billing must be checked by the
operator; an allowlisted model is not proof a particular account is free.

References:
- https://ai.google.dev/gemini-api/docs/openai
- https://ai.google.dev/gemini-api/docs/pricing
- https://build.nvidia.com/nvidia/nemotron-3.5-lightning-30b-a3b
- https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/

Gemini and NVIDIA use the same bounded chat-completions protocol; credentials
are passed only as authorization headers to fixed HTTPS endpoints.
Cloudflare workspace account IDs come from the encrypted setting's associated
data, not the process-wide benchmark account ID. No proxies, redirects, paid
fallback, retry or arbitrary endpoint/model selection. Gemini's free tier
may use content to improve products; no real workspace content is permitted.

Migration 026 extends the private BYOK registry without changing existing
ciphertext. POST /api/v2/ai/workspaces/{org_id}/provider/probe accepts only
{"free_account_confirmed":true}. It requires an authorized workspace admin
and the staging configuration/probe and hosted benchmark flags, including
operator free-account confirmation. A mandatory durable generation quota is
charged before the call even if legacy quotas are disabled. It opens the
configured key only in memory and performs one 128-token request using a
constant synthetic JSON prompt. There are no client prompt, schema, sample,
result, or endpoint parameters. Only an opaque response status, provider,
model, revision and metadata-only transport receipt are returned. A successful
probe requires matching dispatch/HTTP-response receipt events. The receipt is
not persisted or signed. Raw model responses and keys are never
returned, persisted, or logged. Configuration and admin rights rechecked
after dispatch; rotation/deletion invalidates the result. A probe confirms
a response, not model quality, account pricing, privacy, or production
availability. Existing live /generate behavior is unchanged. No MCP tool
can invoke this endpoint. Vercel remains blocked.

Local synthetic evaluation uses the existing hosted evaluator with provider
choices gemini or nvidia and project-specific MORPHY_GEMINI_API_KEY or
MORPHY_NVIDIA_API_KEY in the private environment. Cloudflare additionally
requires MORPHY_CF_ACCOUNT_ID. Never commit or paste secrets into issue/PR
content. Use rotated credentials in approved secret storage.
