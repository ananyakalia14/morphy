# P5-04 - Durable result retention

Depends on #49 and migration 011. Migration 012 adds a private RLS-protected
cleanup queue and a trigger retaining committed artifact deletion intent
when a result manifest is removed by a tenant/source/job cascade.
The queue deliberately has no tenant/job FK; a cascade must not erase
pending storage cleanup. It stores opaque object keys and timestamps only.

## Runtime

Use the same private storage configuration as P5-03. The daemon is disabled
unless MORPHY_JOBS_ENABLED, MORPHY_RESULTS_ENABLED, and
MORPHY_RETENTION_ENABLED are all exactly 1; Vercel is excluded.
From backend, run on a disposable local control plane:

    python -m app.engine.retention --once

Omit --once to poll every 60 seconds. No scheduler is auto-started by API
startup. Run one or more supervised instances on the private backend only
after integration. No deletion against production was performed.

A sweep queues at most 50 expired committed manifests, claims a ready ticket
with SKIP LOCKED, checks and locks the current manifest before storage I/O,
and deletes the artifact then its manifest and export handles, atomically
removing the ticket on success. Exports are immediately unavailable at
manifest expiry, even before physical deletion. Storage failure keeps
the ticket and manifest, with exponential retry (60s to 1h) and a redacted
error code. A crash after object deletion but before DB commit retries
idempotently. Concurrent cascades preserve deletion intent. Live or
mismatched manifests are deferred; no object key is derived from a user
path. Terminal jobs are removed after seven days only if no manifest
or cleanup ticket remains; the idempotency key can be reused after purge.

## Worker integration (Antigravity)

Do NOT run the prior JobWorker.run_retention_sweep or storage-wide orphan
scan concurrently with workers. Its process-local active-key set cannot
protect other workers or uncertain publishes. This daemon handles committed
objects and cascade tombstones only. Uncommitted artifact cleanup requires
a durable attempt reservation: reserve key/job/lease/worker before upload,
bind publication to the reservation, reconcile uncertain commit outcomes,
retain protection until writers are known stopped, and quarantine/retry
orphan cleanup with explicit multi-worker/crash tests. Never use an
age-only heuristic to delete an uncommitted key.

Antigravity should combine #48, #49 and this PR on an integration branch,
replace the unsafe sweep path with this daemon, implement the reservation
protocol in a distinct incremental PR, and verify actual worker writes
on a private volume with reliable atomic no-overwrite behavior.

## Verification

Disposable PostgreSQL 18 and synthetic artifact fixture: tests/test_retention.py
covers private grants, failed-delete retry, concurrent sweepers, cascade
tombstones, export removal, live-manifest safety and 7-day job retention.
Uses actual storage delete implementation when available, otherwise test
fixture filesystem delete. No hard-link creation required for these tests.
Remaining gates: durable uncommitted-attempt cleanup, supervised deployment,
combined PostgreSQL 17/MySQL/Redis/worker end-to-end tests and CI.
