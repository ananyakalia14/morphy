"""Unified, fail-closed AI provider gateway covering six providers.

Supports the five hosted free-tier-confirmed providers from
``hosted_benchmark_provider`` (``groq``, ``cloudflare``, ``openrouter``,
``gemini``, ``nvidia``) and optional local loopback ``ollama`` from
``model_provider``.

Security & governance invariants:
- Explicit provider + model selection on every call; no automatic cross-provider
  fallback. Fallback attempts without valid signed, tenant-scoped authorization
  raise ``CrossProviderFallbackBlocked``.
- Reuses ``hosted_benchmark_provider._endpoint`` / ``_valid_token`` and
  ``model_provider.local_endpoint`` directly rather than duplicating allowlists.
- Runs ``privacy_egress.prepare_egress`` unconditionally before ANY external
  provider dispatch; ``EgressBlocked`` prevents dispatch completely.
- Refuses paid inference unless ``MORPHY_ALLOW_PAID_INFERENCE == "1"`` (default
  ``"0"``). All free/local catalog entries report ``estimated_cost_usd == 0.0``
  and ``live_verified == False``.
- Enforces tenant-scoped request and token quotas via a pluggable store, hard
  per-call deadlines, bounded prompt/response/wire sizes, and safe error
  redaction (API keys, prompts, and raw upstream errors never escape).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence

from . import hosted_benchmark_provider as _hosted
from . import model_provider as _local
from .privacy_egress import EgressBlocked, EgressReceipt, prepare_egress

GATEWAY_PROVIDERS: tuple[str, ...] = (*_hosted.PROVIDERS, "ollama")
EXTERNAL_PROVIDERS: frozenset[str] = frozenset(_hosted.PROVIDERS)
MAX_PROMPT_BYTES: int = _hosted._MAX_PROMPT_BYTES
MAX_WIRE_BYTES: int = _hosted._MAX_WIRE_BYTES
MAX_RESPONSE_CHARS: int = _local.MAX_RESPONSE_CHARS
MAX_TOKENS_LIMIT: int = 1500
MAX_TIMEOUT_SECONDS: float = 60.0
DEFAULT_TIMEOUT_SECONDS: float = 45.0
MAX_MESSAGES: int = 4

_SECRET_PATTERN = re.compile(
    r"(?i)(?:\b(?:sk[-_]|gsk_|nvapi-|AIza|gh[pousr]_|xox[baprs]-)[a-z0-9._-]{6,}"
    r"|\bAKIA[A-Z0-9]{16}\b"
    r"|\bbearer\s+[a-z0-9._~-]{8,})"
)

_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_OPENROUTER_FREE_RE = re.compile(r"^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+:free$")

ProviderTier = Literal["free_confirmed_required", "local_optional", "paid"]
CatalogTier = Literal["free_confirmed_required", "local_optional"]


class CrossProviderFallbackBlocked(RuntimeError):
    """Raised when cross-provider fallback is attempted without signed authorization."""


class QuotaExceededError(RuntimeError):
    """Raised when a tenant exceeds its configured request or token quota."""


class PaidInferenceBlocked(RuntimeError):
    """Raised when paid or non-allowlisted model inference is disabled."""


def paid_inference_allowed(env: Mapping[str, str] | None = None) -> bool:
    """Return True only when ``MORPHY_ALLOW_PAID_INFERENCE`` is explicitly ``'1'``."""
    environ = env if env is not None else os.environ
    return environ.get("MORPHY_ALLOW_PAID_INFERENCE", "0") == "1"


def redact_sensitive(text: str, secrets: Sequence[str] = ()) -> str:
    """Scrub explicit secrets and common API-key/token patterns from text."""
    if not isinstance(text, str):
        return "[REDACTED]"
    redacted = text
    for secret in secrets:
        if isinstance(secret, str) and secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    return _SECRET_PATTERN.sub("[REDACTED]", redacted)


def estimate_tokens(text: str) -> int:
    """Deterministic conservative token estimate from UTF-8 byte length."""
    if not text:
        return 0
    return max(1, (len(text.encode("utf-8")) + 3) // 4)


@dataclass(frozen=True)
class TokenUsage:
    """Per-request or cumulative tenant token accounting."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0

    def __post_init__(self) -> None:
        for name, val in (
            ("prompt_tokens", self.prompt_tokens),
            ("completion_tokens", self.completion_tokens),
            ("total_tokens", self.total_tokens),
        ):
            if type(val) is not int or val < 0:
                raise ValueError(f"{name} must be a non-negative integer.")
        if self.total_tokens != self.prompt_tokens + self.completion_tokens:
            raise ValueError("total_tokens must equal prompt_tokens + completion_tokens.")
        if (
            isinstance(self.estimated_cost_usd, bool)
            or not isinstance(self.estimated_cost_usd, (int, float))
            or not math.isfinite(self.estimated_cost_usd)
            or self.estimated_cost_usd < 0.0
        ):
            raise ValueError("estimated_cost_usd must be a finite non-negative number.")
        object.__setattr__(self, "estimated_cost_usd", float(self.estimated_cost_usd))

    def add(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            estimated_cost_usd=round(self.estimated_cost_usd + other.estimated_cost_usd, 8),
        )


