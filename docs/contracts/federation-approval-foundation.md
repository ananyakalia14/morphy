# Federation approval and grant foundation (017)

No federation API or worker execution is enabled. Migration 016 still forbids non-SQL jobs. Private server-owned store only.

- Grant administration uses the existing org ADMIN lock and explicit source/table/join-column allowlist. Only PostgreSQL and SQLite are eligible. Revision increases on every mutation; revocation and re-enablement cannot restore a stale approval.
- Preparation requires live membership, query role, join-column permission and both current grant revisions; stores an opaque UUID, snapshot digest, identifier metadata and at most five-minute expiry. No SQL, raw credential or source rows. Max 20 active unused preparations per actor/org, with bounded expired cleanup.
- Explicit approval checks actor, org, current grants, snapshot digest and expiration under org and row locks. Repeated approval is denied.
- Consumption is internal, requires a queued federation v2 job and exactly two matching immutable source rows. The service must lock the approval, independently recheck all policy/credential/schema/compiled-plan fingerprints, and insert sealed job and source rows in the same transaction before consuming. Failure rolls everything back. Idempotent replay handling remains an enqueue responsibility.
- No public endpoint or new worker dispatch. Current SQL-only constraint must remain until all-source reauthorization, quotas, kind-aware runtime and result access are implemented. No production migration.
- Local disposable PostgreSQL: migrations 001–008/010–017 and seven SQL suites passed. CI adds a concurrent live approval/revocation test.
