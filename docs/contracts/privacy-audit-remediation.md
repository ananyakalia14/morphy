# Integration of independent Antigravity audit and connector contracts

Imports reviewed feature files from PR #108 (ba91c4f), PR #110 (6bab4af), and PR #111 (9756bb4) on the current privacy/MCP/provider stack. Original audit report preserved as a historical finding record. Audit regression expectations changed only to require the fixes rather than reproduce the gaps. Adapter hardening and benchmark source files are copied unchanged; their advanced typed contracts remain staging/unregistered until separately integrated.

- A-01: preserve 026_provider_catalog.sql; renumber the unreleased privacy review, attestation, dry-run attempt, exposure latch and provider evaluation migrations to 027–031 respectively. SQL contents unchanged. Prefix regression rejects all duplicates. 009 remains reserved; do not apply these renames to an already migrated production database.
- A-02: known-sensitive detection scans both normalized and bounded confusable forms of source and known value. Version egress-alpha-3. Never rewrite transmitted data.
- A-03: numeric release-review candidates now require at least five rows, resolved direct columns and the existing narrow simple compiled projection screen. Existing v1 review bindings fail closed via release-review-v2; repropose to obtain fresh evidence. A valid review is not authorization.
- A-04: explicitly detect the small-cap A example; still not general Unicode confusable detection.
- A-05: the staging-only workspace exposure latch implemented in PR #112 (now migration 030) allows only the first outcome to potentially pass; subsequent attempts are withheld; active cross-query privacy accounting and customer-data release are still disabled.

No main merge, production migration, live provider or real customer data. Independent adapter benchmarks are synthetic and live connector coverage depends on disposable CI services.
