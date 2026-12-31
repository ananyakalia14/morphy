# Internal federation preparation and reauthorization

Staging-only code; no public route, worker dispatch, or production migration is enabled.
Set MORPHY_FEDERATION_STAGING=1 only in a disposable environment; Vercel is denied.
Both sources are checked against current membership, query permission, positive projections,
opt-in grant revisions and permitted local fixture adapters before reflection. Durable quotas
charge two units to both tenant and actor before source reflection. Compiled projections,
schema, policy and credential fingerprints are bound to a server-only snapshot, followed by
a second organization-locked metadata check before preparation or reauthorization returns.

The approval row persists the digest, not the full snapshot. An external sanitized preview,
durable sealed snapshot storage, approval and atomic enqueue routes, worker kind dispatch,
job-source binding validation and lease/publication fencing remain required. The reauthorization
function does not prove approval consumption or execute source reads; its deadline covers
reauthorization only. A future worker must carry one deadline across reauthorization,
execution and bounded result publication, and compare the exact compiled plans used in reads.
Never serialize trusted bindings or credential metadata. Do not enable typed queue insertion
until those gates and independent security tests are complete.
