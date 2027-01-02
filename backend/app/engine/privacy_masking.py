"""Offline result transformation prototype. This module grants no release.

The server must never construct this policy from agent input. It is not wired to
the live preview, MCP, provider dispatch, or the receipt persistence path.
"""
from collections import Counter
from dataclasses import dataclass,field
import hashlib
import hmac
import json
import secrets

from .export_codec import decode_result
from .privacy_assessment import PrivacyAssessment
from .privacy_egress import inspect_text

VERSION="local-result-masking-v1"
MASK="[MASKED]"
MINIMUM_GROUP=5
MAX_SELECTED=32
MAX_TOKEN_BYTES=1024
MASKABLE=frozenset({"NONE","PII","FINANCIAL","HEALTHCARE","GOVERNMENT_ID","CONFIDENTIAL_ORG"})


@dataclass(frozen=True)
class MaskingPolicy:
    mask_positions:tuple[int,...]=()
    token_positions:tuple[int,...]=()
    permit_row_cardinality:bool=False
    permit_within_projection_linkability:bool=False
    minimum_group_size:int=MINIMUM_GROUP


@dataclass(frozen=True)
class MaskedProjection:
    # No raw source digest, field labels, key, or token lookup table.
    body:bytes=field(repr=False)
    sha256:str
    policy_version:str=VERSION


def _encode(value):
    body=json.dumps(value,ensure_ascii=True,allow_nan=False,sort_keys=True,
                    separators=(",",":")).encode("utf-8")
    return MaskedProjection(body,hashlib.sha256(body).hexdigest())


def _withheld():
    # Constant body for every denial of a well-formed artifact.
    return _encode({"status":"withheld","columns":[],"rows":[]})


def _valid_positions(positions,count):
    return (type(positions) is tuple and len(positions)<=MAX_SELECTED
            and all(type(i) is int and 0<=i<count for i in positions)
            and len(set(positions))==len(positions))


def _token(key,position,value):
    return "tok_"+hmac.new(key,position.to_bytes(4,"big")+value,hashlib.sha256).hexdigest()[:32]


def transform_result(payload,assessment,policy=None):
    """Transform authenticated result bytes only within a private local boundary.

    No policy or incomplete provenance produces a constant withheld projection.
    MASK does not inspect cell values and hides null/type/length differences.
    TOKENIZE is string-only, direct PII-only, and scoped to the projection and
    output ordinal. Joint token groups below the minimum cause full withholding.
    No original row ordering, labels, raw values, or stable tokens are emitted.
    A successful projection is NOT an authorization to transmit it.
    """
    if type(payload) is not bytes:
        return _withheld()
    columns,rows=decode_result(payload)
    if type(policy) is not MaskingPolicy or not isinstance(assessment,PrivacyAssessment):
        return _withheld()
    if (not assessment.complete or not assessment.simple_projection
        or len(assessment.columns)!=len(columns)
        or any(c.position!=i or c.unresolved for i,c in enumerate(assessment.columns))
        or policy.permit_row_cardinality is not True
        or type(policy.permit_within_projection_linkability) is not bool
        or type(policy.minimum_group_size) is not int
        or not MINIMUM_GROUP<=policy.minimum_group_size<=1000
        or len(rows)<policy.minimum_group_size):
        return _withheld()
    masks,tokens=policy.mask_positions,policy.token_positions
    if not (_valid_positions(masks,len(columns)) and _valid_positions(tokens,len(columns))):
        return _withheld()
    if (not masks and not tokens or len(masks)+len(tokens)>MAX_SELECTED
        or set(masks)&set(tokens) or tokens and not policy.permit_within_projection_linkability):
        return _withheld()
    for i in masks:
        if assessment.columns[i].category not in MASKABLE or assessment.columns[i].cardinality:
            return _withheld()
    for i in tokens:
        column=assessment.columns[i]
        if column.category!="PII" or not column.direct or column.cardinality:
            return _withheld()

    selected=tuple(sorted(masks+tokens))
    token_set=set(tokens)
    projected=[]
    # Fresh process-local random key on every transformation; not persisted,
    # exposed, derived from the raw result, or reused between output columns.
    key=secrets.token_bytes(32) if tokens else b""
    collision_check={}
    try:
        for row in rows:
            cells=[]
            for i in selected:
                if i not in token_set:
                    cells.append(MASK)
                    continue
                value=row[i]
                # Refuse null/non-string or suspected credentials, rather than
                # revealing their presence via a different token or marker.
                if type(value) is not str or not value or len(value)>MAX_TOKEN_BYTES:
                    return _withheld()
                raw=value.encode("utf-8")
                if len(raw)>MAX_TOKEN_BYTES or "secret" in inspect_text(value):
                    return _withheld()
                token=_token(key,i,raw)
                identity=(i,token)
                if identity in collision_check and collision_check[identity]!=raw:
                    return _withheld()
                collision_check[identity]=raw
                cells.append(token)
            projected.append(tuple(cells))
    except (UnicodeError,ValueError,TypeError):
        return _withheld()
    # Joint equivalence classes, not independent per-column frequencies.
    # Mask-only projections have exactly one equivalence class.
    counts=Counter(projected)
    if min(counts.values())<policy.minimum_group_size:
        return _withheld()
    # Sorted pseudorandom token values, not original row ordering.
    projected.sort()
    return _encode({"status":"masked_local",
                    "columns":[f"field_{i+1}" for i in range(len(selected))],
                    "rows":projected,"row_count":len(projected)})
