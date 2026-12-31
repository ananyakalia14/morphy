"""Synthetic tests for the isolated, non-dispatched federation envelope."""
from copy import deepcopy
from dataclasses import replace
import json
import os
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.engine.federation.envelope import (
    EnvelopeBinding, InvalidFederationEnvelope, JOB_KIND, KEY_VERSION,
    MAX_CIPHERTEXT, _key, parse_snapshot, seal_snapshot, unseal_snapshot,
)

MASTER = bytes(range(32))


@pytest.fixture
def wire():
    org, actor, left, right = (str(uuid4()) for _ in range(4))

    def source(role, ident, dialect, schema, char):
        return dict(role=role, database_id=ident, dialect=dialect, schema=schema,
                    policy_digest=char * 64, schema_digest="b" * 64,
                    credential_fingerprint="c" * 64, compiler_version="plan-v2",
                    compiled_plan_hash="d" * 64, grant_revision=1)

    return {
        "version": 2, "kind": JOB_KIND, "org_id": org, "actor_id": actor,
        "plan": {
            "version": 1,
            "left": {"database_id": left, "table": "orders"},
            "right": {"database_id": right, "table": "customers"},
            "join": {"left_column": "customer_id", "right_column": "id", "key_type": "int64"},
            "output": [{"side": "left", "column": "amount", "alias": "amount"}],
            "limits": {"input_rows_per_source": 10, "input_bytes_total": 10000,
                       "output_rows": 10, "output_bytes": 10000, "timeout_seconds": 5},
        },
        "sources": [source("left", left, "postgres", "public", "a"),
                    source("right", right, "sqlite", None, "e")],
    }


def binding(wire):
    source_ids = tuple(s["database_id"] for s in wire["sources"])
    return EnvelopeBinding(str(uuid4()), wire["org_id"], wire["actor_id"],
                           JOB_KIND, source_ids[0], source_ids)


def test_roundtrip_random_nonce_and_ordered_digests(wire):
    snapshot = parse_snapshot(wire)
    bind = binding(wire)
    first = seal_snapshot(MASTER, bind, snapshot)
    second = seal_snapshot(MASTER, bind, snapshot)
    assert first != second
    assert unseal_snapshot(MASTER, bind, first, key_version=KEY_VERSION) == snapshot
    assert unseal_snapshot(MASTER, bind, second, key_version=KEY_VERSION).to_wire() == wire
    assert len({snapshot.snapshot_digest(), snapshot.policy_vector_digest(),
                snapshot.schema_vector_digest()}) == 3
    changed = deepcopy(wire)
    changed["sources"][1]["grant_revision"] = 2
    newer = parse_snapshot(changed)
    assert newer.snapshot_digest() != snapshot.snapshot_digest()
    assert newer.policy_vector_digest() != snapshot.policy_vector_digest()
    assert newer.schema_vector_digest() == snapshot.schema_vector_digest()
    changed = deepcopy(wire)
    changed["sources"][1]["credential_fingerprint"] = "f" * 64
    assert parse_snapshot(changed).snapshot_digest() != snapshot.snapshot_digest()


@pytest.mark.parametrize("field", ["job_id", "org_id", "actor_id"])
def test_aad_rejects_cross_job_actor_org(wire, field):
    bind = binding(wire)
    encrypted = seal_snapshot(MASTER, bind, parse_snapshot(wire))
    with pytest.raises(InvalidFederationEnvelope, match="^Invalid federation job envelope.$"):
        unseal_snapshot(MASTER, replace(bind, **{field: str(uuid4())}), encrypted,
                        key_version=KEY_VERSION)


def test_aad_rejects_source_order_and_primary_and_unknown_kind(wire):
    bind = binding(wire)
    encrypted = seal_snapshot(MASTER, bind, parse_snapshot(wire))
    left, right = bind.source_ids
    for invalid in [
        replace(bind, primary_source_id=right, source_ids=(right, left)),
        replace(bind, primary_source_id=right),
        replace(bind, kind="mongo_read_v1"),
        replace(bind, kind="sql_v1"),
        replace(bind, source_ids=(left, left)),
    ]:
        with pytest.raises(InvalidFederationEnvelope):
            unseal_snapshot(MASTER, invalid, encrypted, key_version=KEY_VERSION)


