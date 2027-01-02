"""Private, candidate-only result review primitives. Never grants release."""
from . import export_codec, privacy_assessment
from .privacy_egress import inspect_text

VERSION = "release-review-v2"
MINIMUM_ROWS=5


class ReviewDenied(ValueError):
    def __init__(self):
        super().__init__("Result is not eligible for this review proposal.")


def candidate_positions(payload, assessment, positions, request_row_cardinality):
    """Reject known-sensitive/unresolved outputs, malformed shapes and nonnumbers.

    NONE and numeric shape alone are NOT evidence of anonymity. This only
    establishes a candidate for independent human review, not an approval.
    """
    columns, rows = export_codec.decode_result(payload)
    if (type(positions) is not tuple or not positions or len(positions)>len(columns)
        or any(type(i) is not int or not 0<=i<len(columns) for i in positions)
        or len(set(positions))!=len(positions) or request_row_cardinality is not True
        or not isinstance(assessment, privacy_assessment.PrivacyAssessment)
        or not assessment.complete or not assessment.simple_projection
        or len(assessment.columns)!=len(columns) or len(rows)<MINIMUM_ROWS):
        raise ReviewDenied()
    for i in positions:
        column=assessment.columns[i]
        if (column.position!=i or column.category!="NONE" or column.unresolved
            or not column.direct or column.cardinality):
            raise ReviewDenied()
        for row in rows:
            value=row[i]
            if type(value) not in (int,float) or abs(value)>1e9 or inspect_text(str(value)):
                raise ReviewDenied()
    return tuple(sorted(positions))


def binding_fields(row, positions, request_row_cardinality):
    """Bind private MAC to actor, source, plan, policy, schema and exact artifact.

    No digest or manifest identifier should be returned to the requester.
    """
    return [VERSION,str(row["org_id"]),str(row["id"]),str(row["actor_id"]),
            str(row["database_id"]),row["plan_hash"],row["policy_version"],row["schema_version"],
            row["manifest_epoch"],row["plaintext_sha256"],row["ciphertext_sha256"],
            row["object_key"],row["result_key_version"],list(positions),request_row_cardinality]
