"""Conservative external-result projection; no caller-controlled classification.

Only explicitly approved numeric output positions may be released, and only
when the trusted policy separately authorizes row cardinality. The live
preview receives advisory lineage but has no trusted release grants.
"""
from dataclasses import dataclass, field
from hashlib import sha256
import json

from .export_codec import decode_result
from .privacy_egress import inspect_text

POLICY_VERSION = "result-preview-alpha-1"


class ResultPrivacyError(ValueError):
    def __init__(self):
        super().__init__("Invalid result privacy policy or payload.")


@dataclass(frozen=True)
class ProtectedPreview:
    body: bytes = field(repr=False)
    sha256: str
    policy_version: str = POLICY_VERSION


def _encode(data):
    body = json.dumps(data, ensure_ascii=True, allow_nan=False,
                      separators=(",", ":"), sort_keys=True).encode("utf-8")
    return ProtectedPreview(body, sha256(body).hexdigest())


def _withheld():
    # The same body for zero rows, nonempty rows, arbitrary labels and types.
    # Do not leak original row/column counts, null patterns, labels or digests.
    return _encode({"status":"withheld","columns":[],"rows":[]})


def protect_result(payload, *, approved_numeric_positions=(), allow_row_cardinality=False):
    """Project authenticated result bytes using a trusted, output-bound policy.

    Approval is positional, never inferred from user/model-controlled aliases.
    This alpha exposes only finite JSON numbers, not identifiers, text, bool,
    null, nested values or partly masked rows. All unlisted columns are omitted.
    Classification and provenance must be established outside this function.
    """
    if type(payload) is not bytes or type(approved_numeric_positions) is not tuple or type(allow_row_cardinality) is not bool:
        raise ResultPrivacyError()
    columns, rows = decode_result(payload)
    positions = approved_numeric_positions
    if (len(positions)>len(columns) or
        any(type(i) is not int or i<0 or i>=len(columns) for i in positions) or
        len(set(positions))!=len(positions)):
        raise ResultPrivacyError()
    if not positions or not allow_row_cardinality:
        return _withheld()
    positions = tuple(sorted(positions))
    projected = []
    for row in rows:
        cells = []
        for i in positions:
            value = row[i]
            # All-or-nothing: do not reveal which row/column contains a value
            # that violates its approved numeric contract.
            if type(value) not in (int,float) or inspect_text(str(value)) or abs(value)>1e9:
                return _withheld()
            cells.append(value)
        projected.append(cells)
    return _encode({"status":"projected",
                    "columns":[f"metric_{i+1}" for i in range(len(positions))],
                    "rows":projected,"row_count":len(projected)})

def protect_assessed_result(payload, assessment):
    """Live preview boundary: advisory metadata cannot authorize any release.

    Decode the authenticated artifact first. A shape or lineage mismatch,
    absent/incomplete assessment, and even a complete report all yield the
    same withheld projection. No report fields enter the external receipt.
    """
    from .privacy_assessment import PrivacyAssessment

    columns, _ = decode_result(payload)
    if (not isinstance(assessment, PrivacyAssessment) or not assessment.complete
        or len(assessment.columns) != len(columns)
        or any(c.position != i for i, c in enumerate(assessment.columns))):
        return _withheld()
    # Explicit, independently authorized output policy is not installed.
    return _withheld()
