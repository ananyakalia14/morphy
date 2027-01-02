import asyncio
import json

import httpx
import pytest

from app.engine import hosted_benchmark_provider as hosted
from app.engine.model_provider import ProviderUnavailable,create_provider,OllamaProvider
from types import SimpleNamespace


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("MORPHY_HOSTED_BENCHMARK_ENABLED","1")
    monkeypatch.setenv("MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED","1")
    monkeypatch.setenv("MORPHY_GROQ_API_KEY","fixture-secret")
    monkeypatch.setenv("MORPHY_CF_AI_TOKEN","fixture-secret")
    monkeypatch.setenv("MORPHY_CF_ACCOUNT_ID","a"*32)
    monkeypatch.setenv("MORPHY_OPENROUTER_API_KEY","fixture-secret")
    monkeypatch.setenv("MORPHY_GEMINI_API_KEY","fixture-secret")
    monkeypatch.setenv("MORPHY_NVIDIA_API_KEY","fixture-secret")
    monkeypatch.delenv("VERCEL",raising=False)


def test_hosted_gate_does_not_change_live_provider(monkeypatch):
    monkeypatch.delenv("MORPHY_HOSTED_BENCHMARK_ENABLED",raising=False)
    with pytest.raises(ProviderUnavailable):
        hosted.create_benchmark_provider("groq","openai/gpt-oss-20b")
    monkeypatch.setenv("MORPHY_INFERENCE_ENABLED","1")
    assert isinstance(create_provider(SimpleNamespace(ollama_url="http://localhost:11434",ollama_model="local")),OllamaProvider)


@pytest.mark.parametrize("provider,model,url",[
    ("groq","openai/gpt-oss-20b","https://api.groq.com/openai/v1/chat/completions"),
    ("cloudflare","@cf/google/gemma-4-26b-a4b-it","https://api.cloudflare.com/client/v4/accounts/"+"a"*32+"/ai/v1/chat/completions"),
    ("openrouter","vendor/model:free","https://openrouter.ai/api/v1/chat/completions"),
    ("gemini","gemini-2.5-flash-lite","https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"),
    ("nvidia","nvidia/nemotron-3.5-lightning-30b-a3b","https://integrate.api.nvidia.com/v1/chat/completions"),
])
def test_fixed_endpoint_and_json_contract(monkeypatch,enabled,provider,model,url):
    def handle(req):
        assert str(req.url)==url
        assert req.headers["authorization"]=="Bearer fixture-secret"
        body=json.loads(req.content)
        assert body["model"]==model and body["stream"] is False
        assert body["max_tokens"]==1500 and "tools" not in body
        if provider == "cloudflare":
            assert body["response_format"] == {"type": "json_object"}
        else:
            assert "response_format" not in body
        return httpx.Response(200,json={"choices":[{"message":{"content":'{"kind":"unsupported"}'}}]})
    original=httpx.AsyncClient
    monkeypatch.setattr(hosted.httpx,"AsyncClient",lambda **kw:original(transport=httpx.MockTransport(handle),**kw))
    p=hosted.create_benchmark_provider(provider,model)
    assert "fixture-secret" not in repr(p)
    assert asyncio.run(p.complete([{"role":"user","content":"synthetic"}]))=='{"kind":"unsupported"}'


@pytest.mark.parametrize("provider,model",[("openrouter","vendor/paid"),("openrouter","openrouter/free"),
    ("cloudflare","@cf/paid/model"),("groq","unknown"),("gemini","unknown"),("nvidia","unknown"),("unknown","x")])
def test_unapproved_models_rejected(enabled,provider,model):
    with pytest.raises(ProviderUnavailable):
        hosted.create_benchmark_provider(provider,model)


def test_hosted_response_limit_and_no_retry(enabled,monkeypatch):
    calls=[]
    def handle(req):
        calls.append(req)
        return httpx.Response(200,content=b"x"*513000)
    original=httpx.AsyncClient
    monkeypatch.setattr(hosted.httpx,"AsyncClient",lambda **kw:original(transport=httpx.MockTransport(handle),**kw))
    p=hosted.create_benchmark_provider("groq","openai/gpt-oss-20b")
    budget=hosted.RequestBudget(p,1)
    with pytest.raises(ProviderUnavailable):
        asyncio.run(budget.complete([{"role":"user","content":"fixture"}]))
    with pytest.raises(ProviderUnavailable):
        asyncio.run(budget.complete([{"role":"user","content":"fixture"}]))
    assert len(calls)==1 and budget.attempted==1


def test_cloudflare_invalid_account_and_vercel_rejected(enabled,monkeypatch):
    monkeypatch.setenv("MORPHY_CF_ACCOUNT_ID","../bad")
    with pytest.raises(ProviderUnavailable):
        hosted.create_benchmark_provider("cloudflare","@cf/google/gemma-4-26b-a4b-it")
    monkeypatch.setenv("VERCEL","1")
    with pytest.raises(ProviderUnavailable):
        hosted.create_benchmark_provider("groq","openai/gpt-oss-20b")


def test_workspace_account_not_environment_and_probe_budget(enabled,monkeypatch):
    calls=[]
    def handler(req):
        calls.append(req)
        assert str(req.url)=="https://api.cloudflare.com/client/v4/accounts/"+"b"*32+"/ai/v1/chat/completions"
        assert req.headers["authorization"]=="Bearer explicit-fixture"
        assert json.loads(req.content)["max_tokens"]==128
        return httpx.Response(200,json={"choices":[{"message":{"content":'{"ok":true}'}}]})
    original=httpx.AsyncClient
    monkeypatch.setattr(hosted.httpx,"AsyncClient",lambda **kw:original(transport=httpx.MockTransport(handler),**kw))
    p=hosted.explicit_benchmark_provider("cloudflare","@cf/google/gemma-4-26b-a4b-it",
                                   "explicit-fixture","b"*32,max_tokens=128)
    assert "explicit-fixture" not in repr(p) and "b"*32 not in repr(p)
    assert asyncio.run(p.complete([{"role":"user","content":"synthetic"}]))=='{"ok":true}'
    assert len(calls)==1
    with pytest.raises(ProviderUnavailable):
        hosted.explicit_benchmark_provider("gemini","gemini-2.5-flash-lite","fixture","b"*32)
    monkeypatch.delenv("MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED",raising=False)
    with pytest.raises(ProviderUnavailable):
        asyncio.run(p.complete([{"role":"user","content":"synthetic"}]))
    assert len(calls)==1


def test_workers_ai_json_mode_envelope_remains_fail_closed():
    from hashlib import sha256
    from app.engine.privacy_egress import prepare_egress, EgressBlocked
    payload = {"model": "@cf/google/gemma-4-26b-a4b-it",
               "messages": [{"role": "user", "content": "synthetic"}],
               "stream": False, "temperature": 0, "max_tokens": 128,
               "response_format": {"type": "json_object"}}
    prepared = prepare_egress(payload)
    assert json.loads(prepared.body) == payload
    assert sha256(prepared.body).hexdigest() == prepared.receipt.payload_sha256
    for invalid in ({"type": "json_schema", "json_schema": {}}, {"type": "json_object", "extra": "value"}, None):
        with pytest.raises(ValueError):
            prepare_egress({**payload, "response_format": invalid})
    with pytest.raises(ValueError):
        prepare_egress({**payload, "model": "unknown"})
    with pytest.raises(EgressBlocked):
        prepare_egress({**payload, "messages": [{"role": "user", "content": "test@example.invalid"}]})
