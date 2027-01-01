"""Regression tests for local sensitivity classifier and synthetic multi-domain datasets."""

from __future__ import annotations

import json

from app.engine.sensitivity import (
    MAX_SAMPLE_VALUES,
    ConfidenceLevel,
    SensitivityCategory,
    SensitivityOverride,
    SuggestedAction,
    classify_field,
    classify_schema,
)
from tests.fixtures.synthetic_domains.datasets import (
    SYNTHETIC_DOMAINS,
    load_expected_outcomes,
)


def test_expected_outcomes_exact_accuracy_across_all_domains():
    expected = load_expected_outcomes()
    total = 0
    mismatches: list[str] = []

    for domain, tables in SYNTHETIC_DOMAINS.items():
        for tbl_name, spec in tables.items():
            report = classify_schema({tbl_name: spec["schema"]}, samples={tbl_name: spec["samples"]})
            for fc in report.fields:
                total += 1
                key = f"{tbl_name}.{fc.column}"
                exp = expected[domain][key]
                if fc.category.value != exp["category"] or fc.suggested_action.value != exp["suggested_action"]:
                    mismatches.append(
                        f"{domain}/{key}: got ({fc.category.value}, {fc.suggested_action.value}), "
                        f"expected ({exp['category']}, {exp['suggested_action']}), reasons={fc.reasons}"
                    )

    assert total == 60
    assert mismatches == [], "\n".join(mismatches)


def test_zero_sample_value_leakage_in_classification_metadata():
    secret_samples = [
        "sk_test_SYNTHETIC_NEVER_LEAK_ME_123456",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJub19sZWFrIn0.FAKE_SIG_XYZ",
        "AAAAA0000A",
        "0000 0000 0001",
        "arya@example.test",
        "+91 9000000001",
    ]
    fc = classify_field("users", "opaque_col", "text", samples=secret_samples)
    serialized = json.dumps(fc.to_dict())
    for val in secret_samples:
        assert val not in serialized
    assert "sample" in fc.detection_sources
    assert fc.confidence == ConfidenceLevel.HIGH


def test_metadata_only_mode_works_without_samples():
    fc = classify_field("patients", "icd10_code", "text")
    assert fc.category == SensitivityCategory.HEALTHCARE
    assert fc.suggested_action == SuggestedAction.RESTRICT
    assert fc.detection_sources == ("metadata",)

    # Unhelpful column name without samples stays NONE (no guessing).
    fc_unknown = classify_field("records", "x_field_1", "text")
    assert fc_unknown.category == SensitivityCategory.NONE
    assert fc_unknown.detection_sources == ()


def test_sample_bounds_and_non_string_safety():
    # Even 10,000 adversarial items stay bounded at MAX_SAMPLE_VALUES and complete rapidly.
    huge = ["A" * 5000] * 1000 + [None, 123, {"nested": "ignored"}, ["arr"]]  # type: ignore[list-item]
    fc = classify_field("tbl", "misc", "text", samples=huge)
    assert fc.category == SensitivityCategory.NONE
    assert MAX_SAMPLE_VALUES == 50

    # Zero-width characters inside synthetic Indian phone & PAN still detected.
    fc_zw = classify_field("tbl", "val", "text", samples=["AA\u200bAAA0000A", "BB\u200cBBB1111B"])
    assert fc_zw.category == SensitivityCategory.GOVERNMENT_ID
    assert fc_zw.confidence == ConfidenceLevel.HIGH


def test_admin_overrides_international_ids_and_multilingual_metadata():
    # Exact table override beats wildcard override.
    overrides = (
        SensitivityOverride(table="*", column="custom_code", category=SensitivityCategory.CONFIDENTIAL_ORG),
        SensitivityOverride(
            table="orders",
            column="custom_code",
            category=SensitivityCategory.NONE,
            suggested_action=SuggestedAction.ALLOW,
            reason="override:verified_sku",
        ),
        SensitivityOverride(
            table="users",
            column="email_address",
            category=SensitivityCategory.GOVERNMENT_ID,
        ),
    )
    rep = classify_schema(
        {
            "orders": {"custom_code": "text"},
            "finance": {"custom_code": "text"},
            "users": {"email_address": "text"},
        },
        overrides=overrides,
    )
    by_key = {f"{f.table}.{f.column}": f for f in rep.fields}
    assert by_key["orders.custom_code"].category == SensitivityCategory.NONE
    assert by_key["orders.custom_code"].detection_sources == ("admin_override",)
    assert by_key["orders.custom_code"].reasons == ("override:verified_sku",)
    assert by_key["finance.custom_code"].category == SensitivityCategory.CONFIDENTIAL_ORG
    assert by_key["users.email_address"].category == SensitivityCategory.GOVERNMENT_ID
    assert by_key["users.email_address"].confidence == ConfidenceLevel.HIGH

    # International identifiers & modern credential formats (synthetic only).
    assert classify_field("t", "v", "text", samples=["AB123456C"]).category == SensitivityCategory.GOVERNMENT_ID
    assert classify_field("t", "v", "text", samples=["123-456-789"]).category == SensitivityCategory.GOVERNMENT_ID
    assert classify_field("t", "v", "text", samples=["22AAAAA0000A1Z5"]).category == SensitivityCategory.GOVERNMENT_ID
    assert classify_field("t", "v", "text", samples=["gsk_FAKEGROQKEY000000000000"]).category == SensitivityCategory.AUTH_CREDENTIAL
    assert classify_field("t", "v", "text", samples=["-----BEGIN PRIVATE KEY-----"]).category == SensitivityCategory.AUTH_CREDENTIAL
    assert classify_field("t", "v", "text", samples=["xoxb-0000000000-SYNTHETIC"]).category == SensitivityCategory.AUTH_CREDENTIAL

    # Multilingual column metadata names/addresses (ASCII, accented Latin, eszett, non-Latin).
    for col in ("nombre", "correo", "telefono", "direccion", "dirección", "téléphone", "prénom", "straße", "vorname", "nachname", "naam", "pata", "नाम", "पता", "邮箱", "メール", "بريد"):
        assert classify_field("contacts", col, "text").category == SensitivityCategory.PII
    assert classify_field("contacts", "cédula", "text").category == SensitivityCategory.GOVERNMENT_ID
    assert classify_field("contacts", "आधार", "text").category == SensitivityCategory.GOVERNMENT_ID
    assert classify_field("hr", "वेतन", "numeric").category == SensitivityCategory.FINANCIAL
    assert classify_field("ehr", "निदान", "text").category == SensitivityCategory.HEALTHCARE
    assert classify_field("auth", "密码", "text").category == SensitivityCategory.AUTH_CREDENTIAL
    assert classify_field("ops", "confidencial", "text").category == SensitivityCategory.CONFIDENTIAL_ORG

    # Full-width NFKC obfuscated synthetic samples are normalized & detected.
    assert classify_field("t", "v", "text", samples=["１２３-４５-６７８９"]).category == SensitivityCategory.GOVERNMENT_ID
    assert classify_field("t", "v", "text", samples=["ＡＡＡＡＡ００００Ａ"]).category == SensitivityCategory.GOVERNMENT_ID
    assert classify_field("t", "v", "text", samples=["００００ ００００ ０００１"]).category == SensitivityCategory.GOVERNMENT_ID
