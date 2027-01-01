"""Reproducible offline benchmark suite for MORPHY (synthetic data, mocked providers)."""

from .provider_eval import run_all_mock_provider_benchmarks
from .suite import run_all_benchmarks

__all__ = ["run_all_benchmarks", "run_all_mock_provider_benchmarks"]
