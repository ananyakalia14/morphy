"""Strict typed MongoDB read-only query parser, policy compiler, and plan verifier (P5-03).

Implements docs/contracts/mongodb-readonly-v1.md:
- Distinct internal MongoReadPlan (never reuses SQL CompiledPlan / plan-v2).
- Fail-closed JSON decoder (8 KiB max, duplicate keys rejected, depth <= 6, no NaN/Inf).
- Only ordinary physical collections; strict ASCII names ^[A-Za-z_][A-Za-z0-9_]{0,63}$.
- v1 scalar BSON types only: string, bool, int, long.
- Runtime aggregation-expression $type guards for EVERY policy and visible field.
- All constant values wrapped in $literal (neutralizing $-prefixed string values).
- Mandatory row_rules (eq only, binary case-sensitive) ANDed before user filters.
- Hidden policy-only fields never cross Stage 2 positive $project.
- Recursive pipeline grammar allowlist verification + canonical byte-level recompilation.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Mapping
from uuid import UUID

from .adapters.base import AdapterPlanError, CredentialLease

COMPILER_VERSION = "mongo-v1"
PLAN_DOMAIN = "morphy-mongo-plan-v1"

MAX_REQUEST_BYTES = 8192
MAX_JSON_DEPTH = 6
MAX_FIELDS = 20
MAX_FILTERS = 12
MAX_SORT_KEYS = 3
MAX_LIMIT = 1000
DEFAULT_LIMIT = 100
MAX_STRING_BYTES = 512

INT32_MIN = -(2**31)
INT32_MAX = 2**31 - 1
INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
ALLOWED_SCALAR_TYPES = frozenset({"string", "bool", "int", "long"})
ALLOWED_POLICY_MODES = frozenset({"QUERY_ONLY", "SCHEMA_EDIT"})
ALLOWED_OPERATIONS = frozenset({"list", "count", "group_count"})
ALLOWED_EQ_OPS = frozenset({"eq", "ne"})
ALLOWED_ORDER_OPS = frozenset({"gt", "gte", "lt", "lte"})
ALLOWED_USER_OPS = ALLOWED_EQ_OPS | ALLOWED_ORDER_OPS
ALLOWED_DIRECTIONS = frozenset({"asc", "desc"})
ALLOWED_TOP_KEYS = frozenset({"collection", "operation", "fields", "filters", "sort", "group_by", "limit"})
ALLOWED_FILTER_KEYS = frozenset({"field", "op", "value"})
ALLOWED_SORT_KEYS = frozenset({"field", "direction"})
ALLOWED_RULE_KEYS = frozenset({"table", "column", "op", "value"})

ALLOWED_PIPELINE_STAGES = frozenset({"$match", "$project", "$sort", "$limit", "$count", "$group"})
ALLOWED_EXPR_OPS = frozenset(
    {"$expr", "$and", "$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$type", "$literal", "$sum"}
)


class MongoPolicyError(AdapterPlanError):
    """Redacted policy/compiler rejection for MongoDB read-only plans."""

    code = "MONGO_POLICY_DENIED"
    http_status = 422


def canonical_json(value: Any) -> str:
    """Deterministic UTF-8 JSON (sorted keys, preserved list order, no NaN/Inf)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _require_ident(name: Any, label: str) -> str:
    if type(name) is not str or not IDENT_RE.fullmatch(name):
        raise MongoPolicyError(f"Invalid MongoDB {label} identifier.")
    if name.lower().startswith("system"):
        if name.lower().startswith("system.") or name.lower() == "system":
            raise MongoPolicyError(f"System MongoDB {label} is forbidden.")
    return name


