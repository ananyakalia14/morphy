"""Request-local literal tokenization. Not an identifier or result masking policy."""
from dataclasses import dataclass, field
import re
from secrets import token_hex

from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from .privacy_egress import inspect_text, _normalized

PREFIX = "morphy_mask_"
_DIGITS = str.maketrans("0123456789abcdef", "abcdefghijklmnop")


class MaskingError(ValueError):
    def __init__(self):
        super().__init__("Sensitive filter cannot be represented safely; narrow the question.")


def _pattern(value):
    return re.compile(r"(?<!\w)" + re.escape(value) + r"(?!\w)")


def _contains(text, value):
    return _normalized(value).casefold() in _normalized(text).casefold()


def _contains_metadata(text,value):
    # Generated schema aliases can contain incidental hash substrings. Treat
    # underscores as separators while never relying on this for user questions.
    return bool(re.search(r"(?<![^\W_])"+re.escape(_normalized(value).casefold())+r"(?![^\W_])",
                          _normalized(text).casefold()))


def _without_tokens(text,tokens):
    # Only erase exact tokens issued locally for this request from the scan.
    for token in tokens:
        text=text.replace(token," ")
    return text


@dataclass(frozen=True)
class LiteralMask:
    question: str = field(repr=False)
    mapping: tuple[tuple[str, str], ...] = field(repr=False)
    sensitive_values: tuple[str, ...] = field(repr=False)

    @property
    def count(self):
        return len(self.mapping)

    def verify_messages(self, messages):
        for message in messages:
            content = message["content"]
            scan=_contains if message["role"]=="user" else _contains_metadata
            if any(scan(_without_tokens(content,(t for t,_ in self.mapping)), v) for v in self.sensitive_values):
                raise MaskingError()
            if inspect_text(content):
                raise MaskingError()

    def validate_candidate(self, sql):
        if (not isinstance(sql, str) or sql.casefold().count(PREFIX) != self.count
            or any(_contains_metadata(_without_tokens(sql,(t for t,_ in self.mapping)), v) for v in self.sensitive_values)):
            raise MaskingError()

    def restore(self, sql):
        """Restore only exact token literals in column = literal WHERE predicates.

        Tokens used in projections, identifiers, expressions, joins, OR/NOT,
        LIKE, comments, partial values or foreign request tokens are rejected.
        AST escaping, not text interpolation, preserves quotes in original data.
        Restored SQL must still undergo the normal policy compiler.
        """
        try:
            self.validate_candidate(sql)
            statements = parse(sql, read="postgres")
            if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
                raise MaskingError()
            tree = statements[0]
            values = dict(self.mapping)
            seen = set()
            for literal in tree.find_all(exp.Literal):
                if not literal.is_string:
                    continue
                if PREFIX not in literal.this.casefold():
                    if any(_contains(literal.this,v) for v in self.sensitive_values):
                        raise MaskingError()
                    continue
                token = literal.this
                if token not in values or token in seen:
                    raise MaskingError()
                predicate = literal.parent
                if not isinstance(predicate, exp.EQ) or predicate.expression is not literal or not isinstance(predicate.this, exp.Column):
                    raise MaskingError()
                parent = predicate.parent
                while isinstance(parent, (exp.And, exp.Paren)):
                    parent = parent.parent
                if (not isinstance(parent, exp.Where) or not isinstance(tree,exp.Select)
                    or parent.parent is not tree):
                    raise MaskingError()
                literal.replace(exp.Literal.string(values[token]))
                seen.add(token)
            restored = tree.sql(dialect="postgres")
            if seen != set(values) or PREFIX in restored.casefold():
                raise MaskingError()
            return restored
        except (SqlglotError, TypeError, KeyError):
            raise MaskingError() from None


def mask_question(question, sensitive_values):
    """Only exact case-sensitive classified strings, with word boundaries.

    A Unicode/case variant is rejected rather than substituted using a changed
    spelling. Secret-like material is always blocked, not tokenized.
    """
    if not isinstance(question, str) or not 0 < len(question) <= 2000:
        raise MaskingError()
    if PREFIX in _normalized(question).casefold() or "secret" in inspect_text(question):
        raise MaskingError()
    values = tuple(sensitive_values)
    if len(values) > 100 or any(
        not isinstance(v, str) or not 2 <= len(v) <= 256
        or not v.strip() or v != v.strip()
        or any(ord(c) < 32 for c in v) or PREFIX in v.casefold()
        or "secret" in inspect_text(v) for v in values
    ):
        raise MaskingError()
    values = tuple(sorted(set(values), key=lambda v: (-len(v), v)))
    if not values:
        return LiteralMask(question, (), ())
    # Single pass, so replacement tokens cannot be interpreted as input values.
    pattern = re.compile("|".join("(?:" + _pattern(v).pattern + ")" for v in values))
    tokens = {}
    def replace(match):
        value = match.group()
        if value not in tokens:
            tokens[value] = PREFIX + token_hex(16).translate(_DIGITS)
        return tokens[value]
    masked = pattern.sub(replace, question)
    if any(_contains(_without_tokens(masked,tokens.values()), v) for v in values) or inspect_text(masked):
        raise MaskingError()
    return LiteralMask(masked, tuple((token, value) for value, token in tokens.items()), values)
