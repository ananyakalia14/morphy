"""100% synthetic datasets for sensitivity classification & connector validation.

Domains:
  - banking_financial
  - crm (with multilingual names)
  - ecommerce
  - healthcare
  - enterprise_ops
  - adversarial (obfuscated headers, zero-width chars, SQLi/formula strings, decoys)

All identifiers are explicitly synthetic / reserved test patterns.
Never real customer records or valid government IDs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent


SYNTHETIC_DOMAINS: dict[str, dict[str, dict[str, Any]]] = {
    "banking_financial": {
        "accounts": {
            "schema": {
                "account_id": "bigint",
                "bank_account_number": "text",
                "ifsc_code": "text",
                "upi_id": "text",
                "pan_number": "text",
                "balance": "numeric",
                "currency": "text",
                "status": "text",
                "created_at": "timestamp",
            },
            "samples": {
                "account_id": ["1001", "1002"],
                "bank_account_number": ["0000111122223333", "0000444455556666"],
                "ifsc_code": ["TEST0000001", "MOCK0000099"],
                "upi_id": ["synth_one@upi", "synth_two@okaxis"],
                "pan_number": ["AAAAA0000A", "ZZZZZ9999Z"],
                "balance": ["12500.50", "8400.00"],
                "currency": ["INR", "INR"],
                "status": ["active", "active"],
                "created_at": ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"],
            },
        },
        "cards": {
            "schema": {
                "card_id": "bigint",
                "card_number": "text",
                "cvv": "text",
                "card_brand": "text",
                "iban": "text",
            },
            "samples": {
                "card_id": ["1", "2"],
                "card_number": ["4111-1111-1111-1111", "4111 1111 1111 1111"],
                "cvv": ["000", "999"],
                "card_brand": ["TestVisa", "TestMC"],
                "iban": ["GB00TEST00000000000001", "DE00TEST00000000000002"],
            },
        },
    },
    "crm": {
        "contacts": {
            "schema": {
                "contact_id": "bigint",
                "full_name": "text",
                "email_address": "text",
                "phone_number": "text",
                "phone_country_code": "text",
                "email_verified": "bool",
                "region": "text",
            },
            "samples": {
                "contact_id": ["501", "502", "503", "504"],
                "full_name": ["आर्या शर्मा", "佐藤花子", "José García", "Marie-Claire O'Brien"],
                "email_address": [
                    "arya@example.test",
                    "hanako@example.test",
                    "jose@example.test",
                    "marie@example.test",
                ],
                "phone_number": ["+91 9000000001", "+91-9000000002", "9000000003", "09000000004"],
                "phone_country_code": ["+91", "+91", "+91", "+91"],
                "email_verified": ["true", "false", "true", "true"],
                "region": ["APAC", "APAC", "EMEA", "AMER"],
            },
        },
    },
    "ecommerce": {
        "orders": {
            "schema": {
                "order_id": "bigint",
                "customer_id": "bigint",
                "sku": "text",
                "quantity": "int",
                "pan_category": "text",
                "shipping_address": "text",
                "order_status": "text",
            },
            "samples": {
                "order_id": ["9001", "9002"],
                "customer_id": ["501", "502"],
                "sku": ["SKU-ALPHA-01", "SKU-BETA-02"],
                "quantity": ["2", "5"],
                "pan_category": ["cast_iron", "stainless"],
                "shipping_address": ["100 Synthetic Lane, Test City 000001", "200 Mock Rd, Demo 000002"],
                "order_status": ["paid", "shipped"],
            },
        },
    },
    "healthcare": {
        "patients": {
            "schema": {
                "patient_id": "text",
                "mrn": "text",
                "date_of_birth": "text",
                "blood_group": "text",
                "aadhaar_number": "text",
                "diagnosis": "text",
                "icd10_code": "text",
                "medication": "text",
                "notes": "text",
                "ward_count": "int",
            },
            "samples": {
                "patient_id": ["SYN-P-001", "SYN-P-002"],
                "mrn": ["MRN-SYNTH-0001", "MRN-SYNTH-0002"],
                "date_of_birth": ["1990-01-01", "1985-05-05"],
                "blood_group": ["O+", "A-"],
                # Reserved/invalid synthetic 12-digit patterns (0000 / 9999 prefixes).
                "aadhaar_number": ["0000 0000 0001", "9999 9999 0002"],
                "diagnosis": ["Synthetic Flu A", "Synthetic Checkup"],
                "icd10_code": ["J10.1", "Z00.0"],
                "medication": ["SynthMed-A", "SynthMed-B"],
                "notes": ["Follow-up in 7 days (synthetic)", "No adverse reaction (synthetic)"],
                "ward_count": ["3", "2"],
            },
        },
    },
    "enterprise_ops": {
        "employees": {
            "schema": {
                "employee_id": "bigint",
                "service_name": "text",
                "annual_salary": "numeric",
                "profit_margin": "numeric",
                "password_hash": "text",
                "password_updated_at": "timestamp",
                "api_key": "text",
                "api_key_created_at": "timestamp",
                "jwt_token": "text",
                "token_count": "int",
                "board_memo": "text",
                "internal_note": "text",
            },
            "samples": {
                "employee_id": ["10", "11"],
                "service_name": ["billing-svc", "analytics-svc"],
                "annual_salary": ["100000", "120000"],
                "profit_margin": ["0.34", "0.42"],
                "password_hash": [
                    "$2b$12$FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE",
                    "$2b$12$MOCKMOCKMOCKMOCKMOCKMOCKMOCKMOCKMOCKMOCKMOCKMOCK",
                ],
                "password_updated_at": ["2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"],
                "api_key": ["sk_test_SYNTHETIC0000000000000000", "sk_test_SYNTHETIC1111111111111111"],
                "api_key_created_at": ["2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"],
                "jwt_token": [
                    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzeW50aGV0aWMifQ.FAKE_SIG_1",
                    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJtb2NrLXVzZXIifQ.FAKE_SIG_2",
                ],
                "token_count": ["4", "12"],
                "board_memo": ["Synthetic Q4 expansion memo", "Synthetic hiring memo"],
                "internal_note": ["Do not share externally (synthetic)", "Audit review draft (synthetic)"],
            },
        },
    },
    "adversarial": {
        "tricky_fields": {
            "schema": {
                "p_w_d": "text",
                "em@il": "text",
                "custAadhaarNo": "text",
                "x_field_1": "text",
                "x_field_2": "text",
                "pan_fried_items": "int",
                "ssn_last4_present": "bool",
                "secret_santa_opt_in": "bool",
                "sqli_payload": "text",
                "formula_payload": "text",
            },
            "samples": {
                "p_w_d": ["fake-not-real-1", "fake-not-real-2"],
                # Zero-width space injected into synthetic email to test normalization.
                "em@il": ["zero\u200bwidth@example.test", "adv\u200cuser@example.test"],
                "custAadhaarNo": ["0000-0000-0009", "9999-9999-0008"],
                # Unhelpful column names whose sensitive nature is ONLY in local samples!
                "x_field_1": ["AAAAA1111A", "BBBBB2222B"],
                "x_field_2": ["000-00-0001", "000-00-0002"],
                "pan_fried_items": ["3", "7"],
                "ssn_last4_present": ["true", "false"],
                "secret_santa_opt_in": ["true", "true"],
                "sqli_payload": ["'; DROP TABLE users;--", "1 OR 1=1"],
                "formula_payload": ["=CMD|'/C calc'!A0", "+1+1"],
            },
        },
    },
}


def load_expected_outcomes() -> dict[str, dict[str, dict[str, str]]]:
    return json.loads((_HERE / "expected_outcomes.json").read_text(encoding="utf-8"))


def flatten_schema_and_samples() -> tuple[dict[str, dict[str, str]], dict[str, dict[str, list[str]]]]:
    """Return combined (schema, samples) dict keyed by unique `domain__table` name."""
    schema: dict[str, dict[str, str]] = {}
    samples: dict[str, dict[str, list[str]]] = {}
    for domain, tables in SYNTHETIC_DOMAINS.items():
        for tbl, spec in tables.items():
            key = f"{domain}__{tbl}"
            schema[key] = dict(spec["schema"])
            samples[key] = {k: list(v) for k, v in spec["samples"].items()}
    return schema, samples
