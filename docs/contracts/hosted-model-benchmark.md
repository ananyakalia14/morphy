# Hosted synthetic model evaluation — first provider gateway increment

Groq, Cloudflare Workers AI and a named OpenRouter :free model use an
OpenAI-compatible chat interface with fixed HTTPS destinations, no redirects,
no environment proxies, no automatic retry/fallback, size and request caps,
and opaque failures. Existing live /generate and its cache remain local-only.
No new public routes, workspace keys or production flags are introduced.
The benchmark uses only built-in synthetic fixtures, original governance
compiler, restricted-case non-execution and execution-agreement metric.
Results contain aggregate scores and case IDs, not prompts, SQL or keys.

Set MORPHY_HOSTED_BENCHMARK_ENABLED=1 and
MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED=1 in a private local shell ONLY after
confirming the account is on a free plan with paid billing/fallback disabled.
Use a dedicated MORPHY_GROQ_API_KEY, MORPHY_CF_AI_TOKEN plus
MORPHY_CF_ACCOUNT_ID, or MORPHY_OPENROUTER_API_KEY. Do not copy keys from
another project; never commit them. Free quotas are account/model-specific.
The operator must confirm account status; the client cannot enforce provider
billing. Default 30 requests, hard maximum 50 per invocation, including
repair attempts. No automatic re-run after quota or transport failure.

From backend, example:
```
python -m app.engine.evaluate_hosted --provider groq --model openai/gpt-oss-20b --per-category 1 --request-limit 30 --output hosted-groq.json
```
Cloudflare benchmark: @cf/google/gemma-4-26b-a4b-it. OpenRouter: select a
currently listed exact :free model; arbitrary paid model IDs and auto-router
are rejected. Availability is not guaranteed. Run identical case selection
for comparisons. No accuracy claim until a real run exists.