def test_tamper_wrong_key_legacy_version_and_size(wire):
    bind = binding(wire)
    ciphertext = seal_snapshot(MASTER, bind, parse_snapshot(wire))
    altered = ciphertext[:-1] + bytes([ciphertext[-1] ^ 1])
    for content in (altered, b"", ciphertext[:28], b"x" * (MAX_CIPHERTEXT + 1)):
        with pytest.raises(InvalidFederationEnvelope):
            unseal_snapshot(MASTER, bind, content, key_version=KEY_VERSION)
    with pytest.raises(InvalidFederationEnvelope):
        unseal_snapshot(b"x" * 32, bind, ciphertext, key_version=KEY_VERSION)
    with pytest.raises(InvalidFederationEnvelope):
        unseal_snapshot(MASTER, bind, ciphertext, key_version="job-aesgcm-v1")
    with pytest.raises(InvalidFederationEnvelope):
        seal_snapshot(b"short", bind, parse_snapshot(wire))


@pytest.mark.parametrize("mutator", [
    lambda w: w.update(version=True),
    lambda w: w.update(kind="sql_v1"),
    lambda w: w.update(kind="mongo_read_v1"),
    lambda w: w.update(org_id=w["org_id"].upper()),
    lambda w: w.update(actor_id="00000000-0000-0000-0000-000000000000"),
    lambda w: w.update(credential="postgres://secret@host/db"),
    lambda w: w["sources"][0].update(uri="postgres://secret@host/db"),
    lambda w: w["sources"][0].update(role="right"),
    lambda w: w["sources"][0].update(dialect="mongodb"),
    lambda w: w["sources"][0].update(schema="bad.schema"),
    lambda w: w["sources"][1].update(schema="public"),
    lambda w: w["sources"][1].update(grant_revision=True),
    lambda w: w["sources"][1].update(grant_revision=0),
    lambda w: w["sources"][1].update(grant_revision=2**63),
    lambda w: w["sources"][1].update(compiler_version="unreviewed"),
    lambda w: w["sources"][1].update(policy_digest="secret"),
    lambda w: w["sources"][1].update(database_id=str(uuid4())),
    lambda w: w["sources"].reverse(),
    lambda w: w["plan"]["limits"].update(input_rows_per_source=1000),
])
def test_strict_structure_rejects_mutations(wire, mutator):
    mutator(wire)
    with pytest.raises(InvalidFederationEnvelope, match="^Invalid federation job envelope.$"):
        parse_snapshot(wire)


def test_authenticated_noncanonical_duplicate_and_unknown_keys_rejected(wire):
    bind = binding(wire)
    raw = json.dumps(wire, sort_keys=True, separators=(",", ":")).encode("ascii")
    for malformed in (
        b'{"version":2,' + raw[1:],
        b" " + raw,
        raw.replace(b'"kind":"federation_v1"', b'"kind":"mongo_read_v1"'),
        raw.replace(b'"schema":"public"', b'"schema":"public","schema":"private"'),
        b"[" * 2000 + b"]" * 2000,
        b'{"invalid":NaN}',
    ):
        nonce = os.urandom(12)
        ciphertext = nonce + AESGCM(_key(MASTER)).encrypt(nonce, malformed, bind.aad())
        with pytest.raises(InvalidFederationEnvelope):
            unseal_snapshot(MASTER, bind, ciphertext, key_version=KEY_VERSION)


def test_binding_and_snapshot_must_match_before_seal(wire):
    snap = parse_snapshot(wire)
    bind = binding(wire)
    with pytest.raises(InvalidFederationEnvelope):
        seal_snapshot(MASTER, replace(bind, org_id=str(uuid4())), snap)
    with pytest.raises(InvalidFederationEnvelope):
        seal_snapshot(MASTER, bind, wire)
    with pytest.raises(InvalidFederationEnvelope):
        seal_snapshot(MASTER, bind, replace(snap, actor_id=str(uuid4())))
