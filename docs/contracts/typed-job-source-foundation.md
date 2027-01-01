# Migration 016 — disabled typed-job source foundation

This migration is additive and intentionally SQL-only. Existing job payloads, AAD, result keys and idempotency semantics remain intact. New kind enqueue is blocked by an explicit database CHECK; legacy workers can claim only sql_v1 even if a later migration introduces other kinds.

Private job_sources uses composite tenant/kind/job and tenant/source foreign keys, immutable role/metadata, and a unique source per job. Future federation approval must bind the exact role-ordered rows. Deleting a single source row while its job exists is forbidden. Target deletion invalidates the whole linked job before the source FK check and uses existing manifest/retention cleanup. No public grants or policies. The synthetic SQL test temporarily relaxes the enqueue gate only inside a transaction that rolls back all DDL and fixtures; it proves cross-org/source denial, immutability, legacy-worker isolation and deletion of either source.

Still required before **any** non-SQL kind can be enqueued: durable source grant lifecycle and single-use approval, exact two-source atomic enqueue, two-read quota accounting, capability-aware worker claim and dispatch, all-source reauthorization and result access, explicit staged migrations and security review. Do not remove the SQL-only CHECK in production as a workaround.
