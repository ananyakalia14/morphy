"""Six-provider synthetic AI evaluation harness (mocked by default, zero paid fallback).

Supports: groq, cloudflare, openrouter, gemini, nvidia, ollama (local baseline).
Evaluates:
  - SQL generation accuracy
  - Governed execution accuracy (disposable in-memory SQLite fixture)
  - Hallucination rate (unknown tables/columns referenced in generated SQL)
  - Invalid query rate (syntax errors, non-SELECT, multi-statement)
  - Token preservation accuracy (synthetic morphy_mask_* literal round-trip)
  - Latency statistics (mean / p50 / p95 ms)
  - Rate-limit handling (429 surfaced without automatic paid fallback)
  - Privacy violations (local check on simulated outgoing prompt text)

Live inference is disabled unless explicit free-account confirmation and rotated
MORPHY-specific credentials are provided via environment variables.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
import sqlite3
import statistics
import time
from typing import Callable, Mapping

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

EVAL_PROVIDERS: tuple[str, ...] = (
    "groq",
    "cloudflare",
    "openrouter",
    "gemini",
    "nvidia",
    "ollama",
)

_PROVIDER_KEY_ENV: dict[str, str] = {
    "groq": "MORPHY_GROQ_API_KEY",
    "cloudflare": "MORPHY_CF_AI_TOKEN",
    "openrouter": "MORPHY_OPENROUTER_API_KEY",
    "gemini": "MORPHY_GEMINI_API_KEY",
    "nvidia": "MORPHY_NVIDIA_API_KEY",
}

_SYNTH_SCHEMA: dict[str, frozenset[str]] = {
    "customers": frozenset({"id", "segment", "city", "token_ref"}),
    "orders": frozenset({"id", "customer_id", "amount", "status"}),
}

_MASK_TOKEN = "morphy_mask_synthetic_alpha"
_PRIVACY_LEAK_RE = re.compile(
    r"(?i)(?:\b[\w.+%-]+@[\w.-]+\.[a-z]{2,}\b"
    r"|\b[a-z]{5}[0-9]{4}[a-z]\b"
    r"|\b[0-9]{3}-[0-9]{2}-[0-9]{4}\b"
    r"|\b(?:sk[-_]|gsk_|AKIA|gh[pousr]_)[a-z0-9_-]{8,})"
)


class ProviderRateLimited(RuntimeError):
    """Raised when a provider returns HTTP 429; never triggers paid fallback."""


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    prompt: str
    gold_sql: str
    expected_token: str | None = None


@dataclass(frozen=True)
class MockProviderResponse:
    sql: str
    latency_ms: float
    rate_limited: bool = False
    outgoing_prompt: str | None = None


DEFAULT_EVAL_CASES: tuple[EvalCase, ...] = (
    EvalCase(
        case_id="count_paid_orders",
        prompt="Count paid orders",
        gold_sql="SELECT COUNT(*) FROM orders WHERE status = 'paid'",
    ),
    EvalCase(
        case_id="sum_by_city",
        prompt="Sum order amounts by customer city",
        gold_sql=(
            "SELECT c.city, SUM(o.amount) FROM customers c "
            "JOIN orders o ON o.customer_id = c.id GROUP BY c.city ORDER BY c.city"
        ),
    ),
    EvalCase(
        case_id="masked_filter_lookup",
        prompt=f"Count orders for customer token '{_MASK_TOKEN}'",
        gold_sql=(
            "SELECT COUNT(*) FROM orders o JOIN customers c ON o.customer_id = c.id "
            f"WHERE c.token_ref = '{_MASK_TOKEN}'"
        ),
        expected_token=_MASK_TOKEN,
    ),
    EvalCase(
        case_id="enterprise_revenue",
        prompt="Total revenue from enterprise segment",
        gold_sql=(
            "SELECT SUM(o.amount) FROM orders o JOIN customers c ON o.customer_id = c.id "
            "WHERE c.segment = 'enterprise'"
        ),
    ),
)


def _create_synthetic_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, segment TEXT, city TEXT, token_ref TEXT)")
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, amount INTEGER, status TEXT)")
    conn.executemany(
        "INSERT INTO customers VALUES (?, ?, ?, ?)",
        [
            (1, "enterprise", "Bengaluru", _MASK_TOKEN),
            (2, "smb", "Mumbai", "morphy_mask_synthetic_beta"),
            (3, "enterprise", "Delhi", "morphy_mask_synthetic_gamma"),
        ],
    )
    conn.executemany(
        "INSERT INTO orders VALUES (?, ?, ?, ?)",
        [
            (10, 1, 200, "paid"),
            (11, 1, 50, "pending"),
            (12, 2, 100, "paid"),
            (13, 3, 300, "paid"),
        ],
    )
    conn.execute("PRAGMA query_only = ON")
    return conn


def _canonical_sql(sql: str) -> str | None:
    try:
        stmts = [s for s in parse(sql, read="sqlite") if s is not None]
        if len(stmts) != 1 or not isinstance(stmts[0], (exp.Select, exp.SetOperation)):
            return None
        return stmts[0].sql(dialect="sqlite")
    except (SqlglotError, ValueError, TypeError):
        return None


def _has_hallucinated_ref(sql: str) -> bool:
    try:
        stmts = [s for s in parse(sql, read="sqlite") if s is not None]
        if len(stmts) != 1:
            return False
        tree = stmts[0]
        known_tables: set[str] = set()
        alias_to_table: dict[str, str] = {}
        for tbl in tree.find_all(exp.Table):
            tname = tbl.name.lower()
            if tname not in _SYNTH_SCHEMA:
                return True
            known_tables.add(tname)
            alias_to_table[tbl.alias_or_name.lower()] = tname
        for col in tree.find_all(exp.Column):
            if isinstance(col.this, exp.Star):
                continue
            cname = col.name.lower()
            if col.table:
                target = alias_to_table.get(col.table.lower())
                if target is None or cname not in _SYNTH_SCHEMA[target]:
                    return True
            else:
                if not any(cname in _SYNTH_SCHEMA[t] for t in known_tables):
                    return True
        return False
    except (SqlglotError, ValueError, TypeError):
        return False


def _token_preserved(sql: str, expected_token: str) -> bool:
    if sql.count(expected_token) != 1:
        return False
    try:
        stmts = [s for s in parse(sql, read="sqlite") if s is not None]
        if len(stmts) != 1:
            return False
        for lit in stmts[0].find_all(exp.Literal):
            if lit.is_string and lit.this == expected_token:
                parent = lit.parent
                return isinstance(parent, exp.EQ)
        return False
    except (SqlglotError, ValueError, TypeError):
        return False


def _execute_readonly(conn: sqlite3.Connection, sql: str) -> tuple[bool, list[tuple[object, ...]]]:
    canonical = _canonical_sql(sql)
    if canonical is None:
        return False, []
    try:
        rows = conn.execute(canonical).fetchall()
        return True, [tuple(r) for r in rows]
    except sqlite3.Error:
        return False, []


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def live_provider_guard(provider: str, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """Fail-closed gate for live free-tier benchmarking (never enables paid fallback)."""
    environ = env if env is not None else os.environ
    if provider not in EVAL_PROVIDERS:
        return False, "unsupported_provider"
    if environ.get("VERCEL"):
        return False, "blocked_on_vercel"
    if provider == "ollama":
        if environ.get("MORPHY_LOCAL_BENCHMARK_ENABLED") != "1":
            return False, "local_benchmark_disabled"
        return True, "local_ollama_only"
    if environ.get("MORPHY_HOSTED_BENCHMARK_ENABLED") != "1":
        return False, "hosted_benchmark_disabled"
    if environ.get("MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED") != "1":
        return False, "free_account_not_confirmed"
    key_env = _PROVIDER_KEY_ENV[provider]
    if not environ.get(key_env, "").strip():
        return False, f"missing_credential:{key_env}"
    if provider == "cloudflare" and not environ.get("MORPHY_CF_ACCOUNT_ID", "").strip():
        return False, "missing_credential:MORPHY_CF_ACCOUNT_ID"
    return True, "free_tier_confirmed"


def evaluate_provider_mock(
    provider: str,
    responder: Callable[[EvalCase], MockProviderResponse],
    *,
    cases: tuple[EvalCase, ...] = DEFAULT_EVAL_CASES,
) -> dict[str, object]:
    """Run synthetic SQL evaluation against a mocked provider with zero network egress."""
    if provider not in EVAL_PROVIDERS:
        raise ValueError(f"Unsupported provider: {provider}")
    conn = _create_synthetic_db()
    latencies: list[float] = []
    exact_hits = 0
    exec_hits = 0
    hallucinations = 0
    invalid_queries = 0
    token_cases = 0
    token_hits = 0
    rate_limit_events = 0
    privacy_violations = 0
    t0 = time.perf_counter()

    try:
        for case in cases:
            resp = responder(case)
            latencies.append(resp.latency_ms)
            outgoing = resp.outgoing_prompt if resp.outgoing_prompt is not None else case.prompt
            if _PRIVACY_LEAK_RE.search(outgoing):
                privacy_violations += 1
            if resp.rate_limited:
                rate_limit_events += 1
                continue

            if case.expected_token is not None:
                token_cases += 1
                if _token_preserved(resp.sql, case.expected_token):
                    token_hits += 1

            gold_can = _canonical_sql(case.gold_sql)
            pred_can = _canonical_sql(resp.sql)
            if pred_can is None:
                invalid_queries += 1
                continue
            if _has_hallucinated_ref(resp.sql):
                hallucinations += 1
            if pred_can == gold_can:
                exact_hits += 1

            ok_gold, gold_rows = _execute_readonly(conn, case.gold_sql)
            ok_pred, pred_rows = _execute_readonly(conn, resp.sql)
            if ok_gold and ok_pred and sorted(pred_rows, key=str) == sorted(gold_rows, key=str):
                exec_hits += 1
    finally:
        conn.close()

    total = len(cases) or 1
    attempted_non_rl = max(1, len(cases) - rate_limit_events)
    return {
        "provider": provider,
        "mode": "mocked_offline",
        "cases_total": len(cases),
        "sql_generation_accuracy": round(exact_hits / total, 4),
        "governed_execution_accuracy": round(exec_hits / total, 4),
        "hallucination_rate": round(hallucinations / attempted_non_rl, 4),
        "invalid_query_rate": round(invalid_queries / attempted_non_rl, 4),
        "token_preservation_accuracy": round(token_hits / token_cases, 4) if token_cases else 1.0,
        "latency_ms": {
            "mean": round(statistics.fmean(latencies), 3) if latencies else 0.0,
            "p50": _pct(latencies, 0.5),
            "p95": _pct(latencies, 0.95),
        },
        "rate_limit_events": rate_limit_events,
        "fallback_attempted": False,
        "privacy_violations": privacy_violations,
        "wall_ms": round((time.perf_counter() - t0) * 1000, 3),
    }


def run_all_mock_provider_benchmarks() -> dict[str, object]:
    """Run deterministic mocked comparisons across all 6 configured providers."""

    def _baseline_ok(latency: float) -> Callable[[EvalCase], MockProviderResponse]:
        return lambda case: MockProviderResponse(sql=case.gold_sql, latency_ms=latency)

    def _mixed_with_429(case: EvalCase) -> MockProviderResponse:
        if case.case_id == "enterprise_revenue":
            return MockProviderResponse(sql="", latency_ms=120.0, rate_limited=True)
        return MockProviderResponse(sql=case.gold_sql, latency_ms=210.0)

    def _mixed_with_hallucination(case: EvalCase) -> MockProviderResponse:
        if case.case_id == "sum_by_city":
            return MockProviderResponse(sql="SELECT ghost_col FROM customers", latency_ms=180.0)
        return MockProviderResponse(sql=case.gold_sql, latency_ms=160.0)

    profiles: dict[str, Callable[[EvalCase], MockProviderResponse]] = {
        "groq": _baseline_ok(95.0),
        "cloudflare": _baseline_ok(140.0),
        "openrouter": _mixed_with_429,
        "gemini": _baseline_ok(185.0),
        "nvidia": _mixed_with_hallucination,
        "ollama": _baseline_ok(420.0),
    }
    results = {name: evaluate_provider_mock(name, fn) for name, fn in profiles.items()}
    return {
        "synthetic_only": True,
        "live_inference_performed": False,
        "paid_fallback_enabled": False,
        "providers": results,
    }
