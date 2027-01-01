# Independent Adversarial Privacy Audit — Full Stack Through PR #107

- **Date:** 2027-01-01
- **Audited commit:** `origin/engine/privacy-local-masking-inference-screen` (`a7319b6`, covering `#92` → `#94` → `#95` → `#97` → `#98` → `#100` → `#102` → `#103` → `#104` → `#105` → `#106` → `#107`)
- **Executable regression suite:** `backend/tests/test_adversarial_privacy_pr107.py`
- **Data:** Exclusively synthetic; zero network calls; zero edits to Codex-owned source files or migrations.

---

## Findings Summary (Ordered by Severity)

| ID | Severity | Affected PR / File | Finding | Recommended Fix |
| --- | --- | --- | --- | --- |
| **A-01** | **HIGH** *(release blocker)* | `#98` & `#105` — `migrations/026_provider_catalog.sql`, `migrations/026_privacy_release_reviews.sql` | Duplicate migration prefix `026_` on PR #107 stack breaks deterministic sequential migration ordering. | Renumber `026_privacy_release_reviews.sql` → `027_` and `027_release_review_attestations.sql` → `028_` before merging to `main`. |
| **A-02** | **MEDIUM** | `#103` — `backend/app/engine/privacy_egress.py` | `inspect_text("\u0410da", sensitive_values=("Ada",))` returns `()`. `known_sensitive_value` scans `normalized.casefold()` instead of `confusable.casefold()`. | Scan both `normalized.casefold()` and `confusable.casefold()` for `known_sensitive_value`. |
| **A-03** | **MEDIUM** | `#105` — `backend/app/engine/release_review.py` | `candidate_positions()` accepts a **1-row** numeric result when `category == "NONE"` and `not cardinality` (`not rows` only; no `minimum_group_size >= 5` floor). | Enforce a minimum group/row floor (or require explicit single-row justification flag) in `release_review.candidate_positions()` before any future release grant. |
| **A-04** | **LOW** | `#103` — `backend/app/engine/privacy_egress.py` | Unlisted Unicode homoglyph `\u1d00AAAA0000A` (Latin Small Capital `ᴀ`) bypasses `_CONFUSABLES` table. | Keep `_CONFUSABLES` limitation documented and treat regexes strictly as defense-in-depth alongside policy/lineage gates. |
| **A-05** | **INFO** | `#105` / `#107` — `privacy_results.py`, `release_review.py` | Stateless projections have no cross-query differencing budget (acknowledged in PR #105/#107 contracts). | Require a durable query/disclosure privacy budget before enabling any real numeric release beyond withheld-only preview. |

---

## Previously Reported Findings Verified **FIXED** in PR #103–#107

- **PR #92 F-01 (`123-45-6789` SSN)** → **FIXED** (`ssn_like` caught).
- **PR #92 F-05 (IFSC, UPI, GSTIN, `AKIA*`, `xoxb-*`, Cyrillic PAN `\u0410AAAA0000A`)** → **FIXED** (`egress-alpha-2` catches all six + Math Bold NFKC).
- **PR #94 F-03 (`NOT EXISTS` & `EXCEPT` token restoration)** → **FIXED** (`MaskingError` raised).
- **PR #95 F-04 (9-digit numeric `123456789` release)** → **FIXED** (withheld by `ssn_like`).
- **PR #94 F-02 (`Ada_Smith` underscore boundary):** `user` role messages now use substring `_contains()`, while `system` metadata uses `_contains_metadata()` deliberately to avoid hash-substring false positives.

---

## Verified Fail-Closed Controls Across All 8 Attack Classes

1. **Misleading aliases:** `SELECT email AS public_metric, ssn AS safe_score` keeps `PII` / `GOVERNMENT_ID`; blocked by `protect_assessed_result`, `release_review.candidate_positions`, and `privacy_masking.transform_result`.
2. **Small-group & marginal-vs-joint inference:** `transform_result` withholds `<5` rows AND withholds a marginal-≥5 / joint-2,3 equivalence-class attack; passes valid joint-5 projection locally only.
3. **Cross-query token unlinkability & shape screen:** Fresh CSPRNG HMAC key per call and ordinal-bound key prevent cross-query and cross-column token correlation; `WHERE`, `COUNT(*)`, `DISTINCT` are rejected by `simple_governed_projection()`.
4. **Cross-workspace isolation:** `migrations/025_`, `026_privacy_release_reviews.sql`, and `027_` all enable RLS and revoke all grants; `release_attestation.reviewer_key()` blocks cross-org lookups and duplicate keys.
5. **Replay & attestation tampering:** Self-attestation, expired TTL challenges, foreign literal tokens, and tampered revisions all raise `AttestationDenied` / `MaskingError`.
6. **Credential rotation:** `verify_plan_binding()` rejects a plan bound to an older `CredentialLease` fingerprint.
7. **MCP authorization bypasses:** `EngineClient` blocks unapproved `source_id`, unapproved `(org, source, job)`, unapproved `(org, source)` validation scopes, remote/credentialed origins, and `VERCEL=1`.
