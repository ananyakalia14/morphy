"""Build the model context exclusively from the caller's effective schema."""

from hashlib import blake2s
import json
import re

from sqlglot import exp, parse, transpile
from sqlglot.optimizer.qualify import qualify
from sqlglot.errors import SqlglotError

from .security import compile_query, physical_tables
from sqlglot.optimizer.scope import traverse_scope
from .retrieval import retrieve_context, select_context
from .model_provider import DisabledProvider, ModelProvider, ProviderUnavailable, create_provider
from .csv_queries import numeric_candidates, validate_numeric_operations

VOCABULARY = {
    "customer": "customer",
    "client": "customer",
    "cust": "customer",
    "order": "order",
    "sale": "sale",
    "payment": "payment",
    "product": "product",
    "revenue": "income",
    "rev": "income",
    "amount": "amount",
    "price": "price",
    "total": "total",
    "id": "id",
    "name": "name",
    "date": "date",
    "created": "created",
    "region": "region",
    "status": "status",
    "employee": "employee",
    "patient": "individual",
    "dob": "birth_date",
    "salary": "compensation",
    "wage": "compensation",
    "pay": "compensation",
    "earning": "compensation",
    "quantity": "quantity",
    "qty": "quantity",
    "age": "age",
    "cost": "cost",
    "expense": "cost",
    "city": "city",
    "department": "group",
    "score": "score",
}


def words(value):
    return [word.removesuffix("s") for word in re.findall("[a-z]+", value.lower())]


def alias(name, namespace, fallback):
    terms = [VOCABULARY[w] for w in words(name) if w in VOCABULARY]
    suffix = blake2s((namespace + "/" + name).encode(), digest_size=5).hexdigest()
    return "_".join(terms or [fallback]) + "_" + suffix


class Glossary:
    def __init__(self, tables, edges):
        self.tables = {t: alias(t, "table", "entity") for t in tables}
        self.columns = {
            t: {c: alias(c, t, "field") for c in cols} for t, cols in tables.items()
        }
        self.schema = {
            self.tables[t]: {self.columns[t][c]: typ for c, typ in cols.items()}
            for t, cols in tables.items()
        }
        self.joins = [
            [self.tables[a], self.columns[a][ac], self.tables[b], self.columns[b][bc]]
            for a, ac, b, bc in edges
            if ac in self.columns.get(a, {}) and bc in self.columns.get(b, {})
        ]

    def restore(self, candidate):
        statements = parse(candidate, read="postgres")
        if len(statements) != 1 or not isinstance(
            statements[0], (exp.Select, exp.SetOperation)
        ):
            raise ValueError("Expected one read query")
        tree = qualify(statements[0], dialect="postgres", schema=self.schema)
        names = {masked: original for original, masked in self.tables.items()}
        physical = physical_tables(tree)
        restored_columns = set()
        # Resolve columns before renaming tables so each nested alias has its
        # own scope. CTE output names retain their projected aliases.
        for scope in traverse_scope(tree):
            for column in scope.columns:
                if id(column) in restored_columns:
                    continue
                if not column.table:
                    continue
                owner = scope
                while owner is not None and column.table not in owner.sources:
                    owner = owner.parent
                source = owner.sources.get(column.table) if owner else None
                if isinstance(source, exp.Table):
                    original_table = names.get(source.name)
                    if not original_table:
                        raise ValueError("Unknown table alias")
                    columns = {v: k for k, v in self.columns[original_table].items()}
                    original_column = columns.get(column.name)
                    if not original_column:
                        raise ValueError("Unknown column alias")
                    column.set("this", exp.to_identifier(original_column, quoted=True))
                    restored_columns.add(id(column))
        for table in physical:
            original = names.get(table.name)
            if not original or table.db or table.catalog:
                raise ValueError("Unknown table alias")
            table.set("this", exp.to_identifier(original, quoted=True))
        return tree.sql(dialect="postgres")


async def draft(
    config, question, reflected, policy, edges, validate_plan=None, *,
    result_dialect="postgres", source_schema=None, database_id=None, org_id=None, provider: ModelProvider | None = None,
):
    provider = provider if provider is not None else create_provider(config)
    if isinstance(provider, DisabledProvider):
        raise ProviderUnavailable("Local model generation is disabled.")
    context, context_edges = await retrieve_context(
        question, reflected, policy, edges, database_id=database_id, org_id=org_id
    )
    if not context:
        raise ValueError("No relevant permitted schema; narrow the question")
    glossary = Glossary(context, context_edges)
    guide_data = {"tables": glossary.schema, "foreign_keys": glossary.joins}
    csv_rules = ""
    measures = set()
    if result_dialect == "sqlite":
        measures = numeric_candidates(context.get("records", {}))
        guide_data["numeric_candidates"] = sorted(
            glossary.columns["records"][column] for column in measures
        )
        csv_rules = (
            " The target is a CSV import, so physical columns store text. "
            "Use MORPHY_NUMBER(column) for numeric calculations, numeric comparisons and numeric ordering. "
            "It returns NULL for blanks and invalid numbers. Exclude NULLs when ranking. "
            "Keep labels and identifiers as text."
        )
    guide = json.dumps(guide_data)
    if len(guide) > 32000:
        raise ValueError("Please narrow the question")
    messages = [
        {
            "role": "system",
            "content": "Return JSON with one sql string containing a PostgreSQL read query. Use the exact identifiers listed here. Use authorized joins and aggregates. Select only columns needed to answer the question. Give result columns readable aliases. Non-recursive CTEs, nested queries and UNION are supported. No writes, locks or recursive CTEs."
            + csv_rules + " Schema: " + guide,
        },
        {"role": "user", "content": question},
    ]
    for attempt in range(1, 4):
        answer = await provider.complete(messages)
        try:
            candidate = json.loads(answer)["sql"]
            if not isinstance(candidate, str) or len(candidate) > 12000:
                raise ValueError("Invalid query length")
            sql = glossary.restore(candidate)
            if result_dialect != "postgres":
                sql = transpile(sql, read="postgres", write=result_dialect)[0]
            if result_dialect == "sqlite":
                validate_numeric_operations(sql, {column.lower() for column in measures})
            compiled = compile_query(
                sql, reflected, policy, dialect=result_dialect, source_schema=source_schema
            )
            if validate_plan:
                await validate_plan(compiled)
            return {
                "sql": sql,
                "provider": provider.name,
                "requires_execution": True,
                "attempts": attempt,
            }
        except PermissionError:
            raise
        except (KeyError, ValueError, SqlglotError) as error:
            if attempt == 3:
                raise
            diagnostic = (
                str(error)
                if str(error).startswith("PostgreSQL validation: ")
                else type(error).__name__
            )
            messages.extend(
                [
                    {"role": "assistant", "content": answer[:12000]},
                    {
                        "role": "user",
                        "content": "Correct the SQL. Validator category: "
                        + diagnostic
                        + ". Check the listed table/column identifiers, aliases, aggregate grouping, SELECT syntax and permitted functions."
                        + csv_rules,
                    },
                ]
            )
