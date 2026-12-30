"""Offline P5-04/P5-05 federation grammar and bounded executor. No API or DB integration."""

from .codec import (
    HARD_MEMORY_BYTES,
    FederationCancelled,
    FederationError,
    FederationInputError,
    FederationLimitExceeded,
    FederationTimeout,
    FederationTypeError,
)
from .executor import FederationResult, SourceStream, execute_federation
from .plan import (
    FederationLimits,
    FederationPlan,
    InvalidFederationPlan,
    JoinKey,
    OutputColumn,
    SourceRef,
    parse_plan,
)

__all__ = [
    "HARD_MEMORY_BYTES",
    "FederationCancelled",
    "FederationError",
    "FederationInputError",
    "FederationLimitExceeded",
    "FederationLimits",
    "FederationPlan",
    "FederationResult",
    "FederationTimeout",
    "FederationTypeError",
    "InvalidFederationPlan",
    "JoinKey",
    "OutputColumn",
    "SourceRef",
    "SourceStream",
    "execute_federation",
    "parse_plan",
]