@dataclass(frozen=True)
class ModelCapability:
    """Static capability descriptor for a cataloged provider/model entry."""

    provider: str
    model: str
    context_window: int
    supports_json_mode: bool
    supports_sql_generation: bool
    tier: ProviderTier
    live_verified: bool = False
    is_pattern: bool = False
    cost_per_1k_prompt_usd: float = 0.0
    cost_per_1k_completion_usd: float = 0.0
    notes: str = ""


@dataclass(frozen=True)
class ProviderCatalogEntry:
    """Discovery metadata for a supported AI provider."""

    provider: str
    display_name: str
    tier: CatalogTier
    endpoint_kind: Literal["fixed_https", "loopback_only"]
    requires_account_id: bool
    requires_free_confirmation: bool
    requires_egress_inspection: bool
    allowlist_mode: Literal["exact", "free_suffix_pattern", "local_configured"]
    live_verified: bool = False
    models: tuple[ModelCapability, ...] = ()


def _build_provider_catalog() -> dict[str, ProviderCatalogEntry]:
    """Build catalog directly from the real allowlists in existing modules."""
    # Hosted providers intentionally set supports_json_mode=False because
    # hosted_benchmark_provider relies on JSON-only prompting + strict parser
    # rather than assuming provider-specific JSON mode.
    groq_models = tuple(
        ModelCapability(
            provider="groq",
            model=model,
            context_window=131_072,
            supports_json_mode=False,
            supports_sql_generation=True,
            tier="free_confirmed_required",
            live_verified=False,
        )
        for model in sorted(_hosted._GROQ_MODELS)
    )
    cf_models = tuple(
        ModelCapability(
            provider="cloudflare",
            model=model,
            context_window=131_072,
            supports_json_mode=False,
            supports_sql_generation=True,
            tier="free_confirmed_required",
            live_verified=False,
        )
        for model in sorted(_hosted._CF_MODELS)
    )
    openrouter_models = (
        ModelCapability(
            provider="openrouter",
            model="*/*:free",
            context_window=32_768,
            supports_json_mode=False,
            supports_sql_generation=True,
            tier="free_confirmed_required",
            live_verified=False,
            is_pattern=True,
            notes="Validated by hosted_benchmark_provider._endpoint (:free suffix only).",
        ),
    )
    gemini_models = tuple(
        ModelCapability(
            provider="gemini",
            model=model,
            context_window=1_048_576,
            supports_json_mode=False,
            supports_sql_generation=True,
            tier="free_confirmed_required",
            live_verified=False,
        )
        for model in sorted(_hosted._GEMINI_MODELS)
    )
    nvidia_models = tuple(
        ModelCapability(
            provider="nvidia",
            model=model,
            context_window=131_072,
            supports_json_mode=False,
            supports_sql_generation=True,
            tier="free_confirmed_required",
            live_verified=False,
        )
        for model in sorted(_hosted._NVIDIA_MODELS)
    )
    ollama_models = (
        ModelCapability(
            provider="ollama",
            model="qwen2.5-coder:7b",
            context_window=32_768,
            supports_json_mode=True,
            supports_sql_generation=True,
            tier="local_optional",
            live_verified=False,
            notes="Default local loopback model from config.py; not live-verified.",
        ),
        ModelCapability(
            provider="ollama",
            model="*",
            context_window=32_768,
            supports_json_mode=True,
            supports_sql_generation=True,
            tier="local_optional",
            live_verified=False,
            is_pattern=True,
            notes="Any locally pulled Ollama model via loopback endpoint only.",
        ),
    )
    return {
        "cloudflare": ProviderCatalogEntry(
            provider="cloudflare",
            display_name="Cloudflare Workers AI",
            tier="free_confirmed_required",
            endpoint_kind="fixed_https",
            requires_account_id=True,
            requires_free_confirmation=True,
            requires_egress_inspection=True,
            allowlist_mode="exact",
            live_verified=False,
            models=cf_models,
        ),
        "groq": ProviderCatalogEntry(
            provider="groq",
            display_name="Groq",
            tier="free_confirmed_required",
            endpoint_kind="fixed_https",
            requires_account_id=False,
            requires_free_confirmation=True,
            requires_egress_inspection=True,
            allowlist_mode="exact",
            live_verified=False,
            models=groq_models,
        ),
        "openrouter": ProviderCatalogEntry(
            provider="openrouter",
            display_name="OpenRouter (:free only)",
            tier="free_confirmed_required",
            endpoint_kind="fixed_https",
            requires_account_id=False,
            requires_free_confirmation=True,
            requires_egress_inspection=True,
            allowlist_mode="free_suffix_pattern",
            live_verified=False,
            models=openrouter_models,
        ),
        "gemini": ProviderCatalogEntry(
            provider="gemini",
            display_name="Google Gemini (OpenAI-compat)",
            tier="free_confirmed_required",
            endpoint_kind="fixed_https",
            requires_account_id=False,
            requires_free_confirmation=True,
            requires_egress_inspection=True,
            allowlist_mode="exact",
            live_verified=False,
            models=gemini_models,
        ),
        "nvidia": ProviderCatalogEntry(
            provider="nvidia",
            display_name="NVIDIA Build",
            tier="free_confirmed_required",
            endpoint_kind="fixed_https",
            requires_account_id=False,
            requires_free_confirmation=True,
            requires_egress_inspection=True,
            allowlist_mode="exact",
            live_verified=False,
            models=nvidia_models,
        ),
        "ollama": ProviderCatalogEntry(
            provider="ollama",
            display_name="Ollama (local loopback)",
            tier="local_optional",
            endpoint_kind="loopback_only",
            requires_account_id=False,
            requires_free_confirmation=False,
            requires_egress_inspection=False,
            allowlist_mode="local_configured",
            live_verified=False,
            models=ollama_models,
        ),
    }


