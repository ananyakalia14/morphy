"""Sealed federation-v1 envelope foundation. No authorization, DB, or dispatch.

The approved snapshot is server-owned. This module binds typed source metadata
and the logical plan to the allocated job UUID with a new key purpose and AAD.
The caller MUST reauthorize, compare persisted metadata, and atomically consume
approval before enqueue. Legacy SQL v1 uses its existing independent codec.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .plan import FederationPlan, parse_plan

KEY_VERSION = "job-aesgcm-v2"
JOB_KIND = "federation_v1"
MAX_CIPHERTEXT = 131072
_NONCE_BYTES = 12
_TAG_BYTES = 16


class InvalidFederationEnvelope(ValueError):
    """Opaque error: no input, key, digest, or decrypted payload is exposed."""


def _reject():
    raise InvalidFederationEnvelope("Invalid federation job envelope.") from None


def _shape(obj, names):
    if type(obj) is not dict or set(obj) != set(names.split()):
        _reject()


def _uuid(value):
    if type(value) is not str or len(value) != 36:
        _reject()
    parsed = UUID(value)
    if parsed.int == 0 or str(parsed) != value:
        _reject()
    return value


def _hash(value):
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value):
        _reject()
    return value


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def _digest(domain, value):
    return hashlib.sha256(_canonical([domain, value])).hexdigest()


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    role: str
    database_id: str
    dialect: str
    schema: str | None
    policy_digest: str
    schema_digest: str
    credential_fingerprint: str
    compiler_version: str
    compiled_plan_hash: str
    grant_revision: int

    def to_wire(self):
        return {name: getattr(self, name) for name in (
            "role", "database_id", "dialect", "schema", "policy_digest",
            "schema_digest", "credential_fingerprint", "compiler_version",
            "compiled_plan_hash", "grant_revision"
        )}


def _source(value, role):
    _shape(value, "role database_id dialect schema policy_digest schema_digest "
                  "credential_fingerprint compiler_version compiled_plan_hash grant_revision")
    if value["role"] != role or type(value["role"]) is not str:
        _reject()
    if value["dialect"] not in ("postgres", "sqlite") or type(value["dialect"]) is not str:
        _reject()
    schema = value["schema"]
    if value["dialect"] == "postgres":
        if type(schema) is not str or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", schema):
            _reject()
    elif schema is not None:
        _reject()
    if value["compiler_version"] != "plan-v2" or type(value["compiler_version"]) is not str:
        _reject()
    grant = value["grant_revision"]
    if type(grant) is not int or not 1 <= grant <= 2**63 - 1:
        _reject()
    return SourceSnapshot(role, _uuid(value["database_id"]), value["dialect"], schema,
                          _hash(value["policy_digest"]), _hash(value["schema_digest"]),
                          _hash(value["credential_fingerprint"]), "plan-v2",
                          _hash(value["compiled_plan_hash"]), grant)


@dataclass(frozen=True, slots=True)
class FederationSnapshot:
    org_id: str
    actor_id: str
    plan: FederationPlan
    sources: tuple[SourceSnapshot, SourceSnapshot]

    def to_wire(self):
        return {"version": 2, "kind": JOB_KIND, "org_id": self.org_id,
                "actor_id": self.actor_id, "plan": self.plan.to_wire(),
                "sources": [s.to_wire() for s in self.sources]}

    def snapshot_digest(self):
        validated = parse_snapshot(self.to_wire())
        return _digest("morphy-federation-approved-snapshot-v1", validated.to_wire())

    def policy_vector_digest(self):
        validated = parse_snapshot(self.to_wire())
        return _digest("morphy-federation-policy-vector-v1",
                       [[s.role, s.database_id, s.policy_digest, s.grant_revision]
                        for s in validated.sources])

    def schema_vector_digest(self):
        validated = parse_snapshot(self.to_wire())
        return _digest("morphy-federation-schema-vector-v1",
                       [[s.role, s.database_id, s.dialect, s.schema, s.schema_digest]
                        for s in validated.sources])


def parse_snapshot(value: object) -> FederationSnapshot:
    """Validate structure only. A valid snapshot is not an approval."""
    try:
        _shape(value, "version kind org_id actor_id plan sources")
        if type(value["version"]) is not int or value["version"] != 2:
            _reject()
        if type(value["kind"]) is not str or value["kind"] != JOB_KIND:
            _reject()
        org_id, actor_id = _uuid(value["org_id"]), _uuid(value["actor_id"])
        plan = parse_plan(value["plan"])
        raw = value["sources"]
        if type(raw) is not list or len(raw) != 2:
            _reject()
        left, right = _source(raw[0], "left"), _source(raw[1], "right")
        if (left.database_id, right.database_id) != (plan.left.database_id, plan.right.database_id):
            _reject()
        return FederationSnapshot(org_id, actor_id, plan, (left, right))
    except (ValueError, TypeError, KeyError, RecursionError):
        _reject()


@dataclass(frozen=True, slots=True)
class EnvelopeBinding:
    job_id: str
    org_id: str
    actor_id: str
    kind: str
    primary_source_id: str
    source_ids: tuple[str, str]

    def aad(self):
        try:
            if type(self.kind) is not str or self.kind != JOB_KIND:
                _reject()
            if type(self.source_ids) is not tuple or len(self.source_ids) != 2:
                _reject()
            left, right = (_uuid(v) for v in self.source_ids)
            if left == right or _uuid(self.primary_source_id) != left:
                _reject()
            return _canonical(["morphy-job-envelope-v2", KEY_VERSION, _uuid(self.job_id),
                               _uuid(self.org_id), _uuid(self.actor_id), self.kind, left,
                               [left, right]])
        except (ValueError, TypeError):
            _reject()


def _key(master):
    if type(master) is not bytes or len(master) != 32:
        _reject()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"morphy/jobs/v2/federation-envelope").derive(master)


def _matches(binding, snapshot):
    if (snapshot.org_id != binding.org_id or snapshot.actor_id != binding.actor_id
            or tuple(s.database_id for s in snapshot.sources) != binding.source_ids):
        _reject()


def _pairs(items):
    obj = {}
    for key, value in items:
        if key in obj:
            _reject()
        obj[key] = value
    return obj


def _decode(raw):
    try:
        obj = json.loads(raw.decode("ascii"), object_pairs_hook=_pairs,
                         parse_constant=lambda _: _reject())
        # The authenticated server writer emits one canonical encoding only.
        if _canonical(obj) != raw:
            _reject()
        return parse_snapshot(obj)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _reject()


def seal_snapshot(master: bytes, binding: EnvelopeBinding, snapshot: FederationSnapshot) -> bytes:
    """Seals a validated snapshot; the caller must already have authorized it."""
    if type(binding) is not EnvelopeBinding or type(snapshot) is not FederationSnapshot:
        _reject()
    try:
        aad = binding.aad()
        snapshot = parse_snapshot(snapshot.to_wire())
        _matches(binding, snapshot)
        raw = _canonical(snapshot.to_wire())
        if len(raw) + _NONCE_BYTES + _TAG_BYTES > MAX_CIPHERTEXT:
            _reject()
        nonce = os.urandom(_NONCE_BYTES)
        return nonce + AESGCM(_key(master)).encrypt(nonce, raw, aad)
    except (ValueError, TypeError, AttributeError, RecursionError):
        _reject()


def unseal_snapshot(master: bytes, binding: EnvelopeBinding, ciphertext: bytes,
                    *, key_version: str) -> FederationSnapshot:
    """Authenticate v2 before parsing; never fall back to legacy SQL codecs."""
    if type(binding) is not EnvelopeBinding or key_version != KEY_VERSION:
        _reject()
    if type(ciphertext) is not bytes or not 29 <= len(ciphertext) <= MAX_CIPHERTEXT:
        _reject()
    try:
        raw = AESGCM(_key(master)).decrypt(ciphertext[:_NONCE_BYTES],
                                           ciphertext[_NONCE_BYTES:], binding.aad())
        snapshot = _decode(raw)
        _matches(binding, snapshot)
        return snapshot
    except (InvalidTag, ValueError, TypeError):
        _reject()
