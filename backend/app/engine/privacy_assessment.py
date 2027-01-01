"""Bound, local advisory classification of a governed SQL plan.

No data samples, network calls, permission grants or external receipt fields.
A classification of NONE is not evidence that a field is safe to disclose.
"""
from dataclasses import dataclass, field
from typing import Mapping

from .privacy_inference import simple_governed_projection
from .lineage import analyze_query_lineage, annotate_lineage_sensitivity
from .sensitivity import classify_schema

MAX_TABLES = 64
MAX_FIELDS = 1024
MAX_SQL_BYTES = 65536


@dataclass(frozen=True)
class OutputAssessment:
    position: int
    category: str
    unresolved: bool
    cardinality: bool
    direct: bool = False


@dataclass(frozen=True)
class PrivacyAssessment:
    # Even categories and positions are private internal metadata.
    columns: tuple[OutputAssessment, ...] = field(default=(), repr=False)
    complete: bool = False
    simple_projection: bool = False


def assess_query(compiled, schema, *, dialect, source_id):
    """Assess the exact compiled query and schema snapshot, never model SQL.

    Limits and analyzer errors degrade to an unavailable advisory report.
    Case-insensitive collisions cannot be resolved safely by the analyzer.
    """
    try:
        if (not isinstance(compiled, str) or len(compiled.encode("utf-8")) > MAX_SQL_BYTES
            or not isinstance(schema, Mapping) or len(schema) > MAX_TABLES
            or len({name.casefold() for name in schema}) != len(schema)):
            return PrivacyAssessment()
        count = 0
        for cols in schema.values():
            if (not isinstance(cols, Mapping)
                or len({name.casefold() for name in cols}) != len(cols)):
                return PrivacyAssessment()
            count += len(cols)
            if count > MAX_FIELDS:
                return PrivacyAssessment()
        classification = classify_schema(schema)
        lineage = analyze_query_lineage(compiled, schema, dialect=dialect, source_id=str(source_id))
        annotations = annotate_lineage_sensitivity(lineage, classification)
        if (lineage.parse_error or not annotations or len(annotations) > MAX_FIELDS
            or len(annotations) != len(lineage.columns)):
            return PrivacyAssessment()
        columns = []
        for position, (column, annotation) in enumerate(zip(lineage.columns, annotations)):
            if (column.position != position or annotation.position != position
                or column.safe_for_external_release or annotation.safe_for_external_release):
                return PrivacyAssessment()
            unresolved = (column.unresolved or annotation.unresolved
                          or annotation.inherited_category == "UNKNOWN_UNRESOLVED"
                          or not column.source_columns)
            columns.append(OutputAssessment(position, annotation.inherited_category,
                                            unresolved, column.tracks_row_cardinality,
                                            column.is_direct and len(column.source_columns)==1
                                            and not (column.is_aggregate or column.is_calculated
                                                     or column.is_window or column.is_literal
                                                     or column.has_set_operation)))
        return PrivacyAssessment(tuple(columns),
                                 not lineage.has_unresolved and not any(c.unresolved for c in columns),
                                 simple_governed_projection(compiled,dialect))
    except Exception:
        # This optional advisory path must never emit raw SQL, schema or error detail.
        return PrivacyAssessment()
