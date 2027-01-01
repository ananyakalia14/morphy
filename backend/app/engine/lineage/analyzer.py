"""Pure local SQL output-lineage analyzer powered by SQLGlot.

Traces projected query columns back to base database tables and columns across:
  - column aliases and SELECT * / t.* expansion against an explicit schema
  - INNER / LEFT / RIGHT / FULL / CROSS / self-joins
  - CTEs (single, chained, nested; recursive CTEs marked unresolved)
  - derived-table and correlated scalar subqueries
  - aggregates (COUNT(*), COUNT(col), SUM, AVG, MIN, MAX, FILTER, etc.)
  - calculated expressions (arithmetic, CASE, COALESCE, CAST, funcs, windows)
  - set operations (UNION, UNION ALL, INTERSECT, EXCEPT)
  - bounded federation join projections (preserving source_id provenance)

Fail-closed invariants:
  - Unknown, ambiguous, recursive, or unsupported lineage is marked unresolved=True.
  - Calculated fields and aggregates retain all upstream source columns and are
    NEVER automatically designated safe for external release.
  - safe_for_external_release is ALWAYS False; enforcement belongs to Codex's
    result-release authorization policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from ..sensitivity.classifier import (
    SchemaClassificationReport,
    SensitivityCategory,
    SuggestedAction,
)

_MAX_RECURSION_DEPTH = 16

_CATEGORY_PRECEDENCE: dict[str, int] = {
    SensitivityCategory.NONE.value: 0,
    SensitivityCategory.CONFIDENTIAL_ORG.value: 1,
    SensitivityCategory.PII.value: 2,
    SensitivityCategory.FINANCIAL.value: 3,
    SensitivityCategory.HEALTHCARE.value: 4,
    SensitivityCategory.GOVERNMENT_ID.value: 5,
    SensitivityCategory.AUTH_CREDENTIAL.value: 6,
    "UNKNOWN_UNRESOLVED": 7,
}

_ACTION_PRECEDENCE: dict[str, int] = {
    SuggestedAction.ALLOW.value: 0,
    SuggestedAction.MASK.value: 1,
    SuggestedAction.TOKENIZE.value: 2,
    SuggestedAction.RESTRICT.value: 3,
    SuggestedAction.DROP.value: 4,
}


@dataclass(frozen=True, slots=True, order=True)
class SourceColumnRef:
    """Canonical upstream base column reference."""

    table: str
    column: str
    source_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {"table": self.table, "column": self.column}
        if self.source_id is not None:
            out["source_id"] = self.source_id
        return out


@dataclass(frozen=True, slots=True)
class OutputColumnLineage:
    """Lineage metadata for a single projected output column (0-based position)."""

    position: int
    output_name: str
    source_columns: tuple[SourceColumnRef, ...]
    is_direct: bool
    is_alias: bool
    is_aggregate: bool
    is_calculated: bool
    is_window: bool
    tracks_row_cardinality: bool
    is_literal: bool
    has_set_operation: bool
    unresolved: bool
    unresolved_reasons: tuple[str, ...] = ()
    safe_for_external_release: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "position": self.position,
            "output_name": self.output_name,
            "source_columns": [ref.to_dict() for ref in self.source_columns],
            "is_direct": self.is_direct,
            "is_alias": self.is_alias,
            "is_aggregate": self.is_aggregate,
            "is_calculated": self.is_calculated,
            "is_window": self.is_window,
            "tracks_row_cardinality": self.tracks_row_cardinality,
            "is_literal": self.is_literal,
            "has_set_operation": self.has_set_operation,
            "unresolved": self.unresolved,
            "unresolved_reasons": list(self.unresolved_reasons),
            # Advisory only: result-release policy is enforced centrally by Codex.
            "safe_for_external_release": False,
        }


@dataclass(frozen=True, slots=True)
class QueryLineageReport:
    """Complete output-lineage analysis for one SQL statement or federated projection."""

    dialect: str
    columns: tuple[OutputColumnLineage, ...]
    referenced_tables: tuple[str, ...]
    has_unresolved: bool
    has_aggregates: bool
    has_joins: bool
    has_ctes: bool
    has_subqueries: bool
    has_set_operations: bool
    parse_error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "dialect": self.dialect,
            "columns": [c.to_dict() for c in self.columns],
            "referenced_tables": list(self.referenced_tables),
            "has_unresolved": self.has_unresolved,
            "has_aggregates": self.has_aggregates,
            "has_joins": self.has_joins,
            "has_ctes": self.has_ctes,
            "has_subqueries": self.has_subqueries,
            "has_set_operations": self.has_set_operations,
            "parse_error": self.parse_error,
        }


@dataclass(frozen=True, slots=True)
class LineageSensitivityAnnotation:
    """Conservative inherited sensitivity for one output column."""

    position: int
    output_name: str
    inherited_category: str
    suggested_action: str
    unresolved: bool
    reasons: tuple[str, ...]
    safe_for_external_release: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "position": self.position,
            "output_name": self.output_name,
            "inherited_category": self.inherited_category,
            "suggested_action": self.suggested_action,
            "unresolved": self.unresolved,
            "reasons": list(self.reasons),
            "safe_for_external_release": False,
        }


@dataclass(frozen=True)
class _BoundSource:
    alias: str
    # Either a known base table or virtual CTE/subquery whose columns are OutputColumnLineage
    columns: tuple[OutputColumnLineage, ...] | None  # None means schema unknown
    base_table: str | None = None
    is_recursive_cte: bool = False


class _Stats:
    def __init__(self) -> None:
        self.tables: set[str] = set()
        self.has_joins = False
        self.has_ctes = False
        self.has_subqueries = False
        self.has_set_operations = False


class _ExprTrace:
    def __init__(self) -> None:
        self.sources: set[SourceColumnRef] = set()
        self.unresolved = False
        self.reasons: set[str] = set()
        self.is_aggregate = False
        self.is_calculated = False
        self.is_window = False
        self.tracks_row_cardinality = False
        self.is_literal = False
        self.has_set_operation = False

    def mark_unresolved(self, reason: str) -> None:
        self.unresolved = True
        self.reasons.add(reason)

    def merge_column(self, col: OutputColumnLineage) -> None:
        self.sources.update(col.source_columns)
        if col.unresolved:
            self.unresolved = True
            self.reasons.update(col.unresolved_reasons)
        self.is_aggregate = self.is_aggregate or col.is_aggregate
        self.is_calculated = self.is_calculated or col.is_calculated
        self.is_window = self.is_window or col.is_window
        self.tracks_row_cardinality = self.tracks_row_cardinality or col.tracks_row_cardinality
        self.has_set_operation = self.has_set_operation or col.has_set_operation


def _normalize_schema(
    schema: Mapping[str, Mapping[str, Any]] | Mapping[str, Iterable[str]],
    source_id: str | None,
) -> dict[str, tuple[str, tuple[OutputColumnLineage, ...]]]:
    """Return lowercase table key -> (canonical table name, column lineage tuples)."""
    normalized: dict[str, tuple[str, tuple[OutputColumnLineage, ...]]] = {}
    for table_name, cols in schema.items():
        tbl_str = str(table_name)
        col_names = list(cols.keys()) if isinstance(cols, Mapping) else [str(c) for c in cols]
        entries = tuple(
            OutputColumnLineage(
                position=idx,
                output_name=str(col_name),
                source_columns=(SourceColumnRef(table=tbl_str, column=str(col_name), source_id=source_id),),
                is_direct=True,
                is_alias=False,
                is_aggregate=False,
                is_calculated=False,
                is_window=False,
                tracks_row_cardinality=False,
                is_literal=False,
                has_set_operation=False,
                unresolved=False,
            )
            for idx, col_name in enumerate(col_names)
        )
        normalized[tbl_str.lower()] = (tbl_str, entries)
    return normalized


def _table_lookup_name(table_node: exp.Table) -> str:
    if table_node.db:
        return f"{table_node.db}.{table_node.name}"
    return table_node.name


def _resolve_table_source(
    table_node: exp.Table,
    schema_map: dict[str, tuple[str, tuple[OutputColumnLineage, ...]]],
    cte_env: dict[str, tuple[OutputColumnLineage, ...] | None],
    stats: _Stats,
) -> _BoundSource:
    raw_name = table_node.name
    qualified = _table_lookup_name(table_node)
    alias = table_node.alias_or_name or raw_name
    low_name = raw_name.lower()
    low_qual = qualified.lower()

    # CTEs shadow base tables in SQL unless explicitly schema-qualified.
    if not table_node.db and low_name in cte_env:
        cte_cols = cte_env[low_name]
        if cte_cols is None:
            return _BoundSource(alias=alias, columns=None, is_recursive_cte=True)
        return _BoundSource(alias=alias, columns=cte_cols)

    match = schema_map.get(low_qual) or schema_map.get(low_name)
    if match is not None:
        canonical_name, entries = match
        stats.tables.add(canonical_name)
        return _BoundSource(alias=alias, columns=entries, base_table=canonical_name)

    stats.tables.add(qualified)
    return _BoundSource(alias=alias, columns=None, base_table=qualified)


def _lookup_column_in_scopes(
    col_node: exp.Column,
    scope_stack: list[list[_BoundSource]],
    trace: _ExprTrace,
) -> None:
    col_name = col_node.name
    col_low = col_name.lower()
    table_qual = col_node.table.lower() if col_node.table else ""

    if not col_name:
        trace.mark_unresolved("empty_column_name")
        return

    # Search innermost scope outward (supports correlated subqueries).
    for sources in reversed(scope_stack):
        if table_qual:
            matched_sources = [s for s in sources if s.alias.lower() == table_qual]
            if not matched_sources:
                continue
            src = matched_sources[0]
            if src.is_recursive_cte:
                trace.mark_unresolved("recursive_cte")
                return
            if src.columns is None:
                trace.mark_unresolved(f"unknown_table:{src.base_table or src.alias}")
                return
            hits = [c for c in src.columns if c.output_name.lower() == col_low]
            if not hits:
                trace.mark_unresolved(f"unknown_column:{col_name}")
                return
            if len(hits) > 1:
                trace.mark_unresolved(f"ambiguous_column:{col_name}")
            for h in hits:
                trace.merge_column(h)
            return

        # Unqualified column lookup across all FROM/JOIN sources in this scope.
        hits_all: list[OutputColumnLineage] = []
        any_unknown_schema = False
        any_recursive = False
        for src in sources:
            if src.is_recursive_cte:
                any_recursive = True
                continue
            if src.columns is None:
                any_unknown_schema = True
                continue
            hits_all.extend(c for c in src.columns if c.output_name.lower() == col_low)

        if hits_all:
            if len(hits_all) > 1 or any_unknown_schema or any_recursive:
                if len(hits_all) > 1:
                    trace.mark_unresolved(f"ambiguous_column:{col_name}")
                if any_unknown_schema:
                    trace.mark_unresolved("unknown_table_in_scope")
                if any_recursive:
                    trace.mark_unresolved("recursive_cte")
            for h in hits_all:
                trace.merge_column(h)
            return
        if any_recursive:
            trace.mark_unresolved("recursive_cte")
            return
        if any_unknown_schema:
            trace.mark_unresolved(f"unknown_column_with_unknown_table:{col_name}")
            return

    trace.mark_unresolved(f"unknown_column:{col_name}")


def _trace_expression(
    node: exp.Expression,
    scope_stack: list[list[_BoundSource]],
    schema_map: dict[str, tuple[str, tuple[OutputColumnLineage, ...]]],
    cte_env: dict[str, tuple[OutputColumnLineage, ...] | None],
    stats: _Stats,
    trace: _ExprTrace,
    depth: int,
) -> None:
    if depth > _MAX_RECURSION_DEPTH:
        trace.mark_unresolved("max_depth_exceeded")
        return

    if isinstance(node, exp.Subquery):
        stats.has_subqueries = True
        trace.is_calculated = True
        inner = node.this
        inner_cols = _analyze_query_node(inner, schema_map, cte_env, stats, scope_stack, depth + 1)
        if not inner_cols:
            trace.mark_unresolved("empty_scalar_subquery")
            return
        for c in inner_cols:
            trace.merge_column(c)
        return

    if isinstance(node, exp.Column):
        if isinstance(node.this, exp.Star):
            trace.mark_unresolved("star_inside_expression")
            return
        _lookup_column_in_scopes(node, scope_stack, trace)
        return

    if isinstance(node, exp.Star):
        # e.g., COUNT(*) tracks row cardinality without picking a single column
        trace.tracks_row_cardinality = True
        return

    if isinstance(node, exp.Count):
        trace.is_aggregate = True
        trace.is_calculated = True
        inner = node.this
        if inner is None or isinstance(inner, exp.Star) or (
            isinstance(inner, exp.Literal) and inner.is_number
        ):
            trace.tracks_row_cardinality = True
            # Conservatively note that COUNT(*) reads cardinality of FROM sources.
            if scope_stack:
                for src in scope_stack[-1]:
                    if src.is_recursive_cte:
                        trace.mark_unresolved("recursive_cte")
                    elif src.columns is None:
                        trace.mark_unresolved(f"unknown_table:{src.base_table or src.alias}")
        for arg in node.iter_expressions():
            _trace_expression(arg, scope_stack, schema_map, cte_env, stats, trace, depth + 1)
        return

    if isinstance(node, exp.AggFunc):
        trace.is_aggregate = True
        trace.is_calculated = True
        for arg in node.iter_expressions():
            _trace_expression(arg, scope_stack, schema_map, cte_env, stats, trace, depth + 1)
        return

    if isinstance(node, exp.Window):
        trace.is_window = True
        trace.is_calculated = True
        if isinstance(node.this, exp.RowNumber):
            trace.tracks_row_cardinality = True
        for arg in node.iter_expressions():
            _trace_expression(arg, scope_stack, schema_map, cte_env, stats, trace, depth + 1)
        return

    if isinstance(node, (exp.Literal, exp.Boolean, exp.Null)):
        return

    if isinstance(node, (exp.Identifier, exp.DataType, exp.DataTypeParam, exp.Order, exp.Ordered, exp.WindowSpec, exp.Partition, exp.Where)):
        for arg in node.iter_expressions():
            _trace_expression(arg, scope_stack, schema_map, cte_env, stats, trace, depth + 1)
        return

    if isinstance(node, (exp.Paren, exp.Alias)):
        for arg in node.iter_expressions():
            _trace_expression(arg, scope_stack, schema_map, cte_env, stats, trace, depth + 1)
        return

    # Any arithmetic, CASE, COALESCE, CAST, CONCAT, Filter, function, comparison, etc.
    if isinstance(
        node,
        (
            exp.Binary,
            exp.Unary,
            exp.Case,
            exp.If,
            exp.Func,
            exp.Cast,
            exp.Filter,
            exp.WithinGroup,
            exp.Connector,
            exp.Predicate,
        ),
    ):
        trace.is_calculated = True
        for arg in node.iter_expressions():
            _trace_expression(arg, scope_stack, schema_map, cte_env, stats, trace, depth + 1)
        return

    # Unknown AST expression node: fail closed while still inspecting children.
    trace.is_calculated = True
    trace.mark_unresolved(f"unsupported_expr:{type(node).__name__.lower()}")
    for arg in node.iter_expressions():
        _trace_expression(arg, scope_stack, schema_map, cte_env, stats, trace, depth + 1)


def _analyze_with_ctes(
    node: exp.Expression,
    schema_map: dict[str, tuple[str, tuple[OutputColumnLineage, ...]]],
    outer_ctes: dict[str, tuple[OutputColumnLineage, ...] | None],
    stats: _Stats,
    outer_scopes: list[list[_BoundSource]],
    depth: int,
) -> dict[str, tuple[OutputColumnLineage, ...] | None]:
    local_ctes = dict(outer_ctes)
    with_clause = node.args.get("with_")
    if with_clause is None:
        return local_ctes
    stats.has_ctes = True
    is_recursive = bool(with_clause.args.get("recursive"))
    for cte in with_clause.expressions:
        cte_name = cte.alias_or_name.lower()
        if not cte_name:
            continue
        if is_recursive:
            local_ctes[cte_name] = None
            continue
        # Reserve name as recursive sentinel while analyzing its own body so self-ref fails closed.
        prev = local_ctes.get(cte_name)
        local_ctes[cte_name] = None
        cte_cols = _analyze_query_node(cte.this, schema_map, local_ctes, stats, outer_scopes, depth + 1)
        # Apply explicit CTE column list aliases: WITH c(a, b) AS (...)
        col_alias_nodes = cte.args.get("alias").columns if cte.args.get("alias") else []
        if col_alias_nodes and len(col_alias_nodes) == len(cte_cols):
            renamed: list[OutputColumnLineage] = []
            for idx, (col, alias_ident) in enumerate(zip(cte_cols, col_alias_nodes)):
                renamed.append(
                    OutputColumnLineage(
                        position=idx,
                        output_name=alias_ident.name,
                        source_columns=col.source_columns,
                        is_direct=col.is_direct,
                        is_alias=True,
                        is_aggregate=col.is_aggregate,
                        is_calculated=col.is_calculated,
                        is_window=col.is_window,
                        tracks_row_cardinality=col.tracks_row_cardinality,
                        is_literal=col.is_literal,
                        has_set_operation=col.has_set_operation,
                        unresolved=col.unresolved,
                        unresolved_reasons=col.unresolved_reasons,
                    )
                )
            local_ctes[cte_name] = tuple(renamed)
        else:
            local_ctes[cte_name] = cte_cols if cte_cols else None
        if prev is not None and local_ctes[cte_name] is None:
            local_ctes[cte_name] = None
    return local_ctes


def _bind_source(
    source_expr: exp.Expression,
    schema_map: dict[str, tuple[str, tuple[OutputColumnLineage, ...]]],
    cte_env: dict[str, tuple[OutputColumnLineage, ...] | None],
    stats: _Stats,
    outer_scopes: list[list[_BoundSource]],
    depth: int,
) -> _BoundSource:
    if isinstance(source_expr, exp.Table):
        return _resolve_table_source(source_expr, schema_map, cte_env, stats)
    if isinstance(source_expr, exp.Subquery):
        stats.has_subqueries = True
        alias = source_expr.alias_or_name or "_subquery"
        cols = _analyze_query_node(source_expr.this, schema_map, cte_env, stats, outer_scopes, depth + 1)
        return _BoundSource(alias=alias, columns=cols if cols else None)
    return _BoundSource(alias="_unknown", columns=None)


def _expand_star(
    sources: list[_BoundSource],
    start_pos: int,
    reason: str,
) -> list[OutputColumnLineage]:
    out: list[OutputColumnLineage] = []
    pos = start_pos
    for src in sources:
        if src.is_recursive_cte:
            out.append(
                OutputColumnLineage(
                    position=pos,
                    output_name="*",
                    source_columns=(),
                    is_direct=False,
                    is_alias=False,
                    is_aggregate=False,
                    is_calculated=False,
                    is_window=False,
                    tracks_row_cardinality=False,
                    is_literal=False,
                    has_set_operation=False,
                    unresolved=True,
                    unresolved_reasons=("recursive_cte",),
                )
            )
            pos += 1
            continue
        if src.columns is None:
            out.append(
                OutputColumnLineage(
                    position=pos,
                    output_name=f"{src.alias}.*" if src.alias else "*",
                    source_columns=(),
                    is_direct=False,
                    is_alias=False,
                    is_aggregate=False,
                    is_calculated=False,
                    is_window=False,
                    tracks_row_cardinality=False,
                    is_literal=False,
                    has_set_operation=False,
                    unresolved=True,
                    unresolved_reasons=(reason,),
                )
            )
            pos += 1
            continue
        for col in src.columns:
            out.append(
                OutputColumnLineage(
                    position=pos,
                    output_name=col.output_name,
                    source_columns=col.source_columns,
                    is_direct=col.is_direct,
                    is_alias=col.is_alias,
                    is_aggregate=col.is_aggregate,
                    is_calculated=col.is_calculated,
                    is_window=col.is_window,
                    tracks_row_cardinality=col.tracks_row_cardinality,
                    is_literal=col.is_literal,
                    has_set_operation=col.has_set_operation,
                    unresolved=col.unresolved,
                    unresolved_reasons=col.unresolved_reasons,
                )
            )
            pos += 1
    return out


def _analyze_select(
    select: exp.Select,
    schema_map: dict[str, tuple[str, tuple[OutputColumnLineage, ...]]],
    cte_env: dict[str, tuple[OutputColumnLineage, ...] | None],
    stats: _Stats,
    outer_scopes: list[list[_BoundSource]],
    depth: int,
) -> tuple[OutputColumnLineage, ...]:
    local_ctes = _analyze_with_ctes(select, schema_map, cte_env, stats, outer_scopes, depth)
    sources: list[_BoundSource] = []

    from_clause = select.args.get("from_")
    if from_clause is not None and from_clause.this is not None:
        sources.append(_bind_source(from_clause.this, schema_map, local_ctes, stats, outer_scopes, depth + 1))
    for join in select.args.get("joins") or ():
        stats.has_joins = True
        if join.this is not None:
            sources.append(_bind_source(join.this, schema_map, local_ctes, stats, outer_scopes, depth + 1))

    scope_stack = [*outer_scopes, sources]
    out: list[OutputColumnLineage] = []

    for expr in select.expressions:
        if isinstance(expr, exp.Star):
            if not sources:
                out.append(
                    OutputColumnLineage(
                        position=len(out),
                        output_name="*",
                        source_columns=(),
                        is_direct=False,
                        is_alias=False,
                        is_aggregate=False,
                        is_calculated=False,
                        is_window=False,
                        tracks_row_cardinality=False,
                        is_literal=False,
                        has_set_operation=False,
                        unresolved=True,
                        unresolved_reasons=("unexpanded_star_no_from",),
                    )
                )
            else:
                out.extend(_expand_star(sources, len(out), "unexpanded_star_unknown_table"))
            continue

        if isinstance(expr, exp.Column) and isinstance(expr.this, exp.Star):
            qual = expr.table.lower()
            matched = [s for s in sources if s.alias.lower() == qual]
            if not matched:
                out.append(
                    OutputColumnLineage(
                        position=len(out),
                        output_name=expr.sql(),
                        source_columns=(),
                        is_direct=False,
                        is_alias=False,
                        is_aggregate=False,
                        is_calculated=False,
                        is_window=False,
                        tracks_row_cardinality=False,
                        is_literal=False,
                        has_set_operation=False,
                        unresolved=True,
                        unresolved_reasons=("unexpanded_qualified_star_unknown_alias",),
                    )
                )
            else:
                out.extend(_expand_star([matched[0]], len(out), "unexpanded_qualified_star_unknown_table"))
            continue

        is_alias_node = isinstance(expr, exp.Alias)
        inner = expr.this if is_alias_node else expr
        if is_alias_node:
            out_name = expr.alias
        elif isinstance(inner, exp.Column):
            out_name = inner.name
        else:
            out_name = f"col_{len(out)}"

        trace = _ExprTrace()
        is_lit = isinstance(inner, (exp.Literal, exp.Boolean, exp.Null))
        if not is_lit:
            _trace_expression(inner, scope_stack, schema_map, local_ctes, stats, trace, depth + 1)
        else:
            trace.is_literal = True

        # Unwrap harmless parentheses to determine direct column projection.
        core = inner
        while isinstance(core, exp.Paren):
            core = core.this
        is_direct = (
            not trace.unresolved
            and not trace.is_aggregate
            and not trace.is_calculated
            and not trace.is_window
            and not trace.is_literal
            and not trace.has_set_operation
            and len(trace.sources) == 1
            and isinstance(core, exp.Column)
        )
        source_col_name = next(iter(trace.sources)).column if is_direct else None
        is_alias = is_alias_node or (is_direct and source_col_name is not None and out_name != source_col_name)

        out.append(
            OutputColumnLineage(
                position=len(out),
                output_name=out_name,
                source_columns=tuple(sorted(trace.sources)),
                is_direct=is_direct,
                is_alias=is_alias,
                is_aggregate=trace.is_aggregate,
                is_calculated=trace.is_calculated,
                is_window=trace.is_window,
                tracks_row_cardinality=trace.tracks_row_cardinality,
                is_literal=trace.is_literal,
                has_set_operation=trace.has_set_operation,
                unresolved=trace.unresolved,
                unresolved_reasons=tuple(sorted(trace.reasons)),
            )
        )

    return tuple(out)


def _analyze_set_op(
    node: exp.SetOperation,
    schema_map: dict[str, tuple[str, tuple[OutputColumnLineage, ...]]],
    cte_env: dict[str, tuple[OutputColumnLineage, ...] | None],
    stats: _Stats,
    outer_scopes: list[list[_BoundSource]],
    depth: int,
) -> tuple[OutputColumnLineage, ...]:
    stats.has_set_operations = True
    local_ctes = _analyze_with_ctes(node, schema_map, cte_env, stats, outer_scopes, depth)
    left = _analyze_query_node(node.this, schema_map, local_ctes, stats, outer_scopes, depth + 1)
    right = _analyze_query_node(node.expression, schema_map, local_ctes, stats, outer_scopes, depth + 1)
    if not left or len(left) != len(right):
        base = left or right
        if not base:
            return (
                OutputColumnLineage(
                    position=0,
                    output_name="col_0",
                    source_columns=(),
                    is_direct=False,
                    is_alias=False,
                    is_aggregate=False,
                    is_calculated=False,
                    is_window=False,
                    tracks_row_cardinality=False,
                    is_literal=False,
                    has_set_operation=True,
                    unresolved=True,
                    unresolved_reasons=("set_op_arity_mismatch",),
                ),
            )
        return tuple(
            OutputColumnLineage(
                position=idx,
                output_name=c.output_name,
                source_columns=c.source_columns,
                is_direct=False,
                is_alias=c.is_alias,
                is_aggregate=c.is_aggregate,
                is_calculated=c.is_calculated,
                is_window=c.is_window,
                tracks_row_cardinality=c.tracks_row_cardinality,
                is_literal=False,
                has_set_operation=True,
                unresolved=True,
                unresolved_reasons=tuple(sorted(set(c.unresolved_reasons) | {"set_op_arity_mismatch"})),
            )
            for idx, c in enumerate(base)
        )

    merged: list[OutputColumnLineage] = []
    for idx, (lc, rc) in enumerate(zip(left, right)):
        sources = tuple(sorted(set(lc.source_columns) | set(rc.source_columns)))
        reasons = tuple(sorted(set(lc.unresolved_reasons) | set(rc.unresolved_reasons)))
        merged.append(
            OutputColumnLineage(
                position=idx,
                output_name=lc.output_name,
                source_columns=sources,
                is_direct=False,
                is_alias=lc.is_alias,
                is_aggregate=lc.is_aggregate or rc.is_aggregate,
                is_calculated=lc.is_calculated or rc.is_calculated,
                is_window=lc.is_window or rc.is_window,
                tracks_row_cardinality=lc.tracks_row_cardinality or rc.tracks_row_cardinality,
                is_literal=lc.is_literal and rc.is_literal,
                has_set_operation=True,
                unresolved=lc.unresolved or rc.unresolved,
                unresolved_reasons=reasons,
            )
        )
    return tuple(merged)


def _analyze_query_node(
    node: exp.Expression | None,
    schema_map: dict[str, tuple[str, tuple[OutputColumnLineage, ...]]],
    cte_env: dict[str, tuple[OutputColumnLineage, ...] | None],
    stats: _Stats,
    outer_scopes: list[list[_BoundSource]],
    depth: int,
) -> tuple[OutputColumnLineage, ...]:
    if node is None or depth > _MAX_RECURSION_DEPTH:
        return (
            OutputColumnLineage(
                position=0,
                output_name="col_0",
                source_columns=(),
                is_direct=False,
                is_alias=False,
                is_aggregate=False,
                is_calculated=False,
                is_window=False,
                tracks_row_cardinality=False,
                is_literal=False,
                has_set_operation=False,
                unresolved=True,
                unresolved_reasons=("unsupported_or_deep_query",),
            ),
        )
    if isinstance(node, exp.Subquery):
        return _analyze_query_node(node.this, schema_map, cte_env, stats, outer_scopes, depth + 1)
    if isinstance(node, exp.Select):
        return _analyze_select(node, schema_map, cte_env, stats, outer_scopes, depth)
    if isinstance(node, exp.SetOperation):
        return _analyze_set_op(node, schema_map, cte_env, stats, outer_scopes, depth)
    return (
        OutputColumnLineage(
            position=0,
            output_name="col_0",
            source_columns=(),
            is_direct=False,
            is_alias=False,
            is_aggregate=False,
            is_calculated=False,
            is_window=False,
            tracks_row_cardinality=False,
            is_literal=False,
            has_set_operation=False,
            unresolved=True,
            unresolved_reasons=(f"unsupported_statement:{type(node).__name__.lower()}",),
        ),
    )


def analyze_query_lineage(
    sql: str,
    schema: Mapping[str, Mapping[str, Any]] | Mapping[str, Iterable[str]],
    *,
    dialect: str = "postgres",
    source_id: str | None = None,
) -> QueryLineageReport:
    """Analyze a single read-only SQL query and return output-column lineage.

    Fail-closed: parse errors, multiple statements, unknown/ambiguous columns,
    recursive CTEs, and unexpanded stars set has_unresolved=True.
    """
    if not isinstance(sql, str) or not sql.strip():
        return QueryLineageReport(
            dialect=dialect,
            columns=(),
            referenced_tables=(),
            has_unresolved=True,
            has_aggregates=False,
            has_joins=False,
            has_ctes=False,
            has_subqueries=False,
            has_set_operations=False,
            parse_error="empty_sql",
        )
    try:
        statements = [s for s in parse(sql, read=dialect) if s is not None]
    except (SqlglotError, ValueError, TypeError):
        return QueryLineageReport(
            dialect=dialect,
            columns=(),
            referenced_tables=(),
            has_unresolved=True,
            has_aggregates=False,
            has_joins=False,
            has_ctes=False,
            has_subqueries=False,
            has_set_operations=False,
            parse_error="sql_parse_error",
        )
    if len(statements) != 1:
        return QueryLineageReport(
            dialect=dialect,
            columns=(),
            referenced_tables=(),
            has_unresolved=True,
            has_aggregates=False,
            has_joins=False,
            has_ctes=False,
            has_subqueries=False,
            has_set_operations=False,
            parse_error="multiple_statements_not_allowed",
        )

    stmt = statements[0]
    if not isinstance(stmt, (exp.Select, exp.SetOperation)):
        return QueryLineageReport(
            dialect=dialect,
            columns=(),
            referenced_tables=(),
            has_unresolved=True,
            has_aggregates=False,
            has_joins=False,
            has_ctes=False,
            has_subqueries=False,
            has_set_operations=False,
            parse_error=f"unsupported_statement:{type(stmt).__name__.lower()}",
        )

    schema_map = _normalize_schema(schema, source_id)
    stats = _Stats()
    cols = _analyze_query_node(stmt, schema_map, {}, stats, [], 0)
    return QueryLineageReport(
        dialect=dialect,
        columns=cols,
        referenced_tables=tuple(sorted(stats.tables)),
        has_unresolved=any(c.unresolved for c in cols),
        has_aggregates=any(c.is_aggregate for c in cols),
        has_joins=stats.has_joins,
        has_ctes=stats.has_ctes,
        has_subqueries=stats.has_subqueries,
        has_set_operations=stats.has_set_operations,
    )


def analyze_federation_lineage(
    join_plan: Mapping[str, Any],
    left_lineage: QueryLineageReport,
    right_lineage: QueryLineageReport,
) -> QueryLineageReport:
    """Propagate output lineage across a two-source bounded federation join plan.

    Expected join_plan shape (synthetic or parsed logical plan dict):
      {
        "left_key": "customer_id",
        "right_key": "id",
        "output_columns": [
          {"side": "left", "column": "customer_id", "alias": "cid"},
          {"side": "right", "column": "total", "alias": "order_total", "calculated": false},
        ]
      }
    """
    left_by_name = {c.output_name.lower(): c for c in left_lineage.columns}
    right_by_name = {c.output_name.lower(): c for c in right_lineage.columns}

    # Verify join key lineage is also tracked and surfaces unresolved keys.
    join_key_unresolved: list[str] = []
    left_key = str(join_plan.get("left_key", "")).lower()
    right_key = str(join_plan.get("right_key", "")).lower()
    if not left_key or left_key not in left_by_name or left_by_name[left_key].unresolved:
        join_key_unresolved.append("unresolved_left_join_key")
    if not right_key or right_key not in right_by_name or right_by_name[right_key].unresolved:
        join_key_unresolved.append("unresolved_right_join_key")

    projections = join_plan.get("output_columns")
    if not isinstance(projections, list) or not projections:
        return QueryLineageReport(
            dialect="federation",
            columns=(),
            referenced_tables=tuple(sorted(set(left_lineage.referenced_tables) | set(right_lineage.referenced_tables))),
            has_unresolved=True,
            has_aggregates=left_lineage.has_aggregates or right_lineage.has_aggregates,
            has_joins=True,
            has_ctes=left_lineage.has_ctes or right_lineage.has_ctes,
            has_subqueries=left_lineage.has_subqueries or right_lineage.has_subqueries,
            has_set_operations=left_lineage.has_set_operations or right_lineage.has_set_operations,
            parse_error="missing_federation_projections",
        )

    out: list[OutputColumnLineage] = []
    for idx, spec in enumerate(projections):
        if not isinstance(spec, Mapping):
            out.append(
                OutputColumnLineage(
                    position=idx,
                    output_name=f"col_{idx}",
                    source_columns=(),
                    is_direct=False,
                    is_alias=False,
                    is_aggregate=False,
                    is_calculated=False,
                    is_window=False,
                    tracks_row_cardinality=False,
                    is_literal=False,
                    has_set_operation=False,
                    unresolved=True,
                    unresolved_reasons=("invalid_projection_spec",),
                )
            )
            continue
        side = str(spec.get("side", "")).lower()
        col_name = str(spec.get("column", ""))
        alias = str(spec.get("alias") or col_name or f"col_{idx}")
        is_calc = bool(spec.get("calculated", False))
        lookup = left_by_name if side == "left" else right_by_name if side == "right" else None
        if lookup is None or col_name.lower() not in lookup:
            out.append(
                OutputColumnLineage(
                    position=idx,
                    output_name=alias,
                    source_columns=(),
                    is_direct=False,
                    is_alias=alias != col_name,
                    is_aggregate=False,
                    is_calculated=is_calc,
                    is_window=False,
                    tracks_row_cardinality=False,
                    is_literal=False,
                    has_set_operation=False,
                    unresolved=True,
                    unresolved_reasons=(f"unresolved_federation_column:{side}.{col_name}",),
                )
            )
            continue

        src = lookup[col_name.lower()]
        reasons = set(src.unresolved_reasons) | set(join_key_unresolved)
        unresolved = src.unresolved or bool(join_key_unresolved)
        out.append(
            OutputColumnLineage(
                position=idx,
                output_name=alias,
                source_columns=src.source_columns,
                is_direct=src.is_direct and not is_calc and not unresolved,
                is_alias=src.is_alias or (alias != col_name),
                is_aggregate=src.is_aggregate,
                is_calculated=src.is_calculated or is_calc,
                is_window=src.is_window,
                tracks_row_cardinality=src.tracks_row_cardinality,
                is_literal=src.is_literal,
                has_set_operation=src.has_set_operation,
                unresolved=unresolved,
                unresolved_reasons=tuple(sorted(reasons)),
            )
        )

    return QueryLineageReport(
        dialect="federation",
        columns=tuple(out),
        referenced_tables=tuple(sorted(set(left_lineage.referenced_tables) | set(right_lineage.referenced_tables))),
        has_unresolved=any(c.unresolved for c in out) or bool(join_key_unresolved),
        has_aggregates=any(c.is_aggregate for c in out) or left_lineage.has_aggregates or right_lineage.has_aggregates,
        has_joins=True,
        has_ctes=left_lineage.has_ctes or right_lineage.has_ctes,
        has_subqueries=left_lineage.has_subqueries or right_lineage.has_subqueries,
        has_set_operations=left_lineage.has_set_operations or right_lineage.has_set_operations,
    )


def annotate_lineage_sensitivity(
    lineage: QueryLineageReport,
    classification: SchemaClassificationReport,
) -> tuple[LineageSensitivityAnnotation, ...]:
    """Conservatively attach local schema sensitivity classifications to query outputs.

    Unresolved columns receive category 'UNKNOWN_UNRESOLVED' and RESTRICT action.
    Aggregates and calculated fields inherit the strictest upstream category and
    NEVER clear sensitivity or mark safe_for_external_release=True.
    """
    by_key = {
        (fc.table.lower(), fc.column.lower()): fc for fc in classification.fields
    }
    annotations: list[LineageSensitivityAnnotation] = []
    for col in lineage.columns:
        if col.unresolved:
            annotations.append(
                LineageSensitivityAnnotation(
                    position=col.position,
                    output_name=col.output_name,
                    inherited_category="UNKNOWN_UNRESOLVED",
                    suggested_action=SuggestedAction.RESTRICT.value,
                    unresolved=True,
                    reasons=tuple(sorted(set(col.unresolved_reasons) | {"lineage:unresolved"})),
                )
            )
            continue

        best_cat = SensitivityCategory.NONE.value
        best_action = SuggestedAction.ALLOW.value
        reasons: set[str] = set()
        for ref in col.source_columns:
            fc = by_key.get((ref.table.lower(), ref.column.lower()))
            if fc is None:
                best_cat = "UNKNOWN_UNRESOLVED"
                best_action = SuggestedAction.RESTRICT.value
                reasons.add(f"lineage:unclassified_source:{ref.table}.{ref.column}")
                continue
            if _CATEGORY_PRECEDENCE[fc.category.value] > _CATEGORY_PRECEDENCE[best_cat]:
                best_cat = fc.category.value
            if _ACTION_PRECEDENCE[fc.suggested_action.value] > _ACTION_PRECEDENCE[best_action]:
                best_action = fc.suggested_action.value
            reasons.update(fc.reasons)

        if col.is_aggregate:
            reasons.add("lineage:aggregate_never_auto_safe")
        if col.is_calculated:
            reasons.add("lineage:calculated_never_auto_safe")
        if col.tracks_row_cardinality:
            reasons.add("lineage:tracks_row_cardinality")

        annotations.append(
            LineageSensitivityAnnotation(
                position=col.position,
                output_name=col.output_name,
                inherited_category=best_cat,
                suggested_action=best_action,
                unresolved=False,
                reasons=tuple(sorted(reasons)),
            )
        )
    return tuple(annotations)
