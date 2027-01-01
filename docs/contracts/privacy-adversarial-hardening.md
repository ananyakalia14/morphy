# Adversarial privacy hardening

Addresses Antigravity's independent audit findings F-01 through F-05 in the
synthetic privacy path. F-06 (integrity-error versus valid-withheld status)
remains documented: staged endpoint must authenticate and verify artifact
integrity before reporting successful preparation.

- Egress policy alpha-2 adds SSN-like nine-digit shapes, IFSC, UPI, GSTIN,
  AWS-style and Slack-style secret patterns; selected Cyrillic/Greek
  lookalikes are scanned for detection without changing outbound text.
  These heuristics are not exhaustive and may over-block legitimate numbers.
- Known values in user questions are checked as normalized substrings after
  ignoring exact request-issued tokens; compound/underscore and case/Unicode
  variants must not be silently transmitted. Generated metadata and SQL alias
  text use conservative boundaries treating underscores as separators to avoid
  accidental digest-substring matches; parsed string literals are separately
  checked against known values. Tokens are permitted only in direct outer
  SELECT WHERE equality predicates, not nested/negated subqueries or
  set-operation branches.
- Existing numeric result projection uses the hardened egress check and
  withholds nine-digit identifier-like values. No real output classification
  or release policy is installed; all real previews remain withheld.

These changes are defense in depth. No claim of comprehensive PII detection,
anonymity, or production readiness. The actual classification and lineage
branches are separate review/integration dependencies.
