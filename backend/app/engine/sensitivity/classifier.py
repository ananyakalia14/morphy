"""Local, deterministic, provider-independent database field sensitivity classifier.

Detects six sensitive categories from schema metadata (column/table/type) and
optional bounded local samples — strictly in-memory with zero network calls and
zero sample values copied into returned reasons or metadata:
  - PII               (email, phone incl. Indian +91, name, address, DOB, IP)
  - FINANCIAL         (card PAN/Luhn, CVV, IBAN, IFSC, bank acct, UPI, salary)
  - HEALTHCARE        (MRN, patient ID, diagnosis, ICD-10, medication, blood group)
  - AUTH_CREDENTIAL   (password/hash, API key, JWT/bearer token, private key, OTP)
  - GOVERNMENT_ID     (PAN-like, Aadhaar-like, SSN-like, passport, driver license, GSTIN)
  - CONFIDENTIAL_ORG  (internal/audit notes, trade secrets, margin, board/M&A notes)

Advisory interface only — enforcement, masking, tokenization, and privacy receipts
belong to ChatGPT/Codex's core privacy engine.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import Iterable, Mapping
import unicodedata

MAX_SAMPLE_VALUES = 50
MAX_SAMPLE_CHARS = 256


class SensitivityCategory(str, Enum):
    NONE = "NONE"
    PII = "PII"
    FINANCIAL = "FINANCIAL"
    HEALTHCARE = "HEALTHCARE"
    AUTH_CREDENTIAL = "AUTH_CREDENTIAL"
    GOVERNMENT_ID = "GOVERNMENT_ID"
    CONFIDENTIAL_ORG = "CONFIDENTIAL_ORG"


class ConfidenceLevel(str, Enum):
    NONE = "NONE"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class SuggestedAction(str, Enum):
    ALLOW = "ALLOW"
    MASK = "MASK"
    TOKENIZE = "TOKENIZE"
    RESTRICT = "RESTRICT"
    DROP = "DROP"


@dataclass(frozen=True, slots=True)
class SensitivityOverride:
    """Administrator-defined sensitivity override keyed by table.column or *.column."""

    table: str  # Exact table name or "*" for global column override
    column: str
    category: SensitivityCategory
    suggested_action: SuggestedAction | None = None
    reason: str = "override:admin_policy"


@dataclass(frozen=True, slots=True)
class FieldClassification:
    table: str
    column: str
    data_type: str
    category: SensitivityCategory
    confidence: ConfidenceLevel
    score: float
    suggested_action: SuggestedAction
    reasons: tuple[str, ...]
    detection_sources: tuple[str, ...]  # e.g. ("metadata",), ("sample",), ("metadata", "sample")

    def to_dict(self) -> dict[str, object]:
        return {
            "table": self.table,
            "column": self.column,
            "data_type": self.data_type,
            "category": self.category.value,
            "confidence": self.confidence.value,
            "score": round(self.score, 3),
            "suggested_action": self.suggested_action.value,
            "reasons": list(self.reasons),
            "detection_sources": list(self.detection_sources),
        }


@dataclass(frozen=True, slots=True)
class SchemaClassificationReport:
    fields: tuple[FieldClassification, ...]
    sensitive_count: int
    total_count: int
    by_category: Mapping[str, int]


_DEFAULT_ACTION: dict[SensitivityCategory, SuggestedAction] = {
    SensitivityCategory.NONE: SuggestedAction.ALLOW,
    SensitivityCategory.PII: SuggestedAction.MASK,
    SensitivityCategory.FINANCIAL: SuggestedAction.TOKENIZE,
    SensitivityCategory.HEALTHCARE: SuggestedAction.RESTRICT,
    SensitivityCategory.AUTH_CREDENTIAL: SuggestedAction.DROP,
    SensitivityCategory.GOVERNMENT_ID: SuggestedAction.TOKENIZE,
    SensitivityCategory.CONFIDENTIAL_ORG: SuggestedAction.RESTRICT,
}

# Precedence resolves ties toward the strictest privacy category.
_PRECEDENCE: dict[SensitivityCategory, int] = {
    SensitivityCategory.NONE: 0,
    SensitivityCategory.CONFIDENTIAL_ORG: 1,
    SensitivityCategory.PII: 2,
    SensitivityCategory.FINANCIAL: 3,
    SensitivityCategory.HEALTHCARE: 4,
    SensitivityCategory.GOVERNMENT_ID: 5,
    SensitivityCategory.AUTH_CREDENTIAL: 6,
}

# Zero-width & BiDi control chars stripped before sample matching (never stored/mutated).
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_CAMEL_BOUNDARY_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")


def _fold_unicode(text: str) -> str:
    """Normalize NFKC (full-width ASCII/digits) and strip Cf format controls."""
    nfkc = unicodedata.normalize("NFKC", text)
    return "".join(
        ch for ch in nfkc if unicodedata.category(ch) != "Cf" and not _INVISIBLE_RE.match(ch)
    )


def _fold_latin_diacritics(text: str) -> str:
    """Fold German eszett and Latin combining accents for metadata matching."""
    folded = _fold_unicode(text).replace("ß", "ss").replace("ẞ", "SS")
    decomposed = unicodedata.normalize("NFKD", folded)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")

# Benign metadata suffixes/flags that indicate non-sensitive operational metadata.
_BENIGN_SUFFIX_TOKENS = frozenset(
    {
        "at",
        "ts",
        "timestamp",
        "count",
        "cnt",
        "verified",
        "enabled",
        "active",
        "flag",
        "status",
        "brand",
        "type",
        "category",
        "length",
        "len",
        "present",
        "exists",
        "version",
        "updated",
        "created",
        "changed",
        "rotated",
        "expires",
        "expiry",
        "mode",
        "opt",
        "in",
        "consent",
    }
)
_DECOY_PHRASES = (
    "pan_fried",
    "pan_category",
    "pan_size",
    "card_brand",
    "card_type",
    "card_network",
    "token_count",
    "secret_santa",
    "phone_country_code",
    "email_verified",
    "password_updated_at",
    "password_changed_at",
    "password_expires_at",
    "ssn_last4_present",
    "api_key_created_at",
    "api_key_revoked_at",
)

# Metadata token / phrase rules: (category, weight, reason_code, match_set)
_EXACT_TOKENS: tuple[tuple[SensitivityCategory, float, str, frozenset[str]], ...] = (
    (
        SensitivityCategory.AUTH_CREDENTIAL,
        0.95,
        "meta:auth_credential_token",
        frozenset(
            {
                "password",
                "passwd",
                "pwd",
                "passhash",
                "otp",
                "totp",
                "pin",
                "salt",
                "bearer",
                "jwt",
                "credential",
                "credentials",
                "passkey",
            }
        ),
    ),
    (
        SensitivityCategory.GOVERNMENT_ID,
        0.92,
        "meta:gov_id_token",
        frozenset(
            {
                "aadhaar",
                "aadhar",
                "uidai",
                "ssn",
                "sin",
                "nin",
                "nino",
                "passport",
                "gstin",
                "pan",
                "taxid",
                "tin",
                "voter",
                "epic",
                "curp",
                "nif",
                "cpf",
                "cnpj",
                "cedula",
                "dni",
            }
        ),
    ),
    (
        SensitivityCategory.HEALTHCARE,
        0.90,
        "meta:healthcare_token",
        frozenset(
            {
                "diagnosis",
                "diagnostic",
                "icd",
                "icd10",
                "icd9",
                "mrn",
                "patient",
                "paciente",
                "medication",
                "prescription",
                "rx",
                "allergy",
                "allergies",
                "blood",
                "symptom",
                "symptoms",
                "disease",
                "treatment",
                "clinical",
            }
        ),
    ),
    (
        SensitivityCategory.FINANCIAL,
        0.88,
        "meta:financial_token",
        frozenset(
            {
                "iban",
                "ifsc",
                "swift",
                "routing",
                "cvv",
                "cvc",
                "cardno",
                "cardnum",
                "cardnumber",
                "salary",
                "salario",
                "sueldo",
                "payroll",
                "wage",
                "upi",
                "vpa",
                "balance",
                "compensation",
                "bonus",
                "konto",
            }
        ),
    ),
    (
        SensitivityCategory.PII,
        0.85,
        "meta:pii_token",
        frozenset(
            {
                "email",
                "mail",
                "phone",
                "mobile",
                "telephone",
                "tel",
                "cell",
                "dob",
                "birthdate",
                "birthday",
                "address",
                "street",
                "zipcode",
                "zip",
                "postal",
                "pincode",
                "ip",
                "ipv4",
                "ipv6",
                "firstname",
                "lastname",
                "fullname",
                "fname",
                "lname",
                "surname",
                "name",
                "gender",
                "citizenship",
                "nationality",
                "nombre",
                "correo",
                "telefono",
                "direccion",
                "nom",
                "prenom",
                "adresse",
                "vorname",
                "nachname",
                "strasse",
                "naam",
                "pata",
            }
        ),
    ),
    (
        SensitivityCategory.CONFIDENTIAL_ORG,
        0.82,
        "meta:confidential_org_token",
        frozenset(
            {
                "confidential",
                "confidencial",
                "confidentiel",
                "vertraulich",
                "restricted",
                "internal",
                "margin",
                "ebitda",
                "board",
                "acquisition",
                "valuation",
                "trade",
            }
        ),
    ),
)

# Direct substring matches for common non-Latin column labels (Devanagari, CJK, Japanese, Arabic).
_NON_LATIN_RULES: tuple[tuple[SensitivityCategory, float, str, tuple[str, ...]], ...] = (
    (SensitivityCategory.AUTH_CREDENTIAL, 0.94, "meta:multilingual_auth", ("पासवर्ड", "密码", "パスワード", "كلمة_المرور")),
    (SensitivityCategory.GOVERNMENT_ID, 0.92, "meta:multilingual_gov_id", ("आधार", "身份证", "पैन")),
    (SensitivityCategory.HEALTHCARE, 0.88, "meta:multilingual_healthcare", ("निदान", "रोगी", "病历", "診断")),
    (SensitivityCategory.FINANCIAL, 0.88, "meta:multilingual_financial", ("वेतन", "薪资", "給与")),
    (SensitivityCategory.PII, 0.86, "meta:multilingual_pii", ("नाम", "पता", "फोन", "ईमेल", "姓名", "邮箱", "电话", "手机", "地址", "メール", "電話", "住所", "氏名", "بريد", "هاتف", "عنوان")),
)

_PHRASE_RULES: tuple[tuple[SensitivityCategory, float, str, tuple[str, ...]], ...] = (
    (
        SensitivityCategory.AUTH_CREDENTIAL,
        0.95,
        "meta:auth_credential_phrase",
        ("api_key", "apikey", "access_token", "refresh_token", "auth_token", "session_token",
         "private_key", "ssh_key", "client_secret", "webhook_secret", "password_hash",
         "pw_hash", "secret_key", "signing_key", "p_w_d", "token_hash"),
    ),
    (
        SensitivityCategory.GOVERNMENT_ID,
        0.93,
        "meta:gov_id_phrase",
        ("pan_no", "pan_num", "pan_number", "pan_card", "aadhaar_no", "aadhaar_num",
         "aadhaar_number", "aadhar_no", "aadhar_number", "social_security", "driver_license",
         "drivers_license", "driving_license", "national_id", "voter_id", "passport_no",
         "passport_number", "tax_id", "gst_no", "gst_number"),
    ),
    (
        SensitivityCategory.HEALTHCARE,
        0.88,
        "meta:healthcare_phrase",
        ("blood_group", "blood_type", "medical_record", "health_condition", "clinical_note",
         "doctor_note", "lab_result", "insurance_policy", "patient_id", "icd_10", "icd10_code"),
    ),
    (
        SensitivityCategory.FINANCIAL,
        0.90,
        "meta:financial_phrase",
        ("bank_account", "account_number", "acct_num", "acct_no", "card_number", "credit_card",
         "debit_card", "routing_number", "ifsc_code", "upi_id", "annual_salary", "net_pay",
         "gross_pay", "card_pan", "cc_num"),
    ),
    (
        SensitivityCategory.PII,
        0.86,
        "meta:pii_phrase",
        ("email_addr", "email_address", "phone_number", "mobile_no", "mobile_number",
         "contact_number", "date_of_birth", "birth_date", "home_address", "shipping_address",
         "billing_address", "street_address", "ip_address", "full_name", "first_name",
         "last_name", "contact_name", "customer_name", "em_il"),
    ),
    (
        SensitivityCategory.CONFIDENTIAL_ORG,
        0.84,
        "meta:confidential_org_phrase",
        ("secret_note", "internal_note", "audit_secret", "trade_secret", "board_memo",
         "ma_note", "contract_value", "profit_margin", "cost_margin", "pricing_margin",
         "confidential_note", "tenant_secret"),
    ),
)

# Table-context boosts (only apply when column itself carries weak/ambiguous signal).
_HEALTHCARE_TABLE_TOKENS = frozenset({"patient", "patients", "encounter", "encounters", "prescription", "prescriptions", "clinical", "medical", "ehr"})
_AMBIGUOUS_COLUMN_TOKENS = frozenset({"code", "number", "no", "id", "note", "notes", "value", "token", "secret", "key", "account", "card"})

# Linear-time local sample regex patterns (NO nested quantifiers).
_SAMPLE_RULES: tuple[tuple[SensitivityCategory, float, str, re.Pattern[str]], ...] = (
    (SensitivityCategory.AUTH_CREDENTIAL, 0.96, "sample:jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{6,}\b")),
    (SensitivityCategory.AUTH_CREDENTIAL, 0.96, "sample:api_key", re.compile(r"\b(?:sk[-_](?:live|test|or[-_])?[A-Za-z0-9_\-]{16,}|gsk_[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,}|AKIA[0-9A-Z]{16})\b")),
    (SensitivityCategory.AUTH_CREDENTIAL, 0.96, "sample:pem_private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (SensitivityCategory.AUTH_CREDENTIAL, 0.95, "sample:bcrypt_hash", re.compile(r"\$2[aby]\$[0-9]{2}\$[./A-Za-z0-9]{20,}")),
    (SensitivityCategory.GOVERNMENT_ID, 0.94, "sample:pan_like", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
    (SensitivityCategory.GOVERNMENT_ID, 0.92, "sample:ssn_like", re.compile(r"\b[0-9]{3}-[0-9]{2}-[0-9]{4}\b")),
    (SensitivityCategory.GOVERNMENT_ID, 0.90, "sample:aadhaar_like", re.compile(r"\b[0-9]{4}[ -][0-9]{4}[ -][0-9]{4}\b")),
    (SensitivityCategory.GOVERNMENT_ID, 0.90, "sample:gstin_like", re.compile(r"\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")),
    (SensitivityCategory.GOVERNMENT_ID, 0.88, "sample:uk_nino_like", re.compile(r"\b[A-CEGHJ-PR-TW-Z]{2}[0-9]{6}[A-D]\b")),
    (SensitivityCategory.GOVERNMENT_ID, 0.88, "sample:can_sin_like", re.compile(r"\b[0-9]{3}-[0-9]{3}-[0-9]{3}\b")),
    (SensitivityCategory.FINANCIAL, 0.90, "sample:ifsc", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")),
    (SensitivityCategory.FINANCIAL, 0.88, "sample:iban", re.compile(r"\b[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}\b")),
    (SensitivityCategory.FINANCIAL, 0.80, "sample:upi_handle", re.compile(r"\b[a-zA-Z0-9._\-]{2,40}@(?:upi|ybl|okaxis|okhdfcbank|okicici|paytm|ibl)\b")),
    (SensitivityCategory.PII, 0.90, "sample:email", re.compile(r"\b[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,64}\.[A-Za-z]{2,12}\b")),
    (SensitivityCategory.PII, 0.88, "sample:indian_phone", re.compile(r"(?:\+91[ -]?|0)?[6-9][0-9]{9}\b")),
    (SensitivityCategory.PII, 0.80, "sample:ipv4", re.compile(r"\b(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\b")),
    (SensitivityCategory.HEALTHCARE, 0.78, "sample:icd10_like", re.compile(r"\b[A-TV-Z][0-9]{2}(?:\.[0-9A-TV-Z]{1,4})?\b")),
)
_CARD_CANDIDATE_RE = re.compile(r"\b[0-9]{4}[ -]?[0-9]{4}[ -]?[0-9]{4}[ -]?[0-9]{1,7}\b")


def _normalize_identifier(name: str) -> tuple[str, list[str]]:
    folded = _fold_latin_diacritics(name)
    step1 = _CAMEL_BOUNDARY_1.sub(r"\1_\2", folded)
    step2 = _CAMEL_BOUNDARY_2.sub(r"\1_\2", step1)
    snake = "_".join(t for t in _TOKEN_SPLIT.split(step2.lower()) if t)
    tokens = [t for t in snake.split("_") if t]
    return snake, tokens


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _score_to_confidence(score: float) -> ConfidenceLevel:
    if score >= 0.85:
        return ConfidenceLevel.HIGH
    if score >= 0.55:
        return ConfidenceLevel.MEDIUM
    if score >= 0.25:
        return ConfidenceLevel.LOW
    return ConfidenceLevel.NONE


def _is_benign_decoy(snake: str, tokens: list[str]) -> bool:
    if any(phrase in snake for phrase in _DECOY_PHRASES):
        return True
    # E.g. "token_count", "password_updated_at", "api_key_expires_at", "email_verified"
    if len(tokens) >= 2 and tokens[-1] in _BENIGN_SUFFIX_TOKENS:
        if tokens[0] in {"password", "email", "phone", "api", "token", "ssn", "secret", "card"}:
            # Keep "password_hash" and "token_hash" sensitive!
            if "hash" not in tokens and "number" not in tokens and "no" not in tokens:
                return True
    return False


def _detect_metadata(table: str, column: str) -> tuple[dict[SensitivityCategory, float], dict[SensitivityCategory, set[str]]]:
    scores: dict[SensitivityCategory, float] = {}
    reasons: dict[SensitivityCategory, set[str]] = {}
    col_snake, col_tokens = _normalize_identifier(column)
    tbl_snake, tbl_tokens = _normalize_identifier(table)
    col_token_set = set(col_tokens)
    tbl_token_set = set(tbl_tokens)

    # Normalize obfuscated single-letter tokens like "p_w_d" -> keep col_snake intact
    if _is_benign_decoy(col_snake, col_tokens):
        return scores, reasons

    def _bump(cat: SensitivityCategory, weight: float, reason: str) -> None:
        if weight > scores.get(cat, 0.0):
            scores[cat] = weight
        reasons.setdefault(cat, set()).add(reason)

    # 1) Non-Latin multilingual column labels (NFKC-normalized)
    raw_col_nfkc = _fold_unicode(column)
    for cat, weight, reason, terms in _NON_LATIN_RULES:
        if any(term in raw_col_nfkc for term in terms):
            _bump(cat, weight, reason)

    # 2) Special obfuscation handling for "em@il" / "p_w_d"
    compact_col = re.sub(r"[^a-z0-9]", "", column.lower())
    if "em@il" in column.lower():
        _bump(SensitivityCategory.PII, 0.88, "meta:obfuscated_email")
    if compact_col == "pwd" or col_snake == "p_w_d":
        _bump(SensitivityCategory.AUTH_CREDENTIAL, 0.94, "meta:obfuscated_pwd")

    # 2) Phrase rules (higher specificity first)
    for cat, weight, reason, phrases in _PHRASE_RULES:
        for phrase in phrases:
            if phrase in col_snake:
                _bump(cat, weight, reason)
                break

    # 3) Exact token rules (avoid matching benign "name" for non-person tables like "service_name"/"table_name")
    _NON_PERSON_NAME_PREFIXES = frozenset(
        {"service", "product", "table", "column", "db", "database", "org", "workspace",
         "plan", "region", "role", "metric", "currency", "status", "event", "file", "item", "sku"}
    )
    for cat, weight, reason, token_set in _EXACT_TOKENS:
        hits = col_token_set & token_set
        if not hits:
            continue
        if hits == {"name"} and (col_token_set & _NON_PERSON_NAME_PREFIXES):
            continue
        if hits == {"name"} and len(col_tokens) == 1 and tbl_token_set & {"services", "products", "plans", "roles", "orders", "events"}:
            continue
        _bump(cat, weight, reason)

    # 4) Context-aware boosts for ambiguous column names (e.g. "secret", "key", "token", "note")
    if "secret" in col_token_set and SensitivityCategory.AUTH_CREDENTIAL not in scores:
        if "note" in col_token_set or "memo" in col_token_set:
            _bump(SensitivityCategory.CONFIDENTIAL_ORG, 0.84, "meta:confidential_secret_note")
        else:
            _bump(SensitivityCategory.AUTH_CREDENTIAL, 0.80, "meta:auth_secret_token")
    if "token" in col_token_set and "count" not in col_token_set and SensitivityCategory.AUTH_CREDENTIAL not in scores:
        _bump(SensitivityCategory.AUTH_CREDENTIAL, 0.82, "meta:auth_token")
    if "note" in col_token_set or "notes" in col_token_set:
        if tbl_token_set & _HEALTHCARE_TABLE_TOKENS:
            _bump(SensitivityCategory.HEALTHCARE, 0.78, "meta:healthcare_note_context")
    if "code" in col_token_set and (tbl_token_set & _HEALTHCARE_TABLE_TOKENS):
        if "icd" in col_snake:
            _bump(SensitivityCategory.HEALTHCARE, 0.90, "meta:healthcare_icd_code")
    if col_snake in {"customer_id", "user_id", "order_id", "id"}:
        # Operational surrogate keys are not classified sensitive on their own.
        return {}, {}
    if col_token_set <= _AMBIGUOUS_COLUMN_TOKENS and not scores:
        return {}, {}

    return scores, reasons


def _detect_samples(
    samples: Iterable[object],
    table: str,
    meta_scores: Mapping[SensitivityCategory, float],
) -> tuple[dict[SensitivityCategory, float], dict[SensitivityCategory, set[str]]]:
    scores: dict[SensitivityCategory, float] = {}
    reasons: dict[SensitivityCategory, set[str]] = {}
    _, tbl_tokens = _normalize_identifier(table)
    is_health_table = bool(set(tbl_tokens) & _HEALTHCARE_TABLE_TOKENS)

    clean_values: list[str] = []
    for raw in samples:
        if len(clean_values) >= MAX_SAMPLE_VALUES:
            break
        if type(raw) is not str:
            continue
        clipped = raw[:MAX_SAMPLE_CHARS]
        stripped = _fold_unicode(clipped).strip()
        if stripped:
            clean_values.append(stripped)

    if not clean_values:
        return scores, reasons

    hit_counts: dict[tuple[SensitivityCategory, str], tuple[int, float]] = {}
    n = len(clean_values)

    for text in clean_values:
        # Skip email regex misclassifying UPI handles as email when UPI matches specifically.
        upi_matched = False
        for cat, weight, reason, pattern in _SAMPLE_RULES:
            if reason == "sample:icd10_like" and not (
                is_health_table or SensitivityCategory.HEALTHCARE in meta_scores
            ):
                continue
            if reason == "sample:email" and upi_matched:
                continue
            if pattern.search(text):
                if reason == "sample:upi_handle":
                    upi_matched = True
                prev_cnt, _ = hit_counts.get((cat, reason), (0, weight))
                hit_counts[(cat, reason)] = (prev_cnt + 1, weight)
        # Luhn-validated payment card check
        for m in _CARD_CANDIDATE_RE.finditer(text):
            digits = re.sub(r"[ -]", "", m.group(0))
            if _luhn_valid(digits):
                prev_cnt, _ = hit_counts.get((SensitivityCategory.FINANCIAL, "sample:luhn_card"), (0, 0.96))
                hit_counts[(SensitivityCategory.FINANCIAL, "sample:luhn_card")] = (prev_cnt + 1, 0.96)
                break

    cat_row_hits: dict[SensitivityCategory, int] = {}
    for (cat, _), (cnt, _) in hit_counts.items():
        cat_row_hits[cat] = max(cat_row_hits.get(cat, 0), cnt)
    # Count distinct credential/sensitive signals hitting within the same category.
    cat_pattern_hits: dict[SensitivityCategory, int] = {}
    for cat, _ in hit_counts:
        cat_pattern_hits[cat] = cat_pattern_hits.get(cat, 0) + 1

    for (cat, reason), (cnt, base_weight) in hit_counts.items():
        ratio = cnt / n
        # Require stronger support when a single noisy row hits in a multi-row sample,
        # unless multiple distinct patterns of the same category fire.
        scaled = (
            base_weight
            if (ratio >= 0.5 or cnt >= 2 or cat_pattern_hits[cat] >= 2)
            else base_weight * 0.72
        )
        if scaled > scores.get(cat, 0.0):
            scores[cat] = scaled
        reasons.setdefault(cat, set()).add(reason)

    return scores, reasons


def _lookup_override(
    table: str,
    column: str,
    overrides: Iterable[SensitivityOverride] | None,
) -> SensitivityOverride | None:
    if not overrides:
        return None
    t_low, c_low = table.lower(), column.lower()
    wildcard_match: SensitivityOverride | None = None
    for ov in overrides:
        if ov.column.lower() != c_low:
            continue
        if ov.table.lower() == t_low:
            return ov
        if ov.table == "*":
            wildcard_match = ov
    return wildcard_match


def classify_field(
    table: str,
    column: str,
    data_type: str = "",
    *,
    samples: Iterable[object] | None = None,
    overrides: Iterable[SensitivityOverride] | None = None,
) -> FieldClassification:
    """Classify one database column locally using overrides, metadata, and optional samples."""
    override = _lookup_override(table, column, overrides)
    if override is not None:
        action = (
            override.suggested_action
            if override.suggested_action is not None
            else _DEFAULT_ACTION[override.category]
        )
        return FieldClassification(
            table=table,
            column=column,
            data_type=data_type,
            category=override.category,
            confidence=ConfidenceLevel.HIGH if override.category != SensitivityCategory.NONE else ConfidenceLevel.NONE,
            score=1.0 if override.category != SensitivityCategory.NONE else 0.0,
            suggested_action=action,
            reasons=(override.reason,),
            detection_sources=("admin_override",),
        )

    meta_scores, meta_reasons = _detect_metadata(table, column)
    sample_scores: dict[SensitivityCategory, float] = {}
    sample_reasons: dict[SensitivityCategory, set[str]] = {}
    if samples is not None:
        sample_scores, sample_reasons = _detect_samples(samples, table, meta_scores)

    all_cats = set(meta_scores) | set(sample_scores)
    if not all_cats:
        return FieldClassification(
            table=table,
            column=column,
            data_type=data_type,
            category=SensitivityCategory.NONE,
            confidence=ConfidenceLevel.NONE,
            score=0.0,
            suggested_action=SuggestedAction.ALLOW,
            reasons=(),
            detection_sources=(),
        )

    # Combine metadata + sample evidence cleanly (bounded to 1.0).
    combined: dict[SensitivityCategory, float] = {}
    for cat in all_cats:
        m = meta_scores.get(cat, 0.0)
        s = sample_scores.get(cat, 0.0)
        if m > 0 and s > 0:
            combined[cat] = min(1.0, max(m, s) + 0.05)
        else:
            combined[cat] = max(m, s)

    # Select winning category by highest score, breaking ties by strictest privacy precedence.
    winner = max(
        combined.keys(),
        key=lambda c: (round(combined[c], 3), _PRECEDENCE[c]),
    )
    win_score = combined[winner]
    sources: list[str] = []
    if winner in meta_scores:
        sources.append("metadata")
    if winner in sample_scores:
        sources.append("sample")

    win_reasons = sorted(meta_reasons.get(winner, set()) | sample_reasons.get(winner, set()))
    return FieldClassification(
        table=table,
        column=column,
        data_type=data_type,
        category=winner,
        confidence=_score_to_confidence(win_score),
        score=round(win_score, 3),
        suggested_action=_DEFAULT_ACTION[winner],
        reasons=tuple(win_reasons),
        detection_sources=tuple(sources),
    )


def classify_schema(
    schema: Mapping[str, Mapping[str, str]],
    *,
    samples: Mapping[str, Mapping[str, Iterable[object]]] | None = None,
    overrides: Iterable[SensitivityOverride] | None = None,
) -> SchemaClassificationReport:
    """Classify every table.column in a reflected schema without external calls."""
    results: list[FieldClassification] = []
    counts: dict[str, int] = {}
    sensitive = 0
    override_list = tuple(overrides) if overrides is not None else ()

    for table in sorted(schema.keys()):
        cols = schema[table]
        tbl_samples = samples.get(table) if samples is not None else None
        for col in sorted(cols.keys()):
            col_samples = tbl_samples.get(col) if tbl_samples is not None else None
            fc = classify_field(
                table, col, str(cols[col]), samples=col_samples, overrides=override_list
            )
            results.append(fc)
            counts[fc.category.value] = counts.get(fc.category.value, 0) + 1
            if fc.category != SensitivityCategory.NONE:
                sensitive += 1

    return SchemaClassificationReport(
        fields=tuple(results),
        sensitive_count=sensitive,
        total_count=len(results),
        by_category=dict(sorted(counts.items())),
    )