def _validate_scalar_value(value: Any, bson_type: str, label: str) -> str | bool | int:
    if bson_type == "string":
        if type(value) is not str:
            raise MongoPolicyError(f"Expected string value for {label}.")
        if "\x00" in value:
            raise MongoPolicyError(f"NUL byte forbidden in {label}.")
        if len(value.encode("utf-8")) > MAX_STRING_BYTES:
            raise MongoPolicyError(f"String value exceeds {MAX_STRING_BYTES} UTF-8 bytes for {label}.")
        return value
    if bson_type == "bool":
        if type(value) is not bool:
            raise MongoPolicyError(f"Expected boolean value for {label}.")
        return value
    if bson_type == "int":
        if type(value) is not int or not (INT32_MIN <= value <= INT32_MAX):
            raise MongoPolicyError(f"Expected 32-bit integer value for {label}.")
        return value
    if bson_type == "long":
        if type(value) is not int or not (INT64_MIN <= value <= INT64_MAX):
            raise MongoPolicyError(f"Expected 64-bit integer value for {label}.")
        return value
    raise MongoPolicyError(f"Unsupported BSON scalar type for {label}.")


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise MongoPolicyError("Duplicate JSON key rejected.")
        out[key] = val
    return out


def _reject_bad_constant(token: str) -> Any:
    raise MongoPolicyError("Non-standard JSON numeric literal rejected.")


