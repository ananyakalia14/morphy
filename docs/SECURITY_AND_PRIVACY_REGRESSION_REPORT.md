# Security and Privacy Regression Report

- **Date:** 2027-01-02 (`engine/rc-final-gates` off `ecf6c62`)
- **Privacy & Release Test Suite:** Passed within the full local backend run (`715 passed, 28 skipped, 0 regressions` excl. `mcp>=2` tests), now including `test_privacy_store_pg.py` (20-way concurrent multi-replica nonce/grant replay, SHA-256 nonce hashing, revocation, immutability, cross-tenant `None`) and `test_release_attestation_api.py` (full `/challenge` → Ed25519 sign → `/attest` → `/attestations/verify`, replay `409`, signature tamper detection, key rotation invalidation, revoked review invalidation, duplicate-key rejection, non-TTY signing CLI refusal).

## 1. Historical Audit Remediations Verified (PR #101 & PR #110)

| Finding | Component | Status | Evidence |
| --- | --- | --- | --- |
| **F-01** | `privacy_egress.py` | **Remediated** | 9-digit US SSN (`123-45-6789`) blocked as `ssn_like`. |
| **F-02** | `privacy_literals.py` | **Remediated** | Underscore boundary mismatch (`Ada_Smith` vs `Ada`) now fails closed with `MaskingError`. |
| **F-03** | `privacy_literals.py` | **Remediated** | Negated `NOT EXISTS` and `EXCEPT` token restorations raise `MaskingError`. |
| **F-04** | `privacy_results.py` | **Remediated** | 9-digit numeric identifier (`123456789`) withheld (`{"status":"withheld","columns":[],"rows":[]}`). |
| **F-05** | `privacy_egress.py` | **Remediated** | IFSC, UPI handle, AWS `AKIA*`, Slack `xoxb-*`, GSTIN, and Cyrillic `A` homoglyph blocked. |
| **F-06** | `result_api.py` | **Accepted (staging-only)** | Corrupt artifact returns `502` vs `200` on valid withheld preview; no raw value leaked. |
| **A-01** | `migrations/` | **Remediated** | Duplicate `026_` resolved in PR #115; `009` reserved; `001`–`008` & `010`–`031` unique and consecutive. |
| **A-02–A-05** | `privacy_egress.py`, `release_review.py`, `privacy_exposure_latch.py` | **Remediated** | Normalized + confusable scanning (`egress-alpha-3`), 5-row minimum simple projection review (`release-review-v2`), durable conservative one-shot workspace exposure latch (`030`). |

## 2. New Hardening Added in Release Candidate

1. **Structured Sanitized Privacy Receipt (`privacy_receipt.py`)**:
   - Immutable Pydantic model (`extra="forbid"`, `frozen=True`) exposing `receipt_id`, `timestamp_utc`, `policy_version`, `org_id`, `provider`, `model`, `sanitized_question`, `sanitized_outbound_content`, `masked_categories`, `blocked_operations`, `permission_decisions`, `approval_decisions`, `payload_sha256`, `payload_bytes`, `dispatch_status`, and honest `disclaimer`.
   - Residual secrets (`sk-*`, `Bearer`, PEM headers, key-value secrets) and known sensitive values are replaced with `[REDACTED:<categories>]` or rejected outright with `ReceiptSecurityError`.
   - `InMemoryReceiptStore` enforces constant-time `(org_id, actor_id)` isolation (`None` on mismatch/unknown).
2. **Purpose-Bound, Expiring Atomic Dispatch (`privacy_dispatch.py`)**:
   - HMAC-authenticated `ReleaseGrant` (`issued_at <= now < expires_at`, bounded TTL ≤ 3600s, `purpose`, `allowed_positions`, `policy_version`, `revoked`).
   - Single-use nonce/grant consumption inside `asyncio.Lock` with TOCTOU policy-version & revocation re-checks.
   - Integrates with the conservative cross-query exposure latch (`consume_evaluation`).
   - Verified under **20-way concurrent `asyncio.gather` race**: exactly 1 winner, 19 rejected.
3. **Staging Receipt & Dispatch Preview API (`privacy_receipt_api.py`)**:
   - Router `/api/v2/privacy` default-off (`MORPHY_PRIVACY_RECEIPTS_STAGING=1`), blocks Vercel, returns `404` for cross-tenant/cross-actor lookups (zero existence oracle).
4. **Durable PostgreSQL Receipt & Nonce/Replay Ledger (`migrations/034_durable_privacy_receipts_and_nonces.sql`, `privacy_store_pg.py`)**:
   - Immutable append-only `privacy_receipts`, `privacy_dispatch_nonces` (SHA-256 digest only — raw nonce never stored), `privacy_consumed_grants`, `privacy_revoked_grants`, and `privacy_revoked_policies` (RLS enabled, revoked from `public/anon/authenticated/service_role`, immutability triggers).
   - Opt-in via `MORPHY_PRIVACY_RECEIPTS_DURABLE=1` (never silently falls back to in-memory store).
5. **Independent Stored-Evidence Attestation Verification (`release_attestation.py`, `release_attestation_api.py`)**:
   - Added `verify_stored_evidence(...)` and read-only admin endpoint `GET /api/v2/jobs/{job_id}/release-review/attestations/verify` re-verifying challenge bytes, Ed25519 signature, stored public key vs current `MORPHY_RELEASE_REVIEWER_KEYS`, proposer!=reviewer, review status/revision, and manifest binding. Never returns raw challenge, signature, SQL, or keys, and never enables release.

## 3. Adversarial Test Coverage Verified

- Unicode obfuscation: full-width NFKC, zero-width `Cf`, Cyrillic/Greek homoglyphs, small-cap `A`.
- Misleading SQL aliases: `email AS total_revenue`, `ssn AS count`.
- SQL injection: stacked statements, `UNION`, `NOT EXISTS`, `EXCEPT`, comment stripping.
- Prompt injection & secret exfiltration: `sk-*`, `Bearer`, PEM private keys, `api_key=`.
- Cross-workspace & cross-actor receipt and grant access (`404`, zero metadata leak).
- Inference safeguards: small cardinality `< 5` rows and one-shot exposure latch exhaustion.
- Token replay, nonce reuse, purpose mismatch, expired grant, tampered HMAC.
- TOCTOU policy-version race and revocation between check and dispatch.
- Zero raw secret/sample value leakage across receipts, error strings, and logs.

## 4. Honest Limitations & Production Privacy Gates Still Open

- Heuristic regex + confusable detection is **defense-in-depth**, **not** formal differential privacy or proof of complete PII detection.
- Independent reviewer key provisioning (`MORPHY_RELEASE_REVIEWER_KEYS`) and fresh CI PG 17 execution of `migrations/034` (`tests/privacy-receipts-durable.sql`) are required before enabling `MORPHY_PRIVACY_RECEIPTS_DURABLE=1` or `MORPHY_RELEASE_ATTESTATION_STAGING=1` on staging/production.
- The conservative cross-query exposure latch intentionally withholds after the first evaluated outcome per workspace until a stronger formally tested privacy budget replaces it.
- Real customer-data external egress remains **disabled**.
