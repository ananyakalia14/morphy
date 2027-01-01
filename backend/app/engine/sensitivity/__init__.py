"""Local, provider-independent database sensitivity classification (advisory metadata only).

Does NOT transmit database samples to external services, enforce masking policies,
or replace ChatGPT-owned core privacy engine authorization.
"""

from .classifier import (
    MAX_SAMPLE_CHARS,
    MAX_SAMPLE_VALUES,
    ConfidenceLevel,
    FieldClassification,
    SchemaClassificationReport,
    SensitivityCategory,
    SensitivityOverride,
    SuggestedAction,
    classify_field,
    classify_schema,
)

__all__ = [
    "MAX_SAMPLE_CHARS",
    "MAX_SAMPLE_VALUES",
    "ConfidenceLevel",
    "FieldClassification",
    "SchemaClassificationReport",
    "SensitivityCategory",
    "SensitivityOverride",
    "SuggestedAction",
    "classify_field",
    "classify_schema",
]
