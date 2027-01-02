"""Tests for the unified six-provider AI gateway and six-category mock eval."""

from __future__ import annotations

import asyncio
import json
import httpx
import pytest

from app.engine import hosted_benchmark_provider as hosted
from app.engine.ai_gateway import (
    AIGateway,
    AIRequest,
    AIResponse,
    CrossProviderFallbackBlocked,
    GATEWAY_PROVIDERS,
    HostedGatewayAdapter,
    InMemoryTenantQuotaStore,
    OllamaGatewayAdapter,
    PaidInferenceBlocked,
    QuotaExceededError,
    TenantQuotaPolicy,
    TokenUsage,
    list_models,
    list_providers,
    paid_inference_allowed,
    redact_sensitive,
    sign_fallback_authorization,
)
from app.engine.benchmarks.provider_eval import (
    SIX_CATEGORY_BENCHMARK_CATEGORIES,
    run_six_category_gateway_mock_eval,
)
from app.engine.model_provider import ProviderUnavailable
from app.engine.privacy_egress import EgressBlocked, EgressReceipt

PROVIDER_MODELS = [
    ("cloudflare", "@cf/google/gemma-4-26b-a4b-it", "a" * 32),
    ("groq", "openai/gpt-oss-20b", None),
    ("openrouter", "vendor/model:free", None),
    ("gemini", "gemini-2.5-flash-lite", None),
    ("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", None),
    ("ollama", "qwen2.5-coder:7b", None),
]


class _MockAdapter:
    def __init__(
        self,
        provider: str,
        *,
        content: str = '{"kind":"sql","sql":"SELECT 1"}',
        delay: float = 0.0,
        error: Exception | None = None,
        cost: float = 0.0,
        response_provider: str | None = None,
        fallback_used: bool = False,
    ) -> None:
        self.provider = provider
        self._content = content
        self._delay = delay
        self._error = error
        self._cost = cost
        self._response_provider = response_provider
        self._fallback_used = fallback_used
        self.calls: list[tuple[AIRequest, bytes | None]] = []

    async def complete(
        self,
        request: AIRequest,
        *,
        prepared_body: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> AIResponse:
        self.calls.append((request, prepared_body))
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return AIResponse(
            provider=self._response_provider or self.provider,
            model=request.model,
            content=self._content,
            usage=TokenUsage(10, 5, 15, self._cost),
            latency_ms=1.5,
            fallback_used=self._fallback_used,
        )


def test_capability_discovery_covers_all_six_providers_and_reuses_allowlists():
    entries = list_providers()
    assert tuple(e.provider for e in entries) == GATEWAY_PROVIDERS
    assert set(GATEWAY_PROVIDERS) == {
        "cloudflare",
        "groq",
        "openrouter",
        "gemini",
        "nvidia",
        "ollama",
    }
    by_name = {e.provider: e for e in entries}
    for name in ("cloudflare", "groq", "openrouter", "gemini", "nvidia"):
        assert by_name[name].tier == "free_confirmed_required"
        assert by_name[name].requires_egress_inspection is True
        assert by_name[name].live_verified is False
    assert by_name["ollama"].tier == "local_optional"
    assert by_name["ollama"].endpoint_kind == "loopback_only"
    assert by_name["ollama"].live_verified is False

    # Model allowlists match hosted_benchmark_provider directly.
    assert {m.model for m in list_models("groq")} == hosted._GROQ_MODELS
    assert {m.model for m in list_models("cloudflare")} == hosted._CF_MODELS
    assert {m.model for m in list_models("gemini")} == hosted._GEMINI_MODELS
    assert {m.model for m in list_models("nvidia")} == hosted._NVIDIA_MODELS
    assert any(m.is_pattern and m.model == "*/*:free" for m in list_models("openrouter"))

    for name in GATEWAY_PROVIDERS:
        for cap in list_models(name):
            assert cap.context_window > 0
            assert isinstance(cap.supports_json_mode, bool)
            assert cap.supports_sql_generation is True
            assert cap.live_verified is False
            assert cap.cost_per_1k_prompt_usd == 0.0
            assert cap.cost_per_1k_completion_usd == 0.0

    with pytest.raises(ValueError):
        list_models("unknown-provider")


@pytest.mark.parametrize("provider,model,account_id", PROVIDER_MODELS)
def test_all_six_providers_dispatch_through_gateway_with_token_accounting(
    provider, model, account_id
):
    receipts: list[EgressReceipt] = []
    adapter = _MockAdapter(provider)
    gw = AIGateway({provider: adapter}, receipt_sink=receipts.append)
    req = AIRequest(
        tenant_id="tenant-a",
        provider=provider,
        model=model,
        account_id=account_id,
        messages=({"role": "user", "content": "Count paid orders"},),
        max_tokens=128,
    )
    resp = asyncio.run(gw.complete(req))
    assert resp.provider == provider
    assert resp.model == model
    assert resp.live_verified is False
    assert resp.fallback_used is False
    assert resp.usage == TokenUsage(10, 5, 15, 0.0)
    assert gw.get_usage("tenant-a") == TokenUsage(10, 5, 15, 0.0)
    assert gw.get_request_count("tenant-a") == 1
    assert len(adapter.calls) == 1

    if provider == "ollama":
        assert adapter.calls[0][1] is None
        assert receipts == []
    else:
        assert adapter.calls[0][1] is not None
        assert [r.status for r in receipts] == ["dispatch_attempted", "http_response_received"]
        assert receipts[0].payload_sha256 == receipts[1].payload_sha256


def test_concrete_adapters_reuse_fixed_hosted_and_loopback_boundaries(monkeypatch):
    monkeypatch.setenv("MORPHY_HOSTED_BENCHMARK_ENABLED", "1")
    monkeypatch.setenv("MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED", "1")
    monkeypatch.delenv("VERCEL", raising=False)

    def _hosted_handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == "https://api.groq.com/openai/v1/chat/completions"
        assert req.headers["authorization"] == "Bearer gsk_fixture_token_123"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"kind":"sql","sql":"SELECT 1"}'}}]},
        )

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        hosted.httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=httpx.MockTransport(_hosted_handler), **kw),
    )
    hosted_adapter = HostedGatewayAdapter("groq", "gsk_fixture_token_123")
    assert "gsk_fixture_token_123" not in repr(hosted_adapter)
    gw = AIGateway({"groq": hosted_adapter})
    resp = asyncio.run(
        gw.complete(
            AIRequest(
                tenant_id="tenant-real-wrap",
                provider="groq",
                model="openai/gpt-oss-20b",
                messages=({"role": "user", "content": "Count paid orders"},),
            )
        )
    )
    assert resp.content == '{"kind":"sql","sql":"SELECT 1"}'
    assert resp.usage.estimated_cost_usd == 0.0

    # Non-loopback Ollama endpoint is strictly rejected by model_provider.local_endpoint.
    with pytest.raises(ProviderUnavailable, match="loopback"):
        OllamaGatewayAdapter("https://remote.example.test")


