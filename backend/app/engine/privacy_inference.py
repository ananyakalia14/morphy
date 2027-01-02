"""Conservative static shape screen for the local masking prototype.

Not a cross-query privacy guarantee: even the accepted shape can leak
cardinality and frequency, and must never authorize external dispatch.
"""
from sqlglot import exp,parse
from sqlglot.errors import SqlglotError

MAX_SQL_BYTES=65536


def _only(node,allowed):
    return not any(value for key,value in node.args.items() if key not in allowed)


def _source(select):
    if not isinstance(select,exp.Select):
        return None
    fr=select.args.get("from_")
    if isinstance(fr,exp.From) and _only(fr,{"this"}):
        return fr.this
    return None


def _identifier(node):
    return isinstance(node,exp.Identifier) and bool(node.name) and _only(node,{"this","quoted"})


def _alias(subquery):
    if not isinstance(subquery,exp.Subquery) or not _only(subquery,{"this","alias"}):
        return None
    alias=subquery.args.get("alias")
    if isinstance(alias,exp.TableAlias) and _only(alias,{"this"}) and _identifier(alias.this):
        return alias.this.name
    return None


def _column(node,qualifier=None):
    if not isinstance(node,exp.Column) or not _only(node,{"this","table"}) or not _identifier(node.this):
        return None
    table=node.args.get("table")
    if qualifier is None:
        return node.name if table is None else None
    return node.name if _identifier(table) and table.name==qualifier else None


def simple_governed_projection(compiled,dialect):
    """Recognize only the compiler's 3-level single-source direct SELECT shape.

    No user predicates, governed row predicates, joins, aggregates, distinct,
    CTEs, set operations, calculated expressions, user limit/offset or sorting.
    Unknown compiler shapes are denied; the outer compiler cap is exactly 1000.
    """
    try:
        if (dialect not in {"postgres","sqlite","mysql"} or not isinstance(compiled,str)
            or len(compiled.encode("utf-8"))>MAX_SQL_BYTES):
            return False
        statements=parse(compiled,read=dialect)
        if len(statements)!=1:
            return False
        outer=statements[0]
        if (not isinstance(outer,exp.Select) or not _only(outer,{"expressions","from_","limit"})
            or len(outer.expressions)!=1 or not isinstance(outer.expressions[0],exp.Star)
            or not _only(outer.expressions[0],set())):
            return False
        limit=outer.args.get("limit")
        if (not isinstance(limit,exp.Limit) or not _only(limit,{"expression"})
            or not isinstance(limit.expression,exp.Literal) or limit.expression.is_string
            or limit.expression.this!="1000"):
            return False
        wrapper=_source(outer)
        if _alias(wrapper)!="governed":
            return False
        inner=wrapper.this
        if not isinstance(inner,exp.Select) or not _only(inner,{"expressions","from_"}):
            return False
        source=_source(inner)
        alias=_alias(source)
        if alias is None:
            return False
        base=source.this
        if not isinstance(base,exp.Select) or not _only(base,{"expressions","from_"}):
            return False
        table=_source(base)
        if (not isinstance(table,exp.Table) or not _only(table,{"this","db"})
            or not _identifier(table.this) or not _identifier(table.args.get("db"))):
            return False
        if dialect in {"postgres","sqlite"} and table.db!=("public" if dialect=="postgres" else "main"):
            return False
        base_columns=[_column(c) for c in base.expressions]
        if not base_columns or None in base_columns or len({c.casefold() for c in base_columns})!=len(base_columns):
            return False
        inputs=[]
        aliases=[]
        for item in inner.expressions:
            if not isinstance(item,exp.Alias) or not _only(item,{"this","alias"}) or not _identifier(item.args.get("alias")):
                return False
            col=_column(item.this,alias)
            if col not in base_columns:
                return False
            inputs.append(col.casefold())
            aliases.append(item.alias.casefold())
        return bool(inputs and len(set(inputs))==len(inputs) and len(set(aliases))==len(aliases))
    except (SqlglotError,ValueError,TypeError,AttributeError,RecursionError):
        return False