def _check_json_depth(value: Any, depth: int = 1) -> None:
    if depth > MAX_JSON_DEPTH:
        raise MongoPolicyError("JSON nesting depth exceeds maximum.")
    if isinstance(value, dict):
        for k, v in value.items():
            if type(k) is not str or "\x00" in k:
                raise MongoPolicyError("Invalid JSON key.")
            _check_json_depth(v, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_json_depth(item, depth + 1)
    elif value is None or type(value) in (str, bool, int):
        if type(value) is str and "\x00" in value:
            raise MongoPolicyError("NUL byte forbidden in request.")
    else:
        raise MongoPolicyError("Unsupported non-scalar literal in request.")


@dataclass(frozen=True)
class MongoCollectionSchema:
    """Server-controlled physical collection metadata (no data sampling)."""

    name: str
    fields: Mapping[str, str]
    collection_type: str = "collection"

    def __post_init__(self) -> None:
        _require_ident(self.name, "collection")
        if self.collection_type != "collection":
            raise MongoPolicyError("Only ordinary physical MongoDB collections are permitted.")
        if not self.fields:
            raise MongoPolicyError("Collection schema must declare at least one field.")
        clean_fields: dict[str, str] = {}
        for fname, ftype in self.fields.items():
            _require_ident(fname, "field")
            if ftype not in ALLOWED_SCALAR_TYPES:
                raise MongoPolicyError(f"Unsupported declared BSON type: {ftype}.")
            clean_fields[fname] = ftype
        object.__setattr__(self, "fields", clean_fields)


@dataclass(frozen=True)
class MongoSchemaSnapshot:
    """Immutable server-owned schema snapshot for a single MongoDB database."""

    database: str
    collections: Mapping[str, MongoCollectionSchema]

    def __post_init__(self) -> None:
        _require_ident(self.database, "database")
        if not self.collections:
            raise MongoPolicyError("Schema snapshot must contain at least one collection.")
        clean: dict[str, MongoCollectionSchema] = {}
        for cname, cschema in self.collections.items():
            _require_ident(cname, "collection")
            if cschema.name != cname:
                raise MongoPolicyError("Collection schema key mismatch.")
            clean[cname] = cschema
        object.__setattr__(self, "collections", clean)

    def digest(self) -> str:
        payload = {
            "database": self.database,
            "collections": {
                cname: {
                    "type": cschema.collection_type,
                    "fields": dict(sorted(cschema.fields.items())),
                }
                for cname, cschema in sorted(self.collections.items())
            },
        }
        return canonical_digest(payload)


@dataclass(frozen=True)
class MongoEffectivePolicy:
    """Server-resolved effective permissions for one actor on one MongoDB source."""

    mode: str
    table_columns: Mapping[str, tuple[str, ...]]
    row_rules: tuple[Mapping[str, Any], ...] = ()
    allow_unrestricted_rows: bool = False

    def __post_init__(self) -> None:
        if self.mode not in ALLOWED_POLICY_MODES:
            raise MongoPolicyError("Effective policy mode does not permit typed MongoDB queries.")
        clean_cols: dict[str, tuple[str, ...]] = {}
        for cname, cols in self.table_columns.items():
            _require_ident(cname, "collection")
            if not isinstance(cols, (list, tuple)):
                raise MongoPolicyError("Policy table_columns must be sequences of field names.")
            dedup: list[str] = []
            seen: set[str] = set()
            for col in cols:
                _require_ident(col, "field")
                if col not in seen:
                    seen.add(col)
                    dedup.append(col)
            if not dedup:
                raise MongoPolicyError("Policy collection grant cannot be empty.")
            clean_cols[cname] = tuple(dedup)
        object.__setattr__(self, "table_columns", clean_cols)
        clean_rules: list[dict[str, Any]] = []
        for rule in self.row_rules:
            if not isinstance(rule, Mapping) or set(rule.keys()) != ALLOWED_RULE_KEYS:
                raise MongoPolicyError("Malformed row policy rule.")
            _require_ident(rule["table"], "collection")
            _require_ident(rule["column"], "field")
            if rule["op"] != "eq":
                raise MongoPolicyError("Only eq row policy rules are permitted for MongoDB v1.")
            clean_rules.append(
                {
                    "table": rule["table"],
                    "column": rule["column"],
                    "op": "eq",
                    "value": rule["value"],
                }
            )
        object.__setattr__(self, "row_rules", tuple(clean_rules))

    def digest(self) -> str:
        payload = {
            "mode": self.mode,
            "table_columns": {k: sorted(v) for k, v in sorted(self.table_columns.items())},
            "row_rules": sorted(
                (dict(r) for r in self.row_rules), key=lambda r: canonical_json(r)
            ),
            "allow_unrestricted_rows": bool(self.allow_unrestricted_rows),
        }
        return canonical_digest(payload)


@dataclass(frozen=True)
class MongoReadPlan:
    """Frozen internal compiled plan bound to source, schema, policy, lease, and AST."""

    database_id: UUID
    dialect: str
    source_schema: str
    collection: str
    operation: str
    compiler_version: str
    request_ast: Mapping[str, Any]
    ast_digest: str
    schema_digest: str
    policy_digest: str
    lease_fingerprint: str
    pipeline: tuple[dict[str, Any], ...]
    pipeline_digest: str
    plan_hash: str
    output_columns: tuple[str, ...]
    output_types: Mapping[str, str]
    field_types: Mapping[str, str]


def _make_mongo_plan_hash(
    *,
    database_id: UUID,
    source_schema: str,
    collection: str,
    operation: str,
    compiler_version: str,
    ast_digest: str,
    schema_digest: str,
    policy_digest: str,
    lease_fingerprint: str,
    pipeline_digest: str,
) -> str:
    payload = [
        PLAN_DOMAIN,
        str(database_id),
        "mongodb",
        source_schema,
        collection,
        operation,
        compiler_version,
        ast_digest,
        schema_digest,
        policy_digest,
        lease_fingerprint,
        pipeline_digest,
    ]
    return canonical_digest(payload)


def decode_mongo_request(raw: bytes | str) -> dict[str, Any]:
    """Strictly decode a typed MongoDB query request payload (max 8 KiB)."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_REQUEST_BYTES:
            raise MongoPolicyError("MongoDB request payload exceeds 8 KiB limit.")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise MongoPolicyError("MongoDB request payload must be valid UTF-8.") from None
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > MAX_REQUEST_BYTES:
            raise MongoPolicyError("MongoDB request payload exceeds 8 KiB limit.")
        text = raw
    else:
        raise MongoPolicyError("MongoDB request payload must be bytes or str.")

    if "\x00" in text:
        raise MongoPolicyError("NUL byte forbidden in MongoDB request.")

    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_bad_constant,
        )
    except MongoPolicyError:
        raise
    except ValueError:
        raise MongoPolicyError("Invalid JSON in MongoDB request.") from None

    if not isinstance(parsed, dict):
        raise MongoPolicyError("MongoDB request must be a JSON object.")
    _check_json_depth(parsed)
    unknown = set(parsed.keys()) - ALLOWED_TOP_KEYS
    if unknown:
        raise MongoPolicyError("Unknown field in MongoDB request.")
    return parsed


def _validate_and_normalize_ast(
    request: Mapping[str, Any],
    snapshot: MongoSchemaSnapshot,
    policy: MongoEffectivePolicy,
) -> tuple[dict[str, Any], MongoCollectionSchema, list[dict[str, Any]], set[str]]:
    if "collection" not in request or "operation" not in request:
        raise MongoPolicyError("MongoDB request requires collection and operation.")
    collection = _require_ident(request["collection"], "collection")
    operation = request["operation"]
    if type(operation) is not str or operation not in ALLOWED_OPERATIONS:
        raise MongoPolicyError("Unsupported MongoDB operation.")

    if collection not in snapshot.collections:
        raise MongoPolicyError("Requested collection is not in the authorized schema snapshot.")
    if collection not in policy.table_columns:
        raise MongoPolicyError("Access to requested collection is denied by policy.")
    col_schema = snapshot.collections[collection]
    visible_fields = set(policy.table_columns[collection]) & set(col_schema.fields.keys())
    if not visible_fields:
        raise MongoPolicyError("No permitted fields available for collection.")

    def _check_visible(fname: Any, label: str) -> str:
        ident = _require_ident(fname, label)
        if ident not in visible_fields:
            raise MongoPolicyError(f"Field '{ident}' is not permitted on collection '{collection}'.")
        return ident

    # Validate mandatory row rules strictly for the selected collection (policy-only fields allowed).
    applicable_rules: list[dict[str, Any]] = []
    for rule in policy.row_rules:
        if rule["table"] != collection:
            continue
        rcol = rule["column"]
        if rcol not in col_schema.fields:
            raise MongoPolicyError(f"Row policy references unknown field '{rcol}'.")
        rtype = col_schema.fields[rcol]
        rval = _validate_scalar_value(rule["value"], rtype, f"row_rule.{rcol}")
        applicable_rules.append({"column": rcol, "type": rtype, "value": rval})
    if not applicable_rules and not policy.allow_unrestricted_rows:
        raise MongoPolicyError("Row policy rules are required for this collection.")

    # Validate filters.
    raw_filters = request.get("filters", [])
    if not isinstance(raw_filters, list) or len(raw_filters) > MAX_FILTERS:
        raise MongoPolicyError(f"filters must be a list of at most {MAX_FILTERS} entries.")
    norm_filters: list[dict[str, Any]] = []
    consumed_visible: set[str] = set()
    for fobj in raw_filters:
        if not isinstance(fobj, dict) or set(fobj.keys()) != ALLOWED_FILTER_KEYS:
            raise MongoPolicyError("Malformed filter entry.")
        fname = _check_visible(fobj["field"], "filter field")
        op = fobj["op"]
        if type(op) is not str or op not in ALLOWED_USER_OPS:
            raise MongoPolicyError("Unsupported filter operator.")
        ftype = col_schema.fields[fname]
        if op in ALLOWED_ORDER_OPS and ftype not in {"int", "long"}:
            raise MongoPolicyError(f"Operator '{op}' is only allowed for int/long fields.")
        fval = _validate_scalar_value(fobj["value"], ftype, f"filter.{fname}")
        consumed_visible.add(fname)
        norm_filters.append({"field": fname, "op": op, "value": fval})

    norm_ast: dict[str, Any] = {
        "collection": collection,
        "operation": operation,
        "filters": norm_filters,
    }

    if operation == "list":
        if "group_by" in request:
            raise MongoPolicyError("group_by is not allowed for list operation.")
        raw_fields = request.get("fields")
        if not isinstance(raw_fields, list) or not (1 <= len(raw_fields) <= MAX_FIELDS):
            raise MongoPolicyError(f"list requires 1..{MAX_FIELDS} unique fields.")
        norm_fields: list[str] = []
        seen_fields: set[str] = set()
        for f in raw_fields:
            fname = _check_visible(f, "field")
            if fname in seen_fields:
                raise MongoPolicyError("Duplicate field in list request.")
            seen_fields.add(fname)
            norm_fields.append(fname)
            consumed_visible.add(fname)

        raw_sort = request.get("sort", [])
        if not isinstance(raw_sort, list) or len(raw_sort) > MAX_SORT_KEYS:
            raise MongoPolicyError(f"sort must be a list of at most {MAX_SORT_KEYS} entries.")
        norm_sort: list[dict[str, str]] = []
        seen_sort: set[str] = set()
        for sobj in raw_sort:
            if not isinstance(sobj, dict) or set(sobj.keys()) != ALLOWED_SORT_KEYS:
                raise MongoPolicyError("Malformed sort entry.")
            sname = _check_visible(sobj["field"], "sort field")
            if sname in seen_sort:
                raise MongoPolicyError("Duplicate sort field.")
            direction = sobj["direction"]
            if type(direction) is not str or direction not in ALLOWED_DIRECTIONS:
                raise MongoPolicyError("sort direction must be asc or desc.")
            seen_sort.add(sname)
            consumed_visible.add(sname)
            norm_sort.append({"field": sname, "direction": direction})

        limit = request.get("limit", DEFAULT_LIMIT)
        if type(limit) is not int or not (1 <= limit <= MAX_LIMIT):
            raise MongoPolicyError(f"limit must be an integer between 1 and {MAX_LIMIT}.")

        norm_ast["fields"] = norm_fields
        norm_ast["sort"] = norm_sort
        norm_ast["limit"] = limit

    elif operation == "count":
        for forbidden in ("fields", "sort", "group_by"):
            if forbidden in request:
                raise MongoPolicyError(f"{forbidden} is not allowed for count operation.")
        if "limit" in request:
            limit = request["limit"]
            if type(limit) is not int or not (1 <= limit <= MAX_LIMIT):
                raise MongoPolicyError(f"limit must be an integer between 1 and {MAX_LIMIT}.")

    elif operation == "group_count":
        if "fields" in request:
            raise MongoPolicyError("fields is not allowed for group_count operation.")
        group_by = _check_visible(request.get("group_by"), "group_by field")
        consumed_visible.add(group_by)

        raw_sort = request.get("sort", [])
        if not isinstance(raw_sort, list) or len(raw_sort) > 2:
            raise MongoPolicyError("group_count sort accepts at most 2 keys (group, count).")
        norm_sort = []
        seen_sort = set()
        for sobj in raw_sort:
            if not isinstance(sobj, dict) or set(sobj.keys()) != ALLOWED_SORT_KEYS:
                raise MongoPolicyError("Malformed sort entry.")
            skey = sobj["field"]
            if skey not in {"group", "count"} or skey in seen_sort:
                raise MongoPolicyError("group_count sort keys must be unique 'group' or 'count'.")
            direction = sobj["direction"]
            if type(direction) is not str or direction not in ALLOWED_DIRECTIONS:
                raise MongoPolicyError("sort direction must be asc or desc.")
            seen_sort.add(skey)
            norm_sort.append({"field": skey, "direction": direction})

        limit = request.get("limit", DEFAULT_LIMIT)
        if type(limit) is not int or not (1 <= limit <= MAX_LIMIT):
            raise MongoPolicyError(f"limit must be an integer between 1 and {MAX_LIMIT}.")

        norm_ast["group_by"] = group_by
        norm_ast["sort"] = norm_sort
        norm_ast["limit"] = limit

    return norm_ast, col_schema, applicable_rules, consumed_visible


def _build_pipeline(
    norm_ast: Mapping[str, Any],
    col_schema: MongoCollectionSchema,
    applicable_rules: list[dict[str, Any]],
    consumed_visible: set[str],
) -> tuple[list[dict[str, Any]], tuple[str, ...], dict[str, str]]:
    """Build deterministic aggregation pipeline from fixed safe templates."""
    and_clauses: list[dict[str, Any]] = []

    # 1) Mandatory policy rules FIRST with explicit $type guard and $literal value.
    for rule in applicable_rules:
        col = rule["column"]
        and_clauses.append({"$eq": [{"$type": f"${col}"}, {"$literal": rule["type"]}]})
        and_clauses.append({"$eq": [f"${col}", {"$literal": rule["value"]}]})

    # 2) User filters with explicit $type guard and $literal value.
    guarded_visible: set[str] = set()
    for fobj in norm_ast["filters"]:
        col = fobj["field"]
        ftype = col_schema.fields[col]
        if col not in guarded_visible:
            and_clauses.append({"$eq": [{"$type": f"${col}"}, {"$literal": ftype}]})
            guarded_visible.add(col)
        and_clauses.append({f"${fobj['op']}": [f"${col}", {"$literal": fobj["value"]}]})

    # 3) Remaining visible consumed fields (requested, sort-only, group_by) $type guarded.
    for col in sorted(consumed_visible - guarded_visible):
        ftype = col_schema.fields[col]
        and_clauses.append({"$eq": [{"$type": f"${col}"}, {"$literal": ftype}]})

    pipeline: list[dict[str, Any]] = []
    if and_clauses:
        pipeline.append({"$match": {"$expr": {"$and": and_clauses}}})
    else:
        # Only reachable when allow_unrestricted_rows=True, no filters, and count with no fields.
        pipeline.append({"$match": {"$expr": {"$eq": [{"$literal": 1}, {"$literal": 1}]}}})

    operation = norm_ast["operation"]
    if operation == "list":
        # Positive pre-sort projection (hidden policy-only fields NEVER pass Stage 2).
        pre_proj: dict[str, Any] = {"_id": 0}
        for col in sorted(consumed_visible):
            pre_proj[col] = 1
        pipeline.append({"$project": pre_proj})

        if norm_ast["sort"]:
            sort_doc = {
                s["field"]: (1 if s["direction"] == "asc" else -1) for s in norm_ast["sort"]
            }
            pipeline.append({"$sort": sort_doc})
        pipeline.append({"$limit": norm_ast["limit"]})

        # Final exact projection removing any sort-only fields and keeping _id:0 unless requested.
        final_proj: dict[str, Any] = {"_id": 0}
        for col in norm_ast["fields"]:
            final_proj[col] = 1
        pipeline.append({"$project": final_proj})

        out_cols = tuple(norm_ast["fields"])
        out_types = {col: col_schema.fields[col] for col in out_cols}
        return pipeline, out_cols, out_types

    if operation == "count":
        # Fixed constant positive projection (never negative-only map).
        pipeline.append({"$project": {"_id": 0, "_c": {"$literal": 1}}})
        pipeline.append({"$count": "count"})
        return pipeline, ("count",), {"count": "long"}

    # group_count
    gfield = norm_ast["group_by"]
    pipeline.append({"$project": {"_id": 0, gfield: 1}})
    pipeline.append({"$group": {"_id": f"${gfield}", "count": {"$sum": 1}}})
    if norm_ast["sort"]:
        sort_doc = {}
        for s in norm_ast["sort"]:
            key = "_id" if s["field"] == "group" else "count"
            sort_doc[key] = 1 if s["direction"] == "asc" else -1
        pipeline.append({"$sort": sort_doc})
    pipeline.append({"$limit": norm_ast["limit"]})
    pipeline.append({"$project": {"_id": 0, "group": "$_id", "count": 1}})
    return pipeline, ("group", "count"), {"group": col_schema.fields[gfield], "count": "long"}


def _verify_expr_node(node: Any) -> None:
    if isinstance(node, dict):
        if len(node) != 1:
            raise MongoPolicyError("Aggregation expression node must have exactly one operator key.")
        op, arg = next(iter(node.items()))
        if op not in ALLOWED_EXPR_OPS:
            raise MongoPolicyError(f"Disallowed MongoDB expression operator: {op}.")
        if op == "$literal":
            if type(arg) not in (str, bool, int):
                raise MongoPolicyError("$literal value must be a strict scalar (str/bool/int).")
            return
        if op == "$type":
            if type(arg) is not str or not arg.startswith("$") or not IDENT_RE.fullmatch(arg[1:]):
                raise MongoPolicyError("Invalid $type field reference.")
            return
        if op == "$sum":
            if type(arg) is not int or arg != 1:
                raise MongoPolicyError("Only fixed {$sum: 1} accumulator is allowed.")
            return
        if op == "$and":
            if not isinstance(arg, list) or not arg:
                raise MongoPolicyError("$and must be a non-empty list.")
            for child in arg:
                _verify_expr_node(child)
            return
        if op == "$expr":
            _verify_expr_node(arg)
            return
        # Binary comparison ops ($eq/$ne/$gt/$gte/$lt/$lte)
        if not isinstance(arg, list) or len(arg) != 2:
            raise MongoPolicyError(f"Comparison operator {op} requires exactly 2 operands.")
        for operand in arg:
            _verify_expr_node(operand)
        return
    if type(node) is str and node.startswith("$") and IDENT_RE.fullmatch(node[1:]):
        return
    raise MongoPolicyError("Disallowed token inside MongoDB aggregation expression.")


def verify_pipeline_grammar(pipeline: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> None:
    """Recursively verify every pipeline stage and operator against the fixed allowlist."""
    if not isinstance(pipeline, (list, tuple)) or not pipeline:
        raise MongoPolicyError("Aggregation pipeline must be non-empty.")
    if next((s for s in pipeline if not isinstance(s, dict) or len(s) != 1), None) is not None:
        raise MongoPolicyError("Each pipeline stage must contain exactly one stage operator.")

    first_op = next(iter(pipeline[0].keys()))
    if first_op != "$match":
        raise MongoPolicyError("Pipeline must begin with mandatory $match stage.")

    for idx, stage in enumerate(pipeline):
        op, spec = next(iter(stage.items()))
        if op not in ALLOWED_PIPELINE_STAGES:
            raise MongoPolicyError(f"Forbidden MongoDB pipeline stage: {op}.")
        if op == "$match":
            if idx != 0 or not isinstance(spec, dict) or set(spec.keys()) != {"$expr"}:
                raise MongoPolicyError("Only initial compiler-owned $match with $expr is permitted.")
            _verify_expr_node(spec)
        elif op == "$project":
            if not isinstance(spec, dict) or "_id" not in spec:
                raise MongoPolicyError("Positive $project must explicitly control _id.")
            for k, v in spec.items():
                if not IDENT_RE.fullmatch(k):
                    raise MongoPolicyError("Invalid field in $project stage.")
                if k == "_id":
                    if v not in (0, 1):
                        raise MongoPolicyError("_id projection must be 0 or 1.")
                elif v == 1:
                    continue
                elif v == "$_id" and k == "group":
                    continue
                elif isinstance(v, dict) and v == {"$literal": 1} and k == "_c":
                    continue
                else:
                    raise MongoPolicyError("Disallowed expression in $project stage.")
        elif op == "$sort":
            if not isinstance(spec, dict) or not spec or len(spec) > MAX_SORT_KEYS:
                raise MongoPolicyError("Invalid $sort stage.")
            for k, v in spec.items():
                if not IDENT_RE.fullmatch(k) or type(v) is not int or v not in (1, -1):
                    raise MongoPolicyError("Invalid entry in $sort stage.")
        elif op == "$limit":
            if type(spec) is not int or not (1 <= spec <= MAX_LIMIT):
                raise MongoPolicyError("Invalid $limit stage.")
        elif op == "$count":
            if spec != "count":
                raise MongoPolicyError("Only fixed $count:'count' is permitted.")
        elif op == "$group":
            if (
                not isinstance(spec, dict)
                or set(spec.keys()) != {"_id", "count"}
                or type(spec["_id"]) is not str
                or not spec["_id"].startswith("$")
                or not IDENT_RE.fullmatch(spec["_id"][1:])
                or spec["count"] != {"$sum": 1}
            ):
                raise MongoPolicyError("Only fixed single-field group_count $group stage is allowed.")


def compile_mongo_read(
    request_or_raw: bytes | str | Mapping[str, Any],
    *,
    lease: CredentialLease,
    snapshot: MongoSchemaSnapshot,
    policy: MongoEffectivePolicy,
) -> MongoReadPlan:
    """Compile a strict typed MongoDB request into a bound MongoReadPlan."""
    if lease.dialect != "mongodb":
        raise MongoPolicyError("Credential lease dialect must be mongodb.")
    if lease.source_schema != snapshot.database:
        raise MongoPolicyError("Credential lease database does not match schema snapshot.")

    request = (
        decode_mongo_request(request_or_raw)
        if isinstance(request_or_raw, (bytes, str))
        else decode_mongo_request(canonical_json(request_or_raw))
    )
    norm_ast, col_schema, applicable_rules, consumed_visible = _validate_and_normalize_ast(
        request, snapshot, policy
    )
    pipeline, out_cols, out_types = _build_pipeline(
        norm_ast, col_schema, applicable_rules, consumed_visible
    )
    verify_pipeline_grammar(pipeline)

    ast_digest = canonical_digest(norm_ast)
    schema_digest = snapshot.digest()
    policy_digest = policy.digest()
    lease_fp = lease.fingerprint()
    pipeline_digest = canonical_digest(pipeline)
    plan_hash = _make_mongo_plan_hash(
        database_id=lease.database_id,
        source_schema=snapshot.database,
        collection=norm_ast["collection"],
        operation=norm_ast["operation"],
        compiler_version=COMPILER_VERSION,
        ast_digest=ast_digest,
        schema_digest=schema_digest,
        policy_digest=policy_digest,
        lease_fingerprint=lease_fp,
        pipeline_digest=pipeline_digest,
    )
    return MongoReadPlan(
        database_id=lease.database_id,
        dialect="mongodb",
        source_schema=snapshot.database,
        collection=norm_ast["collection"],
        operation=norm_ast["operation"],
        compiler_version=COMPILER_VERSION,
        request_ast=norm_ast,
        ast_digest=ast_digest,
        schema_digest=schema_digest,
        policy_digest=policy_digest,
        lease_fingerprint=lease_fp,
        pipeline=tuple(pipeline),
        pipeline_digest=pipeline_digest,
        plan_hash=plan_hash,
        output_columns=out_cols,
        output_types=out_types,
        field_types=dict(col_schema.fields),
    )


def verify_mongo_plan_binding(
    plan: MongoReadPlan,
    *,
    lease: CredentialLease,
    snapshot: MongoSchemaSnapshot,
    policy: MongoEffectivePolicy,
) -> MongoReadPlan:
    """Recompile from AST + current policy/snapshot/lease and verify canonical pipeline bytes."""
    if not isinstance(plan, MongoReadPlan) or plan.dialect != "mongodb":
        raise MongoPolicyError("Invalid MongoDB plan object.")
    if plan.compiler_version != COMPILER_VERSION:
        raise MongoPolicyError("Stale MongoDB compiler version.")
    if plan.database_id != lease.database_id:
        raise MongoPolicyError("MongoDB plan database_id does not match active lease.")
    if plan.source_schema != lease.source_schema or plan.source_schema != snapshot.database:
        raise MongoPolicyError("MongoDB plan database does not match active source.")
    if plan.lease_fingerprint != lease.fingerprint():
        raise MongoPolicyError("MongoDB plan is not bound to the active credential lease.")

    verify_pipeline_grammar(plan.pipeline)
    recompiled = compile_mongo_read(
        plan.request_ast, lease=lease, snapshot=snapshot, policy=policy
    )
    if recompiled.schema_digest != plan.schema_digest:
        raise MongoPolicyError("MongoDB schema snapshot digest is stale.")
    if recompiled.policy_digest != plan.policy_digest:
        raise MongoPolicyError("MongoDB effective policy digest is stale.")
    if recompiled.ast_digest != plan.ast_digest:
        raise MongoPolicyError("MongoDB request AST digest mismatch.")
    if canonical_json(list(recompiled.pipeline)) != canonical_json(list(plan.pipeline)):
        raise MongoPolicyError("MongoDB compiled pipeline bytes do not match current authorization.")
    if recompiled.pipeline_digest != plan.pipeline_digest or recompiled.plan_hash != plan.plan_hash:
        raise MongoPolicyError("MongoDB plan hash mismatch.")
    return recompiled