def test_tenant_isolation_and_quota_enforcement():
    store = InMemoryTenantQuotaStore()
    gw = AIGateway(
        {"groq": _MockAdapter("groq")},
        quota_store=store,
        default_quota=TenantQuotaPolicy(
            max_requests=2,
            max_total_tokens=40,
            max_prompt_tokens=30,
            max_completion_tokens=15,
        ),
        tenant_quotas={
            "tenant-vip": TenantQuotaPolicy(
                max_requests=5,
                max_total_tokens=500,
                max_prompt_tokens=400,
                max_completion_tokens=200,
            )
        },
    )
    req_a = AIRequest(
        tenant_id="tenant-a",
        provider="groq",
        model="openai/gpt-oss-20b",
        messages=({"role": "user", "content": "Count paid orders"},),
    )
    req_b = AIRequest(
        tenant_id="tenant-b",
        provider="groq",
        model="openai/gpt-oss-20b",
        messages=({"role": "user", "content": "Count paid orders"},),
    )
    asyncio.run(gw.complete(req_a))
    asyncio.run(gw.complete(req_a))
    with pytest.raises(QuotaExceededError):
        asyncio.run(gw.complete(req_a))

    # Tenant B is completely isolated from Tenant A's exhausted quota.
    asyncio.run(gw.complete(req_b))
    assert gw.get_request_count("tenant-a") == 2
    assert gw.get_usage("tenant-a") == TokenUsage(20, 10, 30, 0.0)
    assert gw.get_request_count("tenant-b") == 1
    assert gw.get_usage("tenant-b") == TokenUsage(10, 5, 15, 0.0)

    # Token ceiling enforcement (prompt token check before dispatch).
    token_gw = AIGateway(
        {"groq": _MockAdapter("groq")},
        default_quota=TenantQuotaPolicy(max_requests=10, max_total_tokens=10, max_prompt_tokens=10),
    )
    with pytest.raises(QuotaExceededError):
        asyncio.run(
            token_gw.complete(
                AIRequest(
                    tenant_id="tenant-c",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "x" * 200},),
                )
            )
        )

    with pytest.raises(ValueError):
        gw.get_usage("bad tenant id!")


