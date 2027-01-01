# Local Sensitivity Classification Interface Contract (for Codex Privacy Engine Integration)

- **Module:** `backend/app/engine/sensitivity` (`classifier.py`)
- **Status:** Advisory metadata only — zero network calls, zero external AI transmission, zero sample values copied into returned objects.
- **Enforcement owner:** ChatGPT/Codex (`privacy_egress.py`, `privacy_literals.py`, policy compiler, receipt storage).

## Public API

```python
from app.engine.sensitivity import (
    ConfidenceLevel,
    FieldClassification,
    SchemaClassificationReport,
    SensitivityCategory,
    SensitivityOverride,
    SuggestedAction,
    classify_field,
    classify_schema,
)
```

- `classify_field(table, column, data_type="", *, samples=None, overrides=None) -> FieldClassification`
- `classify_schema(schema, *, samples=None, overrides=None) -> SchemaClassificationReport`

### Override Precedence
1. Exact `(table, column)` `SensitivityOverride` (case-insensitive)
2. Wildcard `("*", column)` `SensitivityOverride`
3. Combined local metadata + optional bounded sample scoring (`MAX_SAMPLE_VALUES = 50`, `MAX_SAMPLE_CHARS = 256`)

### Categories & Default Advisory Actions
| Category | Suggested Action |
| --- | --- |
| `AUTH_CREDENTIAL` | `DROP` |
| `GOVERNMENT_ID` | `TOKENIZE` |
| `HEALTHCARE` | `RESTRICT` |
| `FINANCIAL` | `TOKENIZE` |
| `PII` | `MASK` |
| `CONFIDENTIAL_ORG` | `RESTRICT` |
| `NONE` | `ALLOW` |

### Integration Guarantees
- Never emits raw sample values, database DSNs, or credentials in `reasons` or `to_dict()`.
- Pure stdlib Python; linear-time regexes only.
- Sample inspection is strictly opt-in and runs purely in-memory on caller-supplied bounded lists.
- International & Indian detectors cover: email, Indian `+91` phones, IPv4, PAN-like, Aadhaar-like, GSTIN-like, US SSN-like, UK NINO-like, Canadian SIN-like, IFSC, IBAN, UPI handles, Luhn-valid payment cards, JWT, API keys (`sk_*`, `sk-or-*`, `gsk_*`, `gh*_*`, `xox*`, `AKIA*`), PEM private keys, bcrypt hashes, and healthcare ICD-10 (context-gated).
- Multilingual metadata tokens cover English plus Spanish/French/German/Hindi-transliterated PII/financial/healthcare/ID/confidential column names (with NFKC + Latin diacritic/`ß` folding: `dirección`, `téléphone`, `prénom`, `straße`, `cédula`, `paciente`, `salario`, `confidencial`, `naam`, `pata`) and common non-Latin labels (Devanagari, CJK, Japanese, Arabic).
- Sample inspection applies NFKC + `Cf` invisible-character stripping in-memory before pattern matching, catching full-width obfuscated ASCII/digit variants without mutating caller inputs.

### Recommended Codex Wiring
1. Run `classify_schema(reflected_schema, overrides=admin_overrides)` locally when preparing a policy-scoped context.
2. Supply known-sensitive values from classified `MASK`/`TOKENIZE`/`RESTRICT`/`DROP` columns to `privacy_egress.inspect_text(..., sensitive_values=...)` **without persisting raw values**.
3. Never treat `SuggestedAction.ALLOW` as overriding an explicit DB `database_permissions` restriction.