_PROVIDER_CATALOG: dict[str, ProviderCatalogEntry] = _build_provider_catalog()


def list_providers() -> tuple[ProviderCatalogEntry, ...]:
    """Discover all six supported providers with static metadata (live_verified=False)."""
    return tuple(_PROVIDER_CATALOG[name] for name in GATEWAY_PROVIDERS)


def list_models(provider: str) -> tuple[ModelCapability, ...]:
    """Discover allowlisted model capabilities for a single provider."""
    entry = _PROVIDER_CATALOG.get(provider)
    if entry is None:
        raise ValueError(f"Unsupported AI provider: {provider!r}")
    return entry.models


def _is_allowlisted_free_or_local_model(provider: str, model: str) -> bool:
    if not isinstance(model, str) or not model.strip():
        return False
    if provider == "groq":
        return model in _hosted._GROQ_MODELS
    if provider == "cloudflare":
        return model in _hosted._CF_MODELS
    if provider == "openrouter":
        return _OPENROUTER_FREE_RE.fullmatch(model) is not None
    if provider == "gemini":
        return model in _hosted._GEMINI_MODELS
    if provider == "nvidia":
        return model in _hosted._NVIDIA_MODELS
    if provider == "ollama":
        return True
    return False


@dataclass(frozen=True)
class AIRequest:
    """Explicit provider/model inference request with tenant and egress metadata."""

    tenant_id: str
    provider: str
    model: str
    messages: tuple[dict[str, str], ...] = field(repr=False)
    max_tokens: int = MAX_TOKENS_LIMIT
    temperature: float = 0.0
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    account_id: str | None = field(default=None, repr=False)
    sensitive_values: tuple[str, ...] = field(default=(), repr=False)
    json_mode: bool = False
    fallback_providers: tuple[str, ...] = ()
    previous_provider: str | None = None
    fallback_authorization: str | None = field(default=None, repr=False)
    is_paid: bool = False
    request_id: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.messages, list):
            object.__setattr__(self, "messages", tuple(self.messages))
        if isinstance(self.fallback_providers, list):
            object.__setattr__(self, "fallback_providers", tuple(self.fallback_providers))
        if isinstance(self.sensitive_values, list):
            object.__setattr__(self, "sensitive_values", tuple(self.sensitive_values))


