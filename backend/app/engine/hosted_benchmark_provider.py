"""Explicit, synthetic-benchmark-only remote inference transports.

No live API route or workspace input selects these providers. Endpoints are
fixed, keys never appear in repr/errors, and no automatic retry/fallback.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass,field,replace
import json
import os
import re

import httpx

from .model_provider import MAX_RESPONSE_CHARS,ProviderUnavailable
from .privacy_egress import EgressBlocked,prepare_egress

_MAX_WIRE_BYTES=512_000
_MAX_PROMPT_BYTES=48_000
_GROQ_MODELS=frozenset({"openai/gpt-oss-20b","openai/gpt-oss-120b","qwen/qwen3.6-27b"})
_CF_MODELS=frozenset({"@cf/google/gemma-4-26b-a4b-it","@cf/zai-org/glm-4.7-flash"})
_GEMINI_MODELS=frozenset({"gemini-2.5-flash-lite"})
_NVIDIA_MODELS=frozenset({"nvidia/nemotron-3.5-lightning-30b-a3b"})
PROVIDERS=("groq","cloudflare","openrouter","gemini","nvidia")


@dataclass(frozen=True)
class HostedBenchmarkProvider:
    provider:str
    model:str
    endpoint:str=field(repr=False)
    token:str=field(repr=False)
    timeout_seconds:float=45.0
    receipt_sink:object=field(default=None,repr=False,compare=False)
    synthetic_preview_sink:object=field(default=None,repr=False,compare=False)
    account_id:str|None=field(default=None,repr=False)
    max_tokens:int=1500

    @property
    def name(self):
        return f"{self.provider}:{self.model}"

    async def complete(self,messages):
        try:
            _guard()
            # Re-check the route; direct construction cannot redirect secrets.
            if self.endpoint!=_endpoint(self.provider,self.model,self.account_id):
                raise ValueError
            if (not _valid_token(self.token) or not 0<self.timeout_seconds<=60
                or type(self.max_tokens) is not int or not 1<=self.max_tokens<=1500):
                raise ValueError
            if len(messages)>4 or not all(
                type(m) is dict and set(m)=={"role","content"}
                and m["role"] in {"system","user"}
                and isinstance(m["content"],str) for m in messages):
                raise ValueError
            if len(json.dumps(messages,ensure_ascii=True).encode())>_MAX_PROMPT_BYTES:
                raise ValueError
            payload={"model":self.model,"messages":messages,"stream":False,
                     "temperature":0,"max_tokens":self.max_tokens}
            # Request native JSON output for these explicitly tested Workers AI models.
            # The strict local draft parser and all policy checks still apply.
            if self.provider == "cloudflare":
                payload["response_format"] = {"type": "json_object"}
            try:
                prepared=prepare_egress(payload)
            except EgressBlocked as blocked:
                if self.receipt_sink is not None:
                    self.receipt_sink(blocked.receipt)
                raise
            # JSON-only prompt + strict draft parser is shared across all models;
            # provider-specific JSON mode is not assumed to be supported.
            async with asyncio.timeout(self.timeout_seconds):
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(self.timeout_seconds,connect=5),
                    trust_env=False,follow_redirects=False,
                ) as client:
                    if self.receipt_sink is not None:
                        self.receipt_sink(replace(prepared.receipt,status="dispatch_attempted"))
                    # Preview is opt-in, benchmark-only; never includes credentials.
                    if self.synthetic_preview_sink is not None:
                        self.synthetic_preview_sink(prepared.receipt.receipt_id,prepared.body)
                    async with client.stream("POST",self.endpoint,content=prepared.body,
                        headers={"Authorization":f"Bearer {self.token}","Accept":"application/json",
                                 "Content-Type":"application/json"}) as response:
                        if self.receipt_sink is not None:
                            self.receipt_sink(replace(prepared.receipt,status="http_response_received"))
                        response.raise_for_status()
                        data=bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(data)+len(chunk)>_MAX_WIRE_BYTES:
                                raise ValueError
                            data.extend(chunk)
            obj=json.loads(data)
            answer=obj["choices"][0]["message"]["content"]
            if not isinstance(answer,str) or not answer or len(answer)>MAX_RESPONSE_CHARS:
                raise ValueError
            return answer
        except (httpx.HTTPError,TimeoutError,ValueError,KeyError,TypeError,IndexError):
            raise ProviderUnavailable("Hosted benchmark provider unavailable or invalid response.") from None


def _endpoint(provider,model,account_id=None):
    if provider!="cloudflare" and account_id is not None:
        raise ValueError("Unexpected provider account.")
    if provider=="groq" and model in _GROQ_MODELS:
        return "https://api.groq.com/openai/v1/chat/completions"
    if provider=="cloudflare" and model in _CF_MODELS:
        if isinstance(account_id,str) and re.fullmatch(r"[a-fA-F0-9]{32}",account_id):
            return f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1/chat/completions"
    if provider=="openrouter" and re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+:free",model):
        return "https://openrouter.ai/api/v1/chat/completions"
    if provider=="gemini" and model in _GEMINI_MODELS:
        return "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    if provider=="nvidia" and model in _NVIDIA_MODELS:
        return "https://integrate.api.nvidia.com/v1/chat/completions"
    raise ValueError("Unsupported hosted benchmark provider, model or account.")


def _valid_token(token):
    return (isinstance(token,str) and 1<=len(token)<=4096 and token.isascii()
            and all(32<ord(c)<=126 for c in token))


def _guard():
    if os.getenv("MORPHY_HOSTED_BENCHMARK_ENABLED")!="1" or os.getenv("VERCEL"):
        raise ProviderUnavailable("Hosted benchmark is disabled.")
    # Operator must confirm the provider account is free/no automatic billing.
    # A model allowlist alone cannot guarantee the account has no paid plan.
    if os.getenv("MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED")!="1":
        raise ProviderUnavailable("Confirm free account and disabled billing before benchmarking.")


def explicit_benchmark_provider(provider,model,token,account_id=None,*,receipt_sink=None,
                                synthetic_preview_sink=None,max_tokens=1500):
    """Trusted synthetic caller only: fixed endpoint and explicit account."""
    _guard()
    try:
        endpoint=_endpoint(provider,model,account_id)
        if not _valid_token(token) or type(max_tokens) is not int or not 1<=max_tokens<=1500:
            raise ValueError
        return HostedBenchmarkProvider(provider,model,endpoint,token,receipt_sink=receipt_sink,
            synthetic_preview_sink=synthetic_preview_sink,account_id=account_id,max_tokens=max_tokens)
    except (ValueError,KeyError,TypeError):
        raise ProviderUnavailable("Hosted benchmark configuration unavailable.") from None


def create_benchmark_provider(provider,model,*,receipt_sink=None,synthetic_preview_sink=None):
    _guard()
    try:
        env_key={"groq":"MORPHY_GROQ_API_KEY","cloudflare":"MORPHY_CF_AI_TOKEN",
                 "openrouter":"MORPHY_OPENROUTER_API_KEY","gemini":"MORPHY_GEMINI_API_KEY",
                 "nvidia":"MORPHY_NVIDIA_API_KEY"}[provider]
        account=os.getenv("MORPHY_CF_ACCOUNT_ID","") if provider=="cloudflare" else None
        return explicit_benchmark_provider(provider,model,os.getenv(env_key,""),account,
            receipt_sink=receipt_sink,synthetic_preview_sink=synthetic_preview_sink)
    except (ValueError,KeyError,TypeError):
        raise ProviderUnavailable("Hosted benchmark configuration unavailable.") from None


@dataclass
class RequestBudget:
    delegate:object=field(repr=False)
    remaining:int
    attempted:int=0

    @property
    def name(self):
        return self.delegate.name

    async def complete(self,messages):
        if self.remaining<=0:
            raise ProviderUnavailable("Benchmark request budget exhausted.")
        self.remaining-=1
        self.attempted+=1
        return await self.delegate.complete(messages)
