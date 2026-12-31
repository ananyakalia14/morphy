# Typed job invalidation on approval deletion

Migration 023 links approval deletion to the existing job and result retention
lifecycle. In particular, revoking a workspace membership cascades to the
actor's approvals; consumed approvals now delete the matching federation job
and thereby trigger the existing encrypted artifact cleanup queue. The trigger
is a no-op for unconsumed approvals or an approval already being deleted by a
job FK cascade. No legacy SQL jobs are touched. The disposable integration
test removes membership after a successful encrypted result and verifies the
job, both source rows, prepared snapshot and private manifest are invalidated
and the object receives a cleanup ticket. This is staging migration only.