@dataclass(frozen=True)
class AIResponse:
    """Normalized provider response without leaking raw secrets in repr."""

    provider: str
    model: str
    content: str = field(repr=False)
    usage: TokenUsage
    latency_ms: float = 0.0
    egress_receipt: EgressReceipt | None = None
    fallback_used: bool = False
    live_verified: bool = False
    metadata: dict[str, Any] = field(default_factory=dict, repr=False)


class AIProviderAdapter(Protocol):
    """Unified adapter contract implemented by real and mocked transports."""

    provider: str

    async def complete(
        self,
        request: AIRequest,
        *,
        prepared_body: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> AIResponse: ...


@dataclass(frozen=True)
class TenantQuotaPolicy:
    """Per-tenant request and token ceilings."""

    max_requests: int = 100
    max_total_tokens: int = 200_000
    max_prompt_tokens: int = 150_000
    max_completion_tokens: int = 50_000

    def __post_init__(self) -> None:
        for name, val in (
            ("max_requests", self.max_requests),
            ("max_total_tokens", self.max_total_tokens),
            ("max_prompt_tokens", self.max_prompt_tokens),
            ("max_completion_tokens", self.max_completion_tokens),
        ):
            if type(val) is not int or val < 0:
                raise ValueError(f"{name} must be a non-negative integer.")


class TenantQuotaStore(Protocol):
    """Pluggable tenant-scoped quota and token accounting backend."""

    def reserve(
        self,
        tenant_id: str,
        estimated_prompt_tokens: int,
        policy: TenantQuotaPolicy,
    ) -> None: ...

    def commit(
        self,
        tenant_id: str,
        reserved_prompt_tokens: int,
        actual_usage: TokenUsage,
    ) -> TokenUsage: ...

    def release(self, tenant_id: str, reserved_prompt_tokens: int) -> None: ...

    def get_usage(self, tenant_id: str) -> TokenUsage: ...

    def get_request_count(self, tenant_id: str) -> int: ...


@dataclass
class _TenantBucket:
    requests: int = 0
    pending_prompt_tokens: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)


