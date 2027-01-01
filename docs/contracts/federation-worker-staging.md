# Dedicated staging federation worker (022)

A separate claim function targets only federation_v1, with a consumed
approval. The original SQL claim/worker remain SQL-only by default. The
explicit FederationJobWorker subclass is available for disposable staging;
it is not registered in the production daemon or API. It uses the existing
heartbeat, cancellation, lease fencing, reservation, encrypted result
storage, reconciliation and durable cleanup lifecycle. The shared attempt
deadline bounds reservation, upload and publication; timeout on uncertain
publication still reconciles the manifest before deleting an artifact.
At publication the worker rechecks the real lease, sealed envelope, exact
source rows, approved join and both current source policies under the org
lock in the same transaction as fenced publication. The live test covers
real claim, encrypted artifact round trip, existing SQL-worker isolation,
and grant revocation after upload. No public federation result or export
endpoints, production daemon wiring or external adapters are enabled.