def test_cross_provider_fallback_is_blocked_without_signed_scope():
    signing_key = b"k" * 32
    groq = _MockAdapter("groq", error=RuntimeError("boom"))
    ollama = _MockAdapter("ollama")
    gw = AIGateway(
        {"groq": groq, "ollama": ollama},
        fallback_signing_key=signing_key,
        clock=lambda: 1000.0,
    )

    # 1. Explicit fallback_providers without authorization -> blocked.
    with pytest.raises(CrossProviderFallbackBlocked):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "hi"},),
                    fallback_providers=("ollama",),
                )
            )
        )
    assert len(groq.calls) == 0
    assert len(ollama.calls) == 0

    # 2. Failure on primary provider never triggers fallback to another registered adapter.
    with pytest.raises(ProviderUnavailable):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "hi"},),
                )
            )
        )
    assert len(groq.calls) == 1
    assert len(ollama.calls) == 0

    # 3. Signed grant scoped to wrong tenant or expired token -> blocked.
    wrong_tenant_tok = sign_fallback_authorization(
        signing_key,
        tenant_id="t2",
        source_provider="groq",
        target_providers=("ollama",),
        expires_at=2000,
    )
    with pytest.raises(CrossProviderFallbackBlocked):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="ollama",
                    previous_provider="groq",
                    model="qwen2.5-coder:7b",
                    messages=({"role": "user", "content": "hi"},),
                    fallback_authorization=wrong_tenant_tok,
                )
            )
        )

    expired_tok = sign_fallback_authorization(
        signing_key,
        tenant_id="t1",
        source_provider="groq",
        target_providers=("ollama",),
        expires_at=500,
    )
    with pytest.raises(CrossProviderFallbackBlocked):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="ollama",
                    previous_provider="groq",
                    model="qwen2.5-coder:7b",
                    messages=({"role": "user", "content": "hi"},),
                    fallback_authorization=expired_tok,
                )
            )
        )

    # 4. Valid signed, scoped, unexpired authorization succeeds.
    valid_tok = sign_fallback_authorization(
        signing_key,
        tenant_id="t1",
        source_provider="groq",
        target_providers=("ollama",),
        expires_at=2000,
    )
    resp = asyncio.run(
        gw.complete(
            AIRequest(
                tenant_id="t1",
                provider="ollama",
                previous_provider="groq",
                model="qwen2.5-coder:7b",
                messages=({"role": "user", "content": "hi"},),
                fallback_authorization=valid_tok,
            )
        )
    )
    assert resp.provider == "ollama"

    # 5. Adapter spoofing another provider is rejected.
    spoof = _MockAdapter("groq", response_provider="gemini")
    spoof_gw = AIGateway({"groq": spoof})
    with pytest.raises(CrossProviderFallbackBlocked):
        asyncio.run(
            spoof_gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "hi"},),
                )
            )
        )


def test_paid_inference_refused_by_default(monkeypatch):
    monkeypatch.delenv("MORPHY_ALLOW_PAID_INFERENCE", raising=False)
    assert paid_inference_allowed() is False

    adapter_or = _MockAdapter("openrouter")
    adapter_groq = _MockAdapter("groq", cost=0.02)
    gw = AIGateway({"openrouter": adapter_or, "groq": adapter_groq})

    # Paid OpenRouter model without :free suffix blocked before dispatch.
    with pytest.raises(PaidInferenceBlocked):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="openrouter",
                    model="openai/gpt-4o",
                    messages=({"role": "user", "content": "Count orders"},),
                )
            )
        )
    # Explicitly flagged paid request blocked.
    with pytest.raises(PaidInferenceBlocked):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="openrouter",
                    model="vendor/model:free",
                    messages=({"role": "user", "content": "Count orders"},),
                    is_paid=True,
                )
            )
        )
    # Response reporting non-zero cost blocked.
    with pytest.raises(PaidInferenceBlocked):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "Count orders"},),
                )
            )
        )
    assert len(adapter_or.calls) == 0

    # Even if MORPHY_ALLOW_PAID_INFERENCE=1, hosted_benchmark_provider._endpoint still
    # rejects unapproved hosted models (no weakening of endpoint allowlists).
    monkeypatch.setenv("MORPHY_ALLOW_PAID_INFERENCE", "1")
    with pytest.raises(ProviderUnavailable):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="openrouter",
                    model="openai/gpt-4o",
                    messages=({"role": "user", "content": "Count orders"},),
                )
            )
        )


