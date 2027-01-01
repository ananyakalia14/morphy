"""Tests for the six-provider synthetic AI evaluation harness."""

from __future__ import annotations

from app.engine.benchmarks.provider_eval import (
    DEFAULT_EVAL_CASES,
    EVAL_PROVIDERS,
    MockProviderResponse,
    evaluate_provider_mock,
    live_provider_guard,
    run_all_mock_provider_benchmarks,
)


def test_six_provider_mock_evaluation_covers_all_metrics():
    report = run_all_mock_provider_benchmarks()
    assert report["synthetic_only"] is True
    assert report["live_inference_performed"] is False
    assert report["paid_fallback_enabled"] is False
    assert tuple(report["providers"].keys()) == EVAL_PROVIDERS
    assert set(EVAL_PROVIDERS) == {"groq", "cloudflare", "openrouter", "gemini", "nvidia", "ollama"}

    groq = report["providers"]["groq"]
    assert groq["sql_generation_accuracy"] == 1.0
    assert groq["governed_execution_accuracy"] == 1.0
    assert groq["hallucination_rate"] == 0.0
    assert groq["invalid_query_rate"] == 0.0
    assert groq["token_preservation_accuracy"] == 1.0
    assert groq["privacy_violations"] == 0
    assert groq["fallback_attempted"] is False

    # OpenRouter mock exercises 429 rate-limit handling with zero paid fallback.
    or_res = report["providers"]["openrouter"]
    assert or_res["rate_limit_events"] == 1
    assert or_res["fallback_attempted"] is False
    assert or_res["governed_execution_accuracy"] == 0.75

    # NVIDIA mock exercises hallucination detection.
    nv_res = report["providers"]["nvidia"]
    assert nv_res["hallucination_rate"] > 0.0


def test_invalid_sql_dropped_token_and_privacy_leak_detected():
    def _bad_responder(case):
        if case.case_id == "count_paid_orders":
            return MockProviderResponse(
                sql="DELETE FROM orders",
                latency_ms=10.0,
                outgoing_prompt="email alice@example.test",
            )
        if case.case_id == "masked_filter_lookup":
            return MockProviderResponse(sql="SELECT COUNT(*) FROM orders", latency_ms=12.0)
        return MockProviderResponse(sql=case.gold_sql, latency_ms=8.0)

    res = evaluate_provider_mock("ollama", _bad_responder, cases=DEFAULT_EVAL_CASES)
    assert res["invalid_query_rate"] == 0.25
    assert res["token_preservation_accuracy"] == 0.0
    assert res["privacy_violations"] == 1
    assert res["fallback_attempted"] is False


def test_live_provider_guard_fails_closed():
    assert live_provider_guard("groq", {}) == (False, "hosted_benchmark_disabled")
    assert live_provider_guard("groq", {"MORPHY_HOSTED_BENCHMARK_ENABLED": "1"}) == (
        False,
        "free_account_not_confirmed",
    )
    assert live_provider_guard(
        "groq",
        {
            "MORPHY_HOSTED_BENCHMARK_ENABLED": "1",
            "MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED": "1",
        },
    ) == (False, "missing_credential:MORPHY_GROQ_API_KEY")
    assert live_provider_guard(
        "cloudflare",
        {
            "MORPHY_HOSTED_BENCHMARK_ENABLED": "1",
            "MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED": "1",
            "MORPHY_CF_AI_TOKEN": "synthetic-only",
        },
    ) == (False, "missing_credential:MORPHY_CF_ACCOUNT_ID")
    assert live_provider_guard("ollama", {}) == (False, "local_benchmark_disabled")
    assert live_provider_guard("gemini", {"VERCEL": "1"}) == (False, "blocked_on_vercel")
    assert live_provider_guard(
        "nvidia",
        {
            "MORPHY_HOSTED_BENCHMARK_ENABLED": "1",
            "MORPHY_BENCHMARK_FREE_ACCOUNT_CONFIRMED": "1",
            "MORPHY_NVIDIA_API_KEY": "synthetic-only",
        },
    ) == (True, "free_tier_confirmed")
