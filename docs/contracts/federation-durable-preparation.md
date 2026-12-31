# Durable prepared federation snapshots (020)

Staging-only server-internal API. Preparation atomically stores a private AES-GCM
snapshot with an approval-specific derived key and approval/org/actor/two-source
identity binding. Old hash-only approvals cannot be loaded. Private snapshot
rows cascade on expiry cleanup, source deletion or approval removal. Preview
returns only the logical plan, approval ID, expiry and approved state, never
digests, ciphertext, credentials or sample rows. Approval is a separate explicit
actor action; it checks the decrypted snapshot and both current permissions,
credentials and grant revisions under the organization lock, charges mandatory
quota and calls the single-use approval transition. Reflection is repeated at
worker reauthorization, not by approval. No HTTP routes or dispatch yet.
Do not call approve_prepared automatically from a model; an authenticated
human-confirmation interface is a required future gate.