class InMemoryTenantQuotaStore:
    """Thread-safe in-memory quota & token accounting isolated by tenant_id."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, _TenantBucket] = {}

    def reserve(
        self,
        tenant_id: str,
        estimated_prompt_tokens: int,
        policy: TenantQuotaPolicy,
    ) -> None:
        with self._lock:
            bucket = self._buckets.setdefault(tenant_id, _TenantBucket())
            if bucket.requests + 1 > policy.max_requests:
                raise QuotaExceededError("Tenant request quota exceeded.")
            projected_prompt = (
                bucket.usage.prompt_tokens + bucket.pending_prompt_tokens + estimated_prompt_tokens
            )
            projected_total = (
                bucket.usage.total_tokens + bucket.pending_prompt_tokens + estimated_prompt_tokens
            )
            if projected_prompt > policy.max_prompt_tokens:
                raise QuotaExceededError("Tenant prompt token quota exceeded.")
            if projected_total > policy.max_total_tokens:
                raise QuotaExceededError("Tenant total token quota exceeded.")
            if bucket.usage.completion_tokens >= policy.max_completion_tokens:
                raise QuotaExceededError("Tenant completion token quota exceeded.")
            bucket.requests += 1
            bucket.pending_prompt_tokens += estimated_prompt_tokens

    def commit(
        self,
        tenant_id: str,
        reserved_prompt_tokens: int,
        actual_usage: TokenUsage,
    ) -> TokenUsage:
        with self._lock:
            bucket = self._buckets.setdefault(tenant_id, _TenantBucket())
            bucket.pending_prompt_tokens = max(
                0, bucket.pending_prompt_tokens - reserved_prompt_tokens
            )
            bucket.usage = bucket.usage.add(actual_usage)
            return bucket.usage

    def release(self, tenant_id: str, reserved_prompt_tokens: int) -> None:
        with self._lock:
            bucket = self._buckets.get(tenant_id)
            if bucket is None:
                return
            bucket.pending_prompt_tokens = max(
                0, bucket.pending_prompt_tokens - reserved_prompt_tokens
            )

    def get_usage(self, tenant_id: str) -> TokenUsage:
        with self._lock:
            bucket = self._buckets.get(tenant_id)
            return bucket.usage if bucket is not None else TokenUsage()

    def get_request_count(self, tenant_id: str) -> int:
        with self._lock:
            bucket = self._buckets.get(tenant_id)
            return bucket.requests if bucket is not None else 0


def sign_fallback_authorization(
    signing_key: bytes,
    *,
    tenant_id: str,
    source_provider: str,
    target_providers: Sequence[str],
    expires_at: int,
) -> str:
    """Create an HMAC-SHA256 tenant-scoped authorization token for explicit fallback."""
    if not isinstance(signing_key, (bytes, bytearray)) or len(signing_key) < 16:
        raise ValueError("signing_key must be at least 16 bytes.")
    targets = tuple(target_providers)
    if not targets:
        raise ValueError("target_providers must not be empty.")
    payload = json.dumps(
        {
            "tenant_id": tenant_id,
            "source_provider": source_provider,
            "target_providers": list(targets),
            "expires_at": int(expires_at),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    sig = hmac.new(bytes(signing_key), payload, hashlib.sha256).hexdigest()
    return f"{int(expires_at)}.{sig}"


def verify_fallback_authorization(
    signing_key: bytes | None,
    token: str | None,
    *,
    tenant_id: str,
    source_provider: str,
    target_providers: Sequence[str],
    now: float | None = None,
) -> bool:
    """Verify a signed, unexpired, tenant-and-provider-scoped fallback grant."""
    if not signing_key or not isinstance(token, str) or "." not in token:
        return False
    exp_part, sig_part = token.split(".", 1)
    if not exp_part.isdigit() or not re.fullmatch(r"[0-9a-f]{64}", sig_part):
        return False
    expires_at = int(exp_part)
    current = time.time() if now is None else now
    if expires_at < current:
        return False
    expected = sign_fallback_authorization(
        signing_key,
        tenant_id=tenant_id,
        source_provider=source_provider,
        target_providers=target_providers,
        expires_at=expires_at,
    )
    return hmac.compare_digest(token, expected)


class HostedGatewayAdapter:
    """Adapter delegating to ``hosted_benchmark_provider.explicit_benchmark_provider``."""

    def __init__(
        self,
        provider: str,
        api_key: str,
        *,
        account_id: str | None = None,
        receipt_sink: Callable[[EgressReceipt], Any] | None = None,
    ) -> None:
        if provider not in EXTERNAL_PROVIDERS:
            raise ValueError(f"Unsupported hosted provider: {provider!r}")
        if not _hosted._valid_token(api_key):
            raise ValueError("Invalid hosted provider token.")
        self.provider = provider
        self._api_key = api_key
        self._account_id = account_id
        self._receipt_sink = receipt_sink

    def __repr__(self) -> str:
        return f"HostedGatewayAdapter(provider={self.provider!r})"

    async def complete(
        self,
        request: AIRequest,
        *,
        prepared_body: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> AIResponse:
        account = request.account_id if request.account_id is not None else self._account_id
        engine = _hosted.explicit_benchmark_provider(
            self.provider,
            request.model,
            self._api_key,
            account,
            receipt_sink=self._receipt_sink,
            max_tokens=request.max_tokens,
        )
        t0 = time.perf_counter()
        content = await engine.complete(list(request.messages))
        latency_ms = round((time.perf_counter() - t0) * 1000, 3)
        prompt_tok = estimate_tokens(json.dumps(list(request.messages), ensure_ascii=True))
        comp_tok = estimate_tokens(content)
        return AIResponse(
            provider=self.provider,
            model=request.model,
            content=content,
            usage=TokenUsage(
                prompt_tokens=prompt_tok,
                completion_tokens=comp_tok,
                total_tokens=prompt_tok + comp_tok,
                estimated_cost_usd=0.0,
            ),
            latency_ms=latency_ms,
            fallback_used=False,
            live_verified=False,
        )


class OllamaGatewayAdapter:
    """Adapter delegating strictly to loopback ``model_provider.OllamaProvider``."""

    def __init__(self, endpoint: str = "http://127.0.0.1:11434") -> None:
        self.provider = "ollama"
        self.endpoint = _local.local_endpoint(endpoint)

    async def complete(
        self,
        request: AIRequest,
        *,
        prepared_body: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> AIResponse:
        effective_timeout = (
            timeout_seconds if timeout_seconds is not None else request.timeout_seconds
        )
        engine = _local.OllamaProvider(self.endpoint, request.model, effective_timeout)
        t0 = time.perf_counter()
        content = await engine.complete(list(request.messages))
        latency_ms = round((time.perf_counter() - t0) * 1000, 3)
        prompt_tok = estimate_tokens(json.dumps(list(request.messages), ensure_ascii=True))
        comp_tok = estimate_tokens(content)
        return AIResponse(
            provider="ollama",
            model=request.model,
            content=content,
            usage=TokenUsage(
                prompt_tokens=prompt_tok,
                completion_tokens=comp_tok,
                total_tokens=prompt_tok + comp_tok,
                estimated_cost_usd=0.0,
            ),
            latency_ms=latency_ms,
            fallback_used=False,
            live_verified=False,
        )


class AIGateway:
    """Fail-closed gateway enforcing egress, quotas, cost refusal, and no fallback."""

    def __init__(
        self,
        adapters: Mapping[str, AIProviderAdapter] | None = None,
        *,
        quota_store: TenantQuotaStore | None = None,
        default_quota: TenantQuotaPolicy | None = None,
        tenant_quotas: Mapping[str, TenantQuotaPolicy] | None = None,
        receipt_sink: Callable[[EgressReceipt], Any] | None = None,
        fallback_signing_key: bytes | None = None,
        enforce_egress_on_local: bool = False,
        max_timeout_seconds: float = MAX_TIMEOUT_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if max_timeout_seconds <= 0 or max_timeout_seconds > MAX_TIMEOUT_SECONDS:
            raise ValueError("max_timeout_seconds must be in (0, 60].")
        self._adapters: dict[str, AIProviderAdapter] = {}
        for name, adapter in (adapters or {}).items():
            self.register_adapter(name, adapter)
        self._quota_store: TenantQuotaStore = (
            quota_store if quota_store is not None else InMemoryTenantQuotaStore()
        )
        self._default_quota = default_quota if default_quota is not None else TenantQuotaPolicy()
        self._tenant_quotas = dict(tenant_quotas or {})
        self._receipt_sink = receipt_sink
        self._fallback_signing_key = fallback_signing_key
        self._enforce_egress_on_local = enforce_egress_on_local
        self._max_timeout_seconds = float(max_timeout_seconds)
        self._clock = clock

    def register_adapter(self, provider: str, adapter: AIProviderAdapter) -> None:
        if provider not in _PROVIDER_CATALOG:
            raise ValueError(f"Unsupported AI provider: {provider!r}")
        adapter_provider = getattr(adapter, "provider", None)
        if adapter_provider != provider:
            raise ValueError(
                f"Adapter provider {adapter_provider!r} does not match registration {provider!r}."
            )
        self._adapters[provider] = adapter

    @staticmethod
    def list_providers() -> tuple[ProviderCatalogEntry, ...]:
        return list_providers()

    @staticmethod
    def list_models(provider: str) -> tuple[ModelCapability, ...]:
        return list_models(provider)

    def get_usage(self, tenant_id: str) -> TokenUsage:
        self._validate_tenant(tenant_id)
        return self._quota_store.get_usage(tenant_id)

    def get_request_count(self, tenant_id: str) -> int:
        self._validate_tenant(tenant_id)
        return self._quota_store.get_request_count(tenant_id)

    def _quota_policy(self, tenant_id: str) -> TenantQuotaPolicy:
        return self._tenant_quotas.get(tenant_id, self._default_quota)

    @staticmethod
    def _validate_tenant(tenant_id: str) -> None:
        if not isinstance(tenant_id, str) or not _TENANT_ID_RE.fullmatch(tenant_id):
            raise ValueError("Invalid tenant_id.")

    def _check_fallback_policy(self, request: AIRequest) -> None:
        now = self._clock() if self._clock is not None else None
        if request.fallback_providers:
            if not verify_fallback_authorization(
                self._fallback_signing_key,
                request.fallback_authorization,
                tenant_id=request.tenant_id,
                source_provider=request.provider,
                target_providers=request.fallback_providers,
                now=now,
            ):
                raise CrossProviderFallbackBlocked(
                    "Cross-provider fallback is blocked without signed, tenant-scoped authorization."
                )
        if request.previous_provider is not None and request.previous_provider != request.provider:
            if not verify_fallback_authorization(
                self._fallback_signing_key,
                request.fallback_authorization,
                tenant_id=request.tenant_id,
                source_provider=request.previous_provider,
                target_providers=(request.provider,),
                now=now,
            ):
                raise CrossProviderFallbackBlocked(
                    "Cross-provider fallback is blocked without signed, tenant-scoped authorization."
                )

    def _validate_request_bounds(self, request: AIRequest) -> bytes:
        self._validate_tenant(request.tenant_id)
        if request.provider not in _PROVIDER_CATALOG:
            raise ValueError(f"Unsupported AI provider: {request.provider!r}")
        if not isinstance(request.model, str) or not request.model.strip():
            raise ValueError("Explicit model identifier is required.")
        if type(request.max_tokens) is not int or not 1 <= request.max_tokens <= MAX_TOKENS_LIMIT:
            raise ValueError(f"max_tokens must be an integer in [1, {MAX_TOKENS_LIMIT}].")
        if (
            isinstance(request.temperature, bool)
            or not isinstance(request.temperature, (int, float))
            or not math.isfinite(request.temperature)
            or not 0.0 <= request.temperature <= 2.0
        ):
            raise ValueError("temperature must be a finite number in [0.0, 2.0].")
        if (
            isinstance(request.timeout_seconds, bool)
            or not isinstance(request.timeout_seconds, (int, float))
            or not math.isfinite(request.timeout_seconds)
            or not 0.0 < request.timeout_seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise ValueError(f"timeout_seconds must be in (0, {MAX_TIMEOUT_SECONDS}].")
        messages = request.messages
        if (
            not isinstance(messages, tuple)
            or not 1 <= len(messages) <= MAX_MESSAGES
            or not all(
                type(m) is dict
                and set(m) == {"role", "content"}
                and m["role"] in {"system", "user"}
                and isinstance(m["content"], str)
                for m in messages
            )
        ):
            raise ValueError("Invalid messages envelope.")
        serialized = json.dumps(list(messages), ensure_ascii=True).encode("utf-8")
        if len(serialized) > MAX_PROMPT_BYTES:
            raise ValueError("Prompt exceeds maximum allowed byte budget.")
        return serialized

    def _check_cost_and_allowlist(self, request: AIRequest) -> None:
        allow_paid = paid_inference_allowed()
        if request.is_paid and not allow_paid:
            raise PaidInferenceBlocked(
                "Paid inference is disabled (MORPHY_ALLOW_PAID_INFERENCE != '1')."
            )
        if request.provider in EXTERNAL_PROVIDERS:
            if not _is_allowlisted_free_or_local_model(request.provider, request.model):
                if not allow_paid:
                    raise PaidInferenceBlocked(
                        f"Model {request.model!r} is not on the free allowlist for {request.provider!r}."
                    )
                raise _local.ProviderUnavailable(
                    "Unsupported model for fixed hosted endpoint."
                )
            # Delegate exact endpoint & Cloudflare account_id checks to hosted_benchmark_provider.
            try:
                _hosted._endpoint(request.provider, request.model, request.account_id)
            except (ValueError, TypeError):
                raise _local.ProviderUnavailable(
                    "Unsupported provider, model, or account configuration."
                ) from None

    async def complete(self, request: AIRequest) -> AIResponse:
        """Execute one governed, explicit-provider call with zero cross-provider fallback."""
        serialized_messages = self._validate_request_bounds(request)
        self._check_fallback_policy(request)
        self._check_cost_and_allowlist(request)

        adapter = self._adapters.get(request.provider)
        if adapter is None:
            raise _local.ProviderUnavailable(
                f"Provider '{request.provider}' is not configured."
            )

        payload = {
            "model": request.model,
            "messages": list(request.messages),
            "stream": False,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        prepared_body: bytes | None = None
        egress_receipt: EgressReceipt | None = None
        must_inspect = (
            request.provider in EXTERNAL_PROVIDERS or self._enforce_egress_on_local
        )
        if must_inspect:
            try:
                prepared = prepare_egress(payload, sensitive_values=request.sensitive_values)
            except EgressBlocked as blocked:
                if self._receipt_sink is not None:
                    self._receipt_sink(blocked.receipt)
                raise
            prepared_body = prepared.body
            egress_receipt = prepared.receipt

        estimated_prompt_tokens = estimate_tokens(serialized_messages.decode("utf-8"))
        policy = self._quota_policy(request.tenant_id)
        self._quota_store.reserve(request.tenant_id, estimated_prompt_tokens, policy)

        effective_timeout = min(float(request.timeout_seconds), self._max_timeout_seconds)
        t0 = time.perf_counter()
        committed = False
        try:
            if egress_receipt is not None and self._receipt_sink is not None:
                egress_receipt = replace(egress_receipt, status="dispatch_attempted")
                self._receipt_sink(egress_receipt)

            async with asyncio.timeout(effective_timeout):
                response = await adapter.complete(
                    request,
                    prepared_body=prepared_body,
                    timeout_seconds=effective_timeout,
                )

            if egress_receipt is not None and self._receipt_sink is not None:
                egress_receipt = replace(egress_receipt, status="http_response_received")
                self._receipt_sink(egress_receipt)

            if not isinstance(response, AIResponse):
                raise ValueError("Invalid adapter response type.")
            if response.provider != request.provider:
                raise CrossProviderFallbackBlocked(
                    "Adapter returned a response from a different provider than requested."
                )
            if not isinstance(response.content, str) or not response.content:
                raise ValueError("Empty or invalid response content.")
            if len(response.content) > MAX_RESPONSE_CHARS:
                raise ValueError("Response exceeds maximum character limit.")
            if len(response.content.encode("utf-8")) > MAX_WIRE_BYTES:
                raise ValueError("Response exceeds maximum wire byte limit.")
            if response.usage.estimated_cost_usd > 0.0 and not paid_inference_allowed():
                raise PaidInferenceBlocked(
                    "Paid inference response blocked (MORPHY_ALLOW_PAID_INFERENCE != '1')."
                )
            if response.fallback_used and not request.fallback_providers:
                raise CrossProviderFallbackBlocked(
                    "Adapter reported unexpected cross-provider fallback."
                )

            self._quota_store.commit(request.tenant_id, estimated_prompt_tokens, response.usage)
            committed = True
            measured_latency = (
                response.latency_ms
                if response.latency_ms > 0
                else round((time.perf_counter() - t0) * 1000, 3)
            )
            return replace(
                response,
                latency_ms=measured_latency,
                egress_receipt=egress_receipt if egress_receipt is not None else response.egress_receipt,
                live_verified=False,
            )
        except (
            CrossProviderFallbackBlocked,
            QuotaExceededError,
            PaidInferenceBlocked,
            EgressBlocked,
        ):
            raise
        except Exception:
            # Never propagate raw provider errors, API keys, or prompt text.
            # Never attempt cross-provider fallback on failure or timeout.
            raise _local.ProviderUnavailable(
                f"Provider '{request.provider}' unavailable or returned an invalid response."
            ) from None
        finally:
            if not committed:
                self._quota_store.release(request.tenant_id, estimated_prompt_tokens)
