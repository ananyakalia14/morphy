# Atomic staging federation enqueue (021)

The internal submitter accepts only an approval ID and a bounded idempotency
key. It reloads the server-owned sealed preparation and current two-source
authorization twice (before quota and inside the org-lock transaction).
A single transaction inserts the independently sealed typed job, both immutable
source rows, consumes the approval, validates the complete durable binding and
writes an audit event. A deferred DB constraint prevents partial commits.
Exact replay is scoped to the original actor, org, key and consumed approval;
other requests using the same key conflict, including legacy SQL jobs.
Replays recheck current permissions and cannot execute data.

Migration 021 relaxes the SQL-only insertion constraint for federation_v1
with the v2 key only; the original claim procedure still selects sql_v1.
There is no federation claim function or public HTTP route. Do not apply in
production or submit real workloads until the worker, lease fencing,
result authorization and staging acceptance gates are implemented. Enqueued
fixture jobs must be removed with their disposable workspace.