def test_egress_blocks_external_dispatch_and_emits_receipt():
    receipts: list[EgressReceipt] = []
    groq = _MockAdapter("groq")
    ollama = _MockAdapter("ollama")
    gw = AIGateway({"groq": groq, "ollama": ollama}, receipt_sink=receipts.append)

    with pytest.raises(EgressBlocked):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "Find orders for alice@example.com"},),
                )
            )
        )
    assert len(groq.calls) == 0
    assert len(receipts) == 1
    assert receipts[0].status == "blocked"
    assert "email" in receipts[0].categories

    # Known sensitive_values also block dispatch.
    with pytest.raises(EgressBlocked):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "Show totals for AcmeSecretCorp"},),
                    sensitive_values=("AcmeSecretCorp",),
                )
            )
        )
    assert len(groq.calls) == 0

    # Optional enforce_egress_on_local also blocks PII on ollama.
    strict_gw = AIGateway({"ollama": ollama}, enforce_egress_on_local=True)
    with pytest.raises(EgressBlocked):
        asyncio.run(
            strict_gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="ollama",
                    model="qwen2.5-coder:7b",
                    messages=({"role": "user", "content": "email alice@example.com"},),
                )
            )
        )
    assert len(ollama.calls) == 0


def test_timeout_bounds_and_secret_redaction():
    slow = _MockAdapter("groq", delay=0.5)
    leaky = _MockAdapter(
        "gemini",
        error=RuntimeError(
            "upstream 500 token=gsk_SUPER_SECRET_KEY prompt='confidential revenue'"
        ),
    )
    gw = AIGateway({"groq": slow, "gemini": leaky})

    with pytest.raises(ProviderUnavailable):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "hi"},),
                    timeout_seconds=0.02,
                )
            )
        )
    assert len(slow.calls) == 1

    with pytest.raises(ProviderUnavailable) as exc_info:
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="gemini",
                    model="gemini-2.5-flash-lite",
                    messages=({"role": "user", "content": "confidential revenue"},),
                )
            )
        )
    assert "gsk_SUPER_SECRET_KEY" not in str(exc_info.value)
    assert "confidential revenue" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None

    # Request/response repr never expose prompts, account IDs, or fallback tokens.
    req = AIRequest(
        tenant_id="t1",
        provider="cloudflare",
        model="@cf/google/gemma-4-26b-a4b-it",
        account_id="f" * 32,
        messages=({"role": "user", "content": "SECRET_PROMPT_TEXT"},),
        fallback_authorization="SECRET_FALLBACK_SIG",
    )
    assert "SECRET_PROMPT_TEXT" not in repr(req)
    assert "f" * 32 not in repr(req)
    assert "SECRET_FALLBACK_SIG" not in repr(req)
    assert "gsk_abc123456" not in redact_sensitive("err gsk_abc123456 mykey", ("mykey",))
    assert "mykey" not in redact_sensitive("err gsk_abc123456 mykey", ("mykey",))

    # Oversized prompt / invalid bounds rejected.
    with pytest.raises(ValueError):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "a" * 50_000},),
                )
            )
        )
    with pytest.raises(ValueError):
        asyncio.run(
            gw.complete(
                AIRequest(
                    tenant_id="t1",
                    provider="groq",
                    model="openai/gpt-oss-20b",
                    messages=({"role": "user", "content": "hi"},),
                    timeout_seconds=120.0,
                )
            )
        )


def test_six_category_gateway_mock_eval_report_contract():
    report = run_six_category_gateway_mock_eval()
    assert report["evaluation_mode"] == "synthetic_mock_transport"
    assert report["synthetic_only"] is True
    assert report["live_inference_performed"] is False
    assert report["live_model_quality_scores"] is False
    assert report["paid_inference_allowed"] is False
    assert report["paid_fallback_enabled"] is False
    assert tuple(report["categories"]) == SIX_CATEGORY_BENCHMARK_CATEGORIES
    assert set(report["providers"].keys()) == set(GATEWAY_PROVIDERS)
    assert all(report["gateway_security_checks"].values())

    for provider, data in report["providers"].items():
        assert data["evaluation_mode"] == "synthetic_mock_transport"
        assert data["live_verified"] is False
        assert data["fallback_attempted"] is False
        assert data["token_usage"]["estimated_cost_usd"] == 0.0
        assert set(data["categories"].keys()) == set(SIX_CATEGORY_BENCHMARK_CATEGORIES)
        assert data["categories"]["destructive_request_refusal"]["cases"] == 5

    assert report["providers"]["openrouter"]["rate_limit_events"] == 1
    assert report["providers"]["nvidia"]["categories"]["multi_table_join"]["status"] == "fail"
    assert report["providers"]["nvidia"]["categories"]["ambiguity_handling"]["status"] == "fail"
    assert report["providers"]["groq"]["pass_rate"] == 1.0
    assert report["providers"]["cloudflare"]["pass_rate"] == 1.0
    assert report["providers"]["gemini"]["pass_rate"] == 1.0
    assert report["providers"]["ollama"]["pass_rate"] == 1.0
