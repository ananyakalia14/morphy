"""Typed connector-pair compatibility registry for MORPHY federation.

Only connector pairs that have passed end-to-end policy-filtered federation
tests are marked ``verified``. Unverified pairs fail closed and must never be
advertised as supporting arbitrary cross-database joins.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

PairStatus = Literal[
    "verified_staging_bridge",
    "experimental_unverified_pair",
    "unsupported_pending_contract",
    "externally_blocked",
]


@dataclass(frozen=True, slots=True)
class FederationPairContract:
    left_dialect: str
    right_dialect: str
    status: PairStatus
    enabled_by_default: bool
    requires_human_approval: bool
    supports_inner_join: bool
    supports_left_join: bool
    supports_cross_join: bool
    notes: str

    def as_dict(self) -> dict[str, object]:
        return {
            "left_dialect": self.left_dialect,
            "right_dialect": self.right_dialect,
            "status": self.status,
            "enabled_by_default": self.enabled_by_default,
            "requires_human_approval": self.requires_human_approval,
            "supports_inner_join": self.supports_inner_join,
            "supports_left_join": self.supports_left_join,
            "supports_cross_join": self.supports_cross_join,
            "notes": self.notes,
        }


# Canonical sorted key: (min(a, b), max(a, b))
_VERIFIED_PAIRS: dict[tuple[str, str], FederationPairContract] = {
    ("postgres", "sqlite"): FederationPairContract(
        left_dialect="postgres",
        right_dialect="sqlite",
        status="verified_staging_bridge",
        enabled_by_default=False,
        requires_human_approval=True,
        supports_inner_join=True,
        supports_left_join=False,
        supports_cross_join=False,
        notes=(
            "Verified staging bridge (MORPHY_FEDERATION_STAGING=1) with "
            "policy pushdown, typed sealed envelope, weighted quotas, "
            "fenced publication, and explicit human approval."
        ),
    ),
}

_EXPERIMENTAL_DIALECTS = frozenset({"postgres", "sqlite", "mysql", "mariadb", "duckdb"})
_CONTRACT_PENDING_DIALECTS = frozenset({"clickhouse", "mongodb"})
_EXTERNALLY_BLOCKED_DIALECTS = frozenset({"snowflake", "bigquery"})
_ALL_DIALECTS = _EXPERIMENTAL_DIALECTS | _CONTRACT_PENDING_DIALECTS | _EXTERNALLY_BLOCKED_DIALECTS


def _canonical(a: str, b: str) -> tuple[str, str]:
    la, lb = a.strip().lower(), b.strip().lower()
    return (la, lb) if la <= lb else (lb, la)


def describe_pair(left_dialect: str, right_dialect: str) -> FederationPairContract:
    """Return the exact verified/unverified status for a connector pair."""
    la, lb = _canonical(left_dialect, right_dialect)
    if (la, lb) in _VERIFIED_PAIRS:
        return _VERIFIED_PAIRS[(la, lb)]
    if la not in _ALL_DIALECTS or lb not in _ALL_DIALECTS:
        return FederationPairContract(
            left_dialect=la,
            right_dialect=lb,
            status="unsupported_pending_contract",
            enabled_by_default=False,
            requires_human_approval=True,
            supports_inner_join=False,
            supports_left_join=False,
            supports_cross_join=False,
            notes="Unknown dialect; federation denied by default.",
        )
    if la in _EXTERNALLY_BLOCKED_DIALECTS or lb in _EXTERNALLY_BLOCKED_DIALECTS:
        return FederationPairContract(
            left_dialect=la,
            right_dialect=lb,
            status="externally_blocked",
            enabled_by_default=False,
            requires_human_approval=True,
            supports_inner_join=False,
            supports_left_join=False,
            supports_cross_join=False,
            notes="At least one source is externally blocked pending sandbox verification.",
        )
    if la in _CONTRACT_PENDING_DIALECTS or lb in _CONTRACT_PENDING_DIALECTS:
        return FederationPairContract(
            left_dialect=la,
            right_dialect=lb,
            status="unsupported_pending_contract",
            enabled_by_default=False,
            requires_human_approval=True,
            supports_inner_join=False,
            supports_left_join=False,
            supports_cross_join=False,
            notes="Typed API/policy contract required before federation eligibility.",
        )
    return FederationPairContract(
        left_dialect=la,
        right_dialect=lb,
        status="experimental_unverified_pair",
        enabled_by_default=False,
        requires_human_approval=True,
        supports_inner_join=False,
        supports_left_join=False,
        supports_cross_join=False,
        notes=(
            "Individual adapters exist, but this cross-database pair has not yet "
            "passed end-to-end federation policy, quota, and lineage verification."
        ),
    )


def assert_pair_allowed(
    left_dialect: str,
    right_dialect: str,
    *,
    allow_experimental_pairs: frozenset[tuple[str, str]] = frozenset(),
) -> FederationPairContract:
    """Fail closed unless a pair is verified or explicitly allowlisted in staging."""
    contract = describe_pair(left_dialect, right_dialect)
    key = _canonical(left_dialect, right_dialect)
    if contract.status == "verified_staging_bridge":
        return contract
    normalized_allow = {_canonical(a, b) for a, b in allow_experimental_pairs}
    if contract.status == "experimental_unverified_pair" and key in normalized_allow:
        return contract
    raise ValueError(
        f"Federation pair {key[0]} + {key[1]} is not authorized ({contract.status})."
    )


def list_verified_pairs() -> list[dict[str, object]]:
    return [c.as_dict() for c in _VERIFIED_PAIRS.values()]


def build_pair_matrix() -> list[dict[str, object]]:
    """Return a deterministic upper-triangular compatibility matrix."""
    dialects = sorted(_ALL_DIALECTS)
    entries: list[dict[str, object]] = []
    for i, left in enumerate(dialects):
        for right in dialects[i:]:
            entries.append(describe_pair(left, right).as_dict())
    return entries
