# Independent Security Review — PR #92 (`privacy_egress.py`) & PR #94 (`privacy_literals.py`)

- **Reviewed:** 2027-01-01 (read-only audit; neither Codex-owned branch was modified)
- **Branches:**
  - PR #92: `engine/privacy-egress-receipts` (`MERGEABLE / CLEAN`)
  - PR #94: `engine/privacy-literal-tokenization` (`MERGEABLE / CLEAN`)

---

## 1. PR #92 — Local Egress Guard & Transport-Bound Receipts (`privacy_egress.py`)

### Confirmed Strengths
- Normalizes `NFKC` + strips Unicode `Cf` format controls before scanning.
- Checks across message boundaries (`"\n".join(...)`) before serializing once for transport.
- Blocks whole call on finding rather than mutating SQL filter semantics.
- Receipts store only random ID, policy version, status, reason codes, byte length, and SHA-256 (zero raw messages/secrets).

### Live-Reproduced Gaps / Bypass Risks
Executed directly against `origin/engine/privacy-egress-receipts:backend/app/engine/privacy_egress.py`:

| Probe Input | Returned Categories | Severity | Finding |
| --- | --- | --- | --- |
| `Find user 123-45-6789` | `()` | **MEDIUM** | 9-digit US SSN bypasses `phone_or_identifier` (requires >= 10 digits). |
| `Branch TEST0000001` | `()` | **LOW** | Indian IFSC code not covered. |
| `Pay user@okaxis` | `()` | **LOW** | UPI handle misses `email` regex (no `.tld`). |
| `Key AKIA1234567890ABCDEF` | `()` | **LOW** | AWS access key prefix (`AKIA`) missing from `secret` pattern. |
| `\u0410AAAA0000A` *(Cyrillic А homoglyph)* | `()` | **LOW** | `NFKC` does not fold cross-script homoglyphs; ASCII PAN regex misses it. |

*(Confirmed caught: Aadhaar-like `0000 0000 0001`, PAN-like `AAAAA0000A`, email `arya@example.test`, and `known_sensitive_value` `"Ada"` inside `"Ada_Smith"`.)*

### Recommendation for Codex
Add `ssn_like`, `ifsc`, `upi_handle`, `AKIA*`, `xox*`, and `gstin_like` patterns (matching `backend/app/engine/sensitivity/classifier.py`), and document cross-script homoglyph limitations explicitly.

---

## 2. PR #94 — Request-Scoped Literal Tokenization (`privacy_literals.py`)

### Confirmed Strengths
- Translates hex digits to letters (`_DIGITS`) so generated tokens never trip `phone_or_identifier`.
- Restores values via SQLGlot AST literal replacement (never string interpolation).
- Re-validates full draft via `compile_query()` after restoration.
- Rejects `OR`, `NOT`, `LIKE`, projections, identifiers, duplicates, and cross-request tokens.

### Live-Reproduced Weaknesses / Regression Risks
Executed directly against `origin/engine/privacy-literal-tokenization:backend/app/engine/privacy_literals.py`:

| Probe | Actual Output | Severity | Finding |
| --- | --- | --- | --- |
| `mask_question('Show orders for Ada_Smith', ('Ada',))` | `count: 0`, `'Show orders for Ada_Smith'` | **MEDIUM** | Word-boundary `\w` excludes underscore-adjacent sensitive values (`Ada_Smith`, `Ada123`). `verify_messages()` reuses `_contains()` (word-boundary), so it is inconsistent with PR #92's substring match (`inspect_text('Find Ada_Smith', sensitive_values=('Ada',))` → blocked). |
| `restore("SELECT id FROM orders WHERE NOT EXISTS (SELECT 1 FROM customers WHERE name = '<tok>')")` | **ACCEPTED** | **MEDIUM** | `restore()` walks up `And`/`Paren` to `Where` inside the inner subquery, ignoring an outer `NOT EXISTS` / `EXCEPT` that negates the equality predicate. |

### Recommendation for Codex
1. In `verify_messages()`, pass `sensitive_values=self.sensitive_values` to `inspect_text()` (or explicitly document why substring vs word-boundary differs for names like `Ada`/`Adam`).
2. In `restore()`, disallow tokens inside `exp.Subquery` / `exp.Exists` under `exp.Not` (or restrict tokens to the outer query's `WHERE` clause only).
3. Keep `privacy_literals.py` synthetic-only until wired to a trusted server-side classification source.
