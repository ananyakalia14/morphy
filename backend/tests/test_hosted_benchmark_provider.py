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
])
def test_fixed_endpoint_and_json_contract(monkeypatch,enabled,provider,model,url):
    def handle(req):
        assert str(req.url)==url
        assert req.headers["authorization"]=="Bearer fixture-secret"
        body=json.loads(req.content)
        assert body["model"]==model and body["stream"] is False
        assert body["max_tokens"]==1500 and "tools" not in body
        return httpx.Response(200,json={"choices":[{"message":{"content":'{"kind":"unsupported"}'}}]})
    original=httpx.AsyncClient
    monkeypatch.setattr(hosted.httpx,"AsyncClient",lambda **kw:original(transport=httpx.MockTransport(handle),**kw))
    p=hosted.create_benchmark_provider(provider,model)
    assert "fixture-secret" not in repr(p)
    assert asyncio.run(p.complete([{"role":"user","content":"synthetic"}]))=='{"kind":"unsupported"}'


@pytest.mark.parametrize("provider,model",[("openrouter","vendor/paid"),("openrouter","openrouter/free"),
    ("cloudflare","@cf/paid/model"),("groq","unknown"),("unknown","x")])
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
