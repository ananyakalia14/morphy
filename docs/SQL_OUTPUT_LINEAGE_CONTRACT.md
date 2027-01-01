# SQL Output-Lineage Contract (for Codex Result-Release Policy Integration)

- **Module:** `backend/app/engine/lineage` (`analyzer.py`)
- **Dependencies:** Existing `sqlglot` + sibling `app.engine.sensitivity` (zero new dependencies).
- **Status:** Pure local advisory metadata — zero network calls, zero execution, zero enforcement changes.

## Public API

```python
from app.engine.lineage import (
    LineageSensitivityAnnotation,
    OutputColumnLineage,
    QueryLineageReport,
    SourceColumnRef,
    analyze_federation_lineage,
    analyze_query_lineage,
    annotate_lineage_sensitivity,
)
```

- `analyze_query_lineage(sql, schema, *, dialect="postgres", source_id=None) -> QueryLineageReport`
- `analyze_federation_lineage(join_plan, left_lineage, right_lineage) -> QueryLineageReport`
- `annotate_lineage_sensitivity(lineage, classification) -> tuple[LineageSensitivityAnnotation, ...]`

## Fail-Closed Guarantees
1. **Never auto-safe:** `safe_for_external_release` is always `False` on every `OutputColumnLineage` and `LineageSensitivityAnnotation`. Codex's result-release policy (`privacy_results.py`) remains the sole authorization authority.
2. **Unresolved tracking:** Unknown tables/columns, ambiguous unqualified columns, recursive CTEs, unexpanded `*`/`t.*`, set-operation arity mismatches, unsupported AST nodes, parse errors, and multi-statement inputs always set `unresolved=True` with structured reason codes.
3. **Calculated & aggregate provenance:** `SUM(amount)`, `COUNT(*)`, `CASE WHEN`, `COALESCE`, arithmetic, window functions, and scalar subqueries preserve **all** upstream `SourceColumnRef` entries and explicitly flag `is_aggregate`, `is_calculated`, `is_window`, and `tracks_row_cardinality`.
4. **Sensitivity propagation:** `annotate_lineage_sensitivity()` inherits the strictest upstream `SensitivityCategory` / `SuggestedAction`, and maps unresolved or unclassified sources to `"UNKNOWN_UNRESOLVED"` / `"RESTRICT"`.

## Recommended Codex Wiring
1. Analyze the **compiled, canonical** query (never user- or model-supplied labels/aliases) bound to the exact reflected schema snapshot.
2. Pass `classify_schema(reflected_schema, overrides=admin_overrides)` into `annotate_lineage_sensitivity()`.
3. Keep `privacy_results.protect_result()` withholding any column where `unresolved=True`, `tracks_row_cardinality=True` without explicit cardinality policy, or `inherited_category != "NONE"` without an explicit release policy.
