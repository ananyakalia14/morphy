# Fenced federation attempt execution

Internal staging fixture service only. Loads the real running job and lease
under the organization lock, verifies the v2 sealed snapshot, exact two-source
rows and consumed approval, then rechecks both current policies and credential
bindings. A stale worker identity/epoch, revoked grant or cancellation denies
the attempt. Mandatory two-unit attempt quota applies before reflection.
A shared monotonic deadline spans the initial verification, reflection,
bridge reads and final verification. The bridge compares each actual reflected
schema and compiled projection hash to the sealed snapshot before reading rows.
Execution returns a bounded in-memory result and remaining deadline only to
trusted code. There is no public route, claim function or result publication.
The next worker integration must preserve the deadline through result upload
and call verify_fenced_snapshot inside the transaction publishing the fenced
reservation. Production deployment remains disabled.
