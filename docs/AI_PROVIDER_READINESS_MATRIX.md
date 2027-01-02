# AI Provider Readiness Matrix

> **Honesty notice:** No paid inference has been executed. All benchmark metrics in [ai_provider_mock_eval.json](benchmarks/ai_provider_mock_eval.json) are **`synthetic_mock_transport`** results validating gateway wiring, egress gating, quotas, token accounting, and strict refusal behavior — **NOT live model quality scores**.

| Provider | Adapter Class | Endpoint / Allowlist | Tier & Cost Guard | Egress Gate | Token Accounting | Cross-Provider Fallback | Live Status | Remaining Blockers |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **Groq** | `HostedGatewayAdapter` / `HostedBenchmarkProvider` | `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `qwen/qwen3.6-27b` | `free_confirmed_required` (`$0.0`) | Mandatory `prepare_egress` | Yes (prompt/completion/total) | Blocked (`CrossProviderFallbackBlocked`) | Mock-tested (`10/10` synthetic transport) | Needs authorized free-tier key (`MORPHY_GROQ_API_KEY`) & live smoke |
| **Cloudflare Workers AI** | `HostedGatewayAdapter` / `HostedBenchmarkProvider` | `@cf/google/gemma-4-26b-a4b-it`, `@cf/zai-org/glm-4.7-flash` | `free_confirmed_required` (`$0.0`) | Mandatory `prepare_egress` | Yes | Blocked | HTTP 200 account discovery; inference blocked on multi-account ambiguity | SkyDive must select exact account ID (`MORPHY_CF_ACCOUNT_ID`) |
| **OpenRouter** | `HostedGatewayAdapter` / `HostedBenchmarkProvider` | `:free` models only (hard allowlist check) | `free_confirmed_required` (`$0.0`) | Mandatory `prepare_egress` | Yes | Blocked (429 tested, no fallback) | Mock-tested (`9/10`, 1 simulated 429) | Needs authorized free-tier key (`MORPHY_OPENROUTER_API_KEY`) |
| **Google Gemini** | `HostedGatewayAdapter` / `HostedBenchmarkProvider` | `gemini-2.5-flash-lite` | `free_confirmed_required` (`$0.0`) | Mandatory `prepare_egress` | Yes | Blocked | Mock-tested (`10/10`) | Needs authorized free-tier key (`MORPHY_GEMINI_API_KEY`) |
| **NVIDIA** | `HostedGatewayAdapter` / `HostedBenchmarkProvider` | `nvidia/nemotron-3.5-lightning-30b-a3b` | `free_confirmed_required` (`$0.0`) | Mandatory `prepare_egress` | Yes | Blocked | Mock-tested (`8/10`, 2 fault-injection cases caught) | Needs authorized free-tier key (`MORPHY_NVIDIA_API_KEY`) |
| **Ollama (local optional)** | `OllamaGatewayAdapter` / `OllamaProvider` | Explicit loopback URL only (`127.0.0.1` / `::1`) | `local_optional` (`$0.0`) | Optional (`enforce_egress_on_local`) | Yes | Blocked | Mock-tested (`10/10`); local dev optional | Not deployed on hosted serverless |

## Hard Safety Guarantees Verified (`test_ai_gateway.py` + `provider_eval.py`)

- **50/50 tests passing** across `test_ai_gateway.py` (14), `test_benchmark_suite.py` (1), `test_provider_eval_benchmark.py` (3), `test_hosted_benchmark_provider.py` (16), and `test_model_provider.py` (16).
- `MORPHY_ALLOW_PAID_INFERENCE` defaults to `"0"` — paid models and responses reporting `estimated_cost_usd > 0` are rejected.
- `egress_blocked_on_email_pii = true`, `cross_provider_fallback_blocked = true`, `paid_model_refused = true`, `quota_enforced = true`, `key_redacted_in_errors = true`.
- Explicit HMAC-signed, tenant-scoped, expiring authorization is required to permit any fallback across providers.
