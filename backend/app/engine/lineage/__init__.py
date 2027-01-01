"""Local SQLGlot-based SQL and federation output-lineage analyzer."""

from .analyzer import (
    LineageSensitivityAnnotation,
    OutputColumnLineage,
    QueryLineageReport,
    SourceColumnRef,
    analyze_federation_lineage,
    analyze_query_lineage,
    annotate_lineage_sensitivity,
)

__all__ = [
    "LineageSensitivityAnnotation",
    "OutputColumnLineage",
    "QueryLineageReport",
    "SourceColumnRef",
    "analyze_federation_lineage",
    "analyze_query_lineage",
    "annotate_lineage_sensitivity",
]
