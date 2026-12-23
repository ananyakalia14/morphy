import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.engine.model_provider import (
    DisabledProvider, OllamaProvider, ProviderUnavailable, create_provider, local_endpoint,
)
from app.engine.nl2sql import Glossary, draft


@pytest.mark.parametrize("value,expected", [
    ("http://127.0.0.1:11434/", "http://127.0.0.1:11434"),
    ("http://localhost:11434", "http://127.0.0.1:11434"),
    ("http://[::1]:11434", "http://[::1]:11434"),
])
def test_local_endpoint(value, expected):
    assert local_endpoint(value) == expected


@pytest.mark.parametrize("value", [
    "https://remote.example.test", "http://192.168.1.1:11434",
    "http://user:secret@127.0.0.1:11434", "http://localhost/api",
    "http://localhost?token=secret", "http://localhost#fragment",
    "http://localhost:invalid", "file:///tmp/file", "http://localhost.example.test",
])
def test_nonloopback_or_ambiguous_urls_rejected(value):
    with pytest.raises(ProviderUnavailable, match="loopback") as exc:
        local_endpoint(value)
    assert "secret" not in str(exc.value)


def test_disabled_factory_never_validates_or_contacts_model(monkeypatch):
    monkeypatch.setenv("MORPHY_INFERENCE_ENABLED", "0")
    config = SimpleNamespace(ollama_url="https://remote.example.test", ollama_model="test")
    provider = create_provider(config)
    assert isinstance(provider, DisabledProvider)
    with pytest.raises(ProviderUnavailable, match="disabled"):
        asyncio.run(provider.complete([]))
    with pytest.raises(ProviderUnavailable, match="disabled"):
        asyncio.run(draft(config, "question", {}, {}, []))


def test_provider_transport_bounds(monkeypatch):
    client = AsyncMock()
    response = Mock()
    response.json.return_value = {"message": {"content": '{"sql":"SELECT 1"}'}}
    client.post.return_value = response
    manager = AsyncMock()
    manager.__aenter__.return_value = client
    ctor = Mock(return_value=manager)
    monkeypatch.setattr("app.engine.model_provider.httpx.AsyncClient", ctor)
    provider = OllamaProvider("http://localhost:11434", "test")
    assert asyncio.run(provider.complete([{"role": "user", "content": "synthetic"}])) == '{"sql":"SELECT 1"}'
    assert ctor.call_args.kwargs["trust_env"] is False
    assert ctor.call_args.kwargs["follow_redirects"] is False
    assert client.post.call_args.args[0] == "http://127.0.0.1:11434/api/chat"
    assert client.post.call_args.kwargs["json"]["options"]["num_predict"] == 1500
    response.json.return_value = {"message": {"content": {"secret": "test"}}}
    with pytest.raises(ProviderUnavailable, match="invalid response"):
        asyncio.run(provider.complete([]))
    client.post.side_effect = httpx.ConnectError("SECRET_MARKER")
    with pytest.raises(ProviderUnavailable) as exc:
        asyncio.run(provider.complete([]))
    assert "SECRET_MARKER" not in str(exc.value)


def test_total_request_deadline(monkeypatch):
    async def stalled(*args, **kwargs):
        await asyncio.sleep(1)
    client = AsyncMock()
    client.post.side_effect = stalled
    manager = AsyncMock()
    manager.__aenter__.return_value = client
    monkeypatch.setattr("app.engine.model_provider.httpx.AsyncClient", Mock(return_value=manager))
    with pytest.raises(ProviderUnavailable):
        asyncio.run(OllamaProvider("http://127.0.0.1:11434", "test", 0.01).complete([]))
    assert client.post.await_count == 1


def test_injected_model_still_uses_policy_compiler():
    schema = {"orders": {"amount": "numeric", "secret": "text"}}
    policy = {"mode": "QUERY_ONLY", "table_columns": {"orders": ["amount"]}, "row_rules": []}
    glossary = Glossary({"orders": {"amount": "numeric"}}, [])
    import json
    answer = json.dumps({"sql": f'SELECT SUM({glossary.columns["orders"]["amount"]}) FROM {glossary.tables["orders"]}'})
    provider = SimpleNamespace(name="fixture", complete=AsyncMock(return_value=answer))
    response = asyncio.run(draft(SimpleNamespace(), "total amount", schema, policy, [], provider=provider))
    assert response["provider"] == "fixture"
    assert response["requires_execution"] is True
    assert response["attempts"] == 1
    assert "secret" not in str(provider.complete.await_args)
