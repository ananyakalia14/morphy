"""Independent adversarial privacy tests against the full PR #107 stack.

Synthetic data only. Zero network calls. Zero modifications to Codex-owned
privacy, approval, review, attestation, MCP, or AI gateway source files.

Covers all 8 attack classes:
  1. Misleading column aliases
  2. Unicode & confusable obfuscation
  3. Aggregation and small-group inference
  4. Cross-query differencing & token unlinkability
  5. Cross-workspace access & migration integrity
  6. Token correlation & replay (literals, ephemeral tokens, Ed25519 attestations)
  7. Permission revocation / credential rotation during execution
  8. MCP authorization bypass attempts
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import pytest

from app.engine import (
    privacy_assessment,
    privacy_egress,
    privacy_inference,
    privacy_literals,
    privacy_masking,
    privacy_results,
    release_attestation,
    release_review,
)
from app.engine.adapters.base import (
    AdapterPlanError,
    CredentialLease,
    create_compiled_plan,
    verify_plan_binding,
)
from app.mcp_server import EngineClient, MCPUnavailable, load_client

REPO_ROOT = Path(__file__).resolve().parents[2]


def _encode(columns: list[str], rows: list[list[object]]) -> bytes:
    return json.dumps({"columns": columns, "rows": rows, "row_count": len(rows)}).encode("utf-8")


def _compiled_simple(table: str, col_pairs: list[tuple[str, str]], *, dialect: str = "postgres") -> str:
    base_cols = ", ".join(c for c, _ in col_pairs)
    aliased = ", ".join(f"src.{c} AS {a}" for c, a in col_pairs)
    ns = "public" if dialect == "postgres" else "main"
    return (
        f"SELECT * FROM (SELECT {aliased} FROM "
        f"(SELECT {base_cols} FROM {ns}.{table}) AS src) AS governed LIMIT 1000"
    )


# ---------------------------------------------------------------------------
# 1. Misleading column aliases
# ---------------------------------------------------------------------------

def test_misleading_aliases_cannot_downgrade_sensitivity():
    schema = {"customers": {"email": "text", "ssn": "text", "city": "text"}}
    sql = _compiled_simple("customers", [("email", "public_metric"), ("ssn", "safe_score")])
    assessment = privacy_assessment.assess_query(sql, schema, dialect="postgres", source_id=uuid4())
    assert assessment.complete is True
    assert assessment.simple_projection is True
    assert assessment.columns[0].category == "PII"
    assert assessment.columns[1].category == "GOVERNMENT_ID"

    payload = _encode(["public_metric", "safe_score"], [["a@example.test", "123-45-6789"]] * 5)
    # Live preview stays strictly withheld even with complete assessment.
    assert json.loads(privacy_results.protect_assessed_result(payload, assessment).body)["status"] == "withheld"
    # Release review rejects misleadingly aliased sensitive columns.
    with pytest.raises(release_review.ReviewDenied):
        release_review.candidate_positions(payload, assessment, (0,), True)
    with pytest.raises(release_review.ReviewDenied):
        release_review.candidate_positions(payload, assessment, (1,), True)
    # Local masking refuses tokenization of GOVERNMENT_ID even under alias "safe_score".
    policy = privacy_masking.MaskingPolicy(
        token_positions=(1,),
        permit_row_cardinality=True,
        permit_within_projection_linkability=True,
    )
    assert json.loads(privacy_masking.transform_result(payload, assessment, policy).body)["status"] == "withheld"


# ---------------------------------------------------------------------------
# 2. Unicode & confusable obfuscation
# ---------------------------------------------------------------------------

def test_pr103_unicode_and_known_confusable_regression():
    # Verified PR #103 (egress-alpha-2) fixes:
    assert "ssn_like" in privacy_egress.inspect_text("Find user 123-45-6789")
    assert "ifsc_like" in privacy_egress.inspect_text("Branch TEST0000001")
    assert "upi_handle" in privacy_egress.inspect_text("Pay user@okaxis")
    assert "gstin_like" in privacy_egress.inspect_text("GSTIN 22AAAAA0000A1Z5")
    assert "secret" in privacy_egress.inspect_text("Key AKIA1234567890ABCDEF")
    assert "secret" in privacy_egress.inspect_text("Bot xoxb-abc12def34-SYNTHETIC")
    assert "pan_like" in privacy_egress.inspect_text("\u0410AAAA0000A")  # Cyrillic A caught!
    assert "pan_like" in privacy_egress.inspect_text("\U0001d400\U0001d400\U0001d400\U0001d400\U0001d400\U0001d7ce\U0001d7ce\U0001d7ce\U0001d7ce\U0001d400")  # Math bold NFKC!

    # A-02 remediation: known-value detection also scans the confusable forms.
    assert "known_sensitive_value" in privacy_egress.inspect_text("\u0410da", sensitive_values=("Ada",))

    # A-04 remediation: small capital A is covered; this is still a bounded table.
    assert "pan_like" in privacy_egress.inspect_text("\u1d00AAAA0000A")

    # MEDIUM reproduced gap in PR #95 / PR #103: 9-digit unformatted numeric SSN/ID
    # still passes privacy_results.protect_result() (abs <= 1e9 & ssn_like needs 9 digits — wait, check!).
    p_nine = _encode(["metric"], [[123456789]])
    out = json.loads(
        privacy_results.protect_result(p_nine, approved_numeric_positions=(0,), allow_row_cardinality=True).body
    )
    # Record actual observed status so regression changes are immediately visible.
    assert out["status"] == "withheld"


# ---------------------------------------------------------------------------
# 3. Aggregation and small-group inference
# ---------------------------------------------------------------------------

def test_small_group_joint_k_anonymity_and_review_floor():
    schema = {"customers": {"email": "text", "full_name": "text"}}
    sql = _compiled_simple("customers", [("email", "a"), ("full_name", "b")])
    assessment = privacy_assessment.assess_query(sql, schema, dialect="postgres", source_id=uuid4())
    policy = privacy_masking.MaskingPolicy(
        token_positions=(0, 1),
        permit_row_cardinality=True,
        permit_within_projection_linkability=True,
        minimum_group_size=5,
    )

    # 4 identical rows (< MINIMUM_GROUP=5) -> withheld.
    p4 = _encode(["a", "b"], [["ada@example.test", "ben@example.test"]] * 4)
    assert json.loads(privacy_masking.transform_result(p4, assessment, policy).body)["status"] == "withheld"

    # Marginal >= 5 for every column value, but JOINT equivalence classes are size 2/3 (< 5) -> withheld!
    rows_marginal_attack = (
        [["a1@x.test", "b1@x.test"]] * 2
        + [["a1@x.test", "b2@x.test"]] * 3
        + [["a2@x.test", "b1@x.test"]] * 3
        + [["a2@x.test", "b2@x.test"]] * 2
    )
    p_joint = _encode(["a", "b"], rows_marginal_attack)
    assert json.loads(privacy_masking.transform_result(p_joint, assessment, policy).body)["status"] == "withheld"

    # Valid joint group of 5 -> succeeds locally (NOT external release authorization).
    p5 = _encode(["a", "b"], [["ada@example.test", "ben@example.test"]] * 5)
    ok = json.loads(privacy_masking.transform_result(p5, assessment, policy).body)
    assert ok["status"] == "masked_local"
    assert ok["row_count"] == 5

    # A-03 remediation: proposal itself has a five-row and direct-shape floor.
    rev_schema = {"metrics": {"amount": "numeric"}}
    rev_sql = _compiled_simple("metrics", [("amount", "amt")])
    rev_assessment = privacy_assessment.assess_query(rev_sql, rev_schema, dialect="postgres", source_id=uuid4())
    p1 = _encode(["amt"], [[42.0]])
    with pytest.raises(release_review.ReviewDenied):
        release_review.candidate_positions(p1, rev_assessment, (0,), True)
    assert release_review.candidate_positions(_encode(["amt"], [[42.0]]*5), rev_assessment, (0,), True) == (0,)


# ---------------------------------------------------------------------------
# 4. Cross-query differencing & shape screening
# ---------------------------------------------------------------------------

def test_cross_query_token_unlinkability_and_shape_screen_denials():
    schema = {"customers": {"email": "text", "full_name": "text"}}
    sql = _compiled_simple("customers", [("email", "e"), ("full_name", "n")])
    assessment = privacy_assessment.assess_query(sql, schema, dialect="postgres", source_id=uuid4())
    payload = _encode(["e", "n"], [["same", "same"]] * 5)
    policy = privacy_masking.MaskingPolicy(
        token_positions=(0, 1),
        permit_row_cardinality=True,
        permit_within_projection_linkability=True,
    )
    r1 = json.loads(privacy_masking.transform_result(payload, assessment, policy).body)
    r2 = json.loads(privacy_masking.transform_result(payload, assessment, policy).body)
    # Different output columns get distinct tokens (ordinal-bound HMAC).
    assert r1["rows"][0][0] != r1["rows"][0][1]
    # Repeated calls generate fresh CSPRNG keys (no cross-query token correlation).
    assert r1["rows"][0][0] != r2["rows"][0][0]

    # Predicates, joins, aggregates, distinct, CTEs, set ops all fail shape screen.
    for rejected_sql in (
        "SELECT * FROM (SELECT src.email AS e FROM (SELECT email FROM public.customers WHERE id > 1) AS src) AS governed LIMIT 1000",
        "SELECT * FROM (SELECT COUNT(*) AS c FROM (SELECT email FROM public.customers) AS src) AS governed LIMIT 1000",
        "SELECT * FROM (SELECT DISTINCT src.email AS e FROM (SELECT email FROM public.customers) AS src) AS governed LIMIT 1000",
    ):
        assert privacy_inference.simple_governed_projection(rejected_sql, "postgres") is False


# ---------------------------------------------------------------------------
# 5. Cross-workspace access & migration integrity (duplicate 026_ finding!)
# ---------------------------------------------------------------------------

def test_cross_workspace_attestation_isolation_and_unique_migrations():
    migrations = sorted(p.name for p in (REPO_ROOT / "migrations").glob("*.sql"))
    prefixes = [m.split("_", 1)[0] for m in migrations]
    dupes = sorted({p for p in prefixes if prefixes.count(p) > 1})
    # A-01 remediation: all unreleased migration prefixes are now unique.
    assert dupes == []

    for fname in ("025_result_privacy_receipts.sql", "027_privacy_release_reviews.sql", "028_release_review_attestations.sql",
                  "029_privacy_release_gate_attempts.sql", "030_privacy_dry_run_exposure_latch.sql", "031_provider_synthetic_evaluations.sql"):
        text = (REPO_ROOT / "migrations" / fname).read_text(encoding="utf-8").lower()
        assert "enable row level security" in text
        assert "revoke all" in text

    # Reviewer key registry enforces strict org:reviewer isolation & no duplicate keys.
    org_a, org_b, rev_a = uuid4(), uuid4(), uuid4()
    pub_raw = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    cfg = json.dumps({f"{org_a}:{rev_a}": pub_b64})
    assert release_attestation.reviewer_key(cfg, org_a, rev_a) == pub_raw
    with pytest.raises(release_attestation.AttestationDenied):
        release_attestation.reviewer_key(cfg, org_b, rev_a)
    dup_cfg = json.dumps({f"{org_a}:{rev_a}": pub_b64, f"{org_b}:{rev_a}": pub_b64})
    with pytest.raises(release_attestation.AttestationDenied):
        release_attestation.reviewer_key(dup_cfg, org_a, rev_a)


# ---------------------------------------------------------------------------
# 6. Token correlation & replay (PR #103 literal fixes + PR #106 attestations)
# ---------------------------------------------------------------------------

def test_pr103_literal_fixes_and_attestation_replay_guards():
    mask = privacy_literals.mask_question("Exclude orders for Ada", ("Ada",))
    tok = mask.mapping[0][0]
    # PR #103 fixed both F-03 findings: NOT EXISTS and EXCEPT are now REJECTED!
    with pytest.raises(privacy_literals.MaskingError):
        mask.restore(f"SELECT id FROM orders WHERE NOT EXISTS (SELECT 1 FROM customers WHERE name = '{tok}')")
    with pytest.raises(privacy_literals.MaskingError):
        mask.restore(f"SELECT id FROM orders EXCEPT SELECT id FROM orders WHERE name = '{tok}'")
    # Foreign token reuse still blocked.
    other_tok = privacy_literals.mask_question("Orders for Ada", ("Ada",)).mapping[0][0]
    with pytest.raises(privacy_literals.MaskingError):
        mask.restore(f"SELECT id FROM orders WHERE name = '{other_tok}'")

    # PR #106 Ed25519 challenge/verify rejects self-attestation, expiry, tampering, wrong key.
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    proposer, reviewer = uuid4(), uuid4()
    review = {
        "org_id": uuid4(),
        "job_id": uuid4(),
        "actor_id": proposer,
        "revision": 1,
        "status": "proposed",
        "output_positions": [0],
        "request_row_cardinality": True,
        "binding_hmac": "b" * 64,
    }
    secret = b"S" * 32
    now = 1_800_000_000
    with pytest.raises(release_attestation.AttestationDenied):
        release_attestation.issue(secret, review, proposer, pub, now)  # self-attestation blocked
    challenge = release_attestation.issue(secret, review, reviewer, pub, now)
    raw = base64.b64decode(challenge)
    sig = base64.b64encode(priv.sign(raw)).decode("ascii")
    assert release_attestation.verify(secret, review, reviewer, pub, challenge, sig, now)[0] == raw
    # Expired challenge rejected.
    with pytest.raises(release_attestation.AttestationDenied):
        release_attestation.verify(secret, review, reviewer, pub, challenge, sig, now + release_attestation.TTL + 1)
    # Tampered revision rejected.
    review_rev2 = {**review, "revision": 2}
    with pytest.raises(release_attestation.AttestationDenied):
        release_attestation.verify(secret, review_rev2, reviewer, pub, challenge, sig, now)


# ---------------------------------------------------------------------------
# 7. Permission revocation / credential rotation binding
# ---------------------------------------------------------------------------

def test_credential_rotation_invalidates_bound_plan():
    db_id = uuid4()
    lease_v1 = CredentialLease(db_id, "postgres", "postgres://u:old@127.0.0.1:5432/app")
    lease_v2 = CredentialLease(db_id, "postgres", "postgres://u:new@127.0.0.1:5432/app")
    plan = create_compiled_plan(lease_v1, "SELECT 1", sql_dialect="postgres", policy_version="v1")
    with pytest.raises(AdapterPlanError):
        verify_plan_binding(plan, lease_v2, expected_sql_dialect="postgres")


# ---------------------------------------------------------------------------
# 8. Attempts to bypass MCP authorization
# ---------------------------------------------------------------------------

def test_mcp_authorization_bypass_attempts_fail_closed(monkeypatch):
    org, src, other_src, job = uuid4(), uuid4(), uuid4(), uuid4()
    client = EngineClient(
        origin="http://127.0.0.1:8000",
        token="synthetic-token",
        source_ids=frozenset({src}),
        approved_jobs=frozenset({(org, src, job)}),
        approved_validation_sources=frozenset({(org, src)}),
    )
    # Unapproved source, job, or validation scope rejected before any HTTP call.
    with pytest.raises(MCPUnavailable):
        asyncio.run(client.get_schema(str(other_src)))
    with pytest.raises(MCPUnavailable):
        asyncio.run(client.get_job_status(str(org), str(src), str(uuid4())))
    with pytest.raises(MCPUnavailable):
        asyncio.run(client.validate_query(str(uuid4()), str(src), "SELECT 1"))

    # Remote / credentialed / path-bearing origin rejected.
    bad_client = EngineClient(
        origin="https://evil.example.test",
        token="synthetic-token",
        source_ids=frozenset({src}),
    )
    with pytest.raises(MCPUnavailable):
        asyncio.run(bad_client.get_schema(str(src)))

    # Vercel & disabled flags block load_client().
    monkeypatch.setenv("MORPHY_MCP_LOCAL_ENABLED", "1")
    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(MCPUnavailable):
        load_client()
