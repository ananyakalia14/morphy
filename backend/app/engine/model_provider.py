"""Local-only model boundary for guarded SQL drafting.

This module transports already-selected, pseudonymized context only. It never
executes SQL or decides permissions. Model output remains untrusted.
"""
import asyncio
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from .config import inference_enabled

DEFAULT_TIMEOUT_SECONDS = 60.0
MAX_RESPONSE_CHARS = 32000


class ProviderUnavailable(httpx.HTTPError):
    """Safe model failure matching the existing API's model-unavailable path."""


class ModelProvider(Protocol):
    name: str

    async def complete(self, messages: list[dict[str, str]]) -> str: ...


@dataclass(frozen=True)
class DisabledProvider:
    name: str = "disabled"

    async def complete(self, messages: list[dict[str, str]]) -> str:
        raise ProviderUnavailable("Local model generation is disabled.")


def local_endpoint(value: str) -> str:
    """Permit explicit loopback origins only; no userinfo, proxy or redirect."""
    try:
        url = urlsplit(value)
        port = url.port
        host = url.hostname
        if (
            url.scheme not in {"http", "https"}
            or host not in {"127.0.0.1", "::1", "localhost"}
            or url.username is not None
            or url.password is not None
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
        ):
            raise ValueError
        # Avoid DNS lookups for the default localhost alias.
        host = "127.0.0.1" if host == "localhost" else host
        if host == "::1":
            host = "[::1]"
        return f"{url.scheme}://{host}" + (f":{port}" if port is not None else "")
    except (ValueError, TypeError):
        raise ProviderUnavailable("Configure an explicit local Ollama loopback URL.") from None


@dataclass(frozen=True)
class OllamaProvider:
    endpoint: str
    name: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    async def complete(self, messages: list[dict[str, str]]) -> str:
        endpoint = local_endpoint(self.endpoint)
        if not self.name or self.timeout_seconds <= 0:
            raise ProviderUnavailable("Local model configuration is invalid.")
        try:
            # Per-call hard deadline covers the entire HTTP request, not merely
            # the interval between reads. No automatic transport retries.
            async with asyncio.timeout(self.timeout_seconds):
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(self.timeout_seconds, connect=min(5.0, self.timeout_seconds)),
                    trust_env=False, follow_redirects=False,
                ) as client:
                    response = await client.post(
                        endpoint + "/api/chat",
                        json={
                            "model": self.name,
                            "format": "json",
                            "stream": False,
                            "messages": messages,
                            "options": {"temperature": 0, "num_predict": 1500},
                        },
                    )
                    response.raise_for_status()
                    answer = response.json()["message"]["content"]
                    if not isinstance(answer, str) or not answer or len(answer) > MAX_RESPONSE_CHARS:
                        raise ValueError
                    return answer
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
            # Never forward request bodies, raw model responses or endpoint
            # exceptions to API clients. Cancellation is not swallowed.
            raise ProviderUnavailable("Local model unavailable or returned an invalid response.") from None


def create_provider(config) -> ModelProvider:
    if not inference_enabled():
        return DisabledProvider()
    return OllamaProvider(local_endpoint(config.ollama_url), config.ollama_model)
