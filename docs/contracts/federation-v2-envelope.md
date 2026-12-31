# Federation typed encrypted envelope — offline foundation

This implements the sealed v2 envelope primitive from federation-v1 §4, without a queue or API integration. **Do not enable federation or MongoDB through this primitive.**

- Only `federation_v1` is accepted; SQL keeps the existing v1 codec with no fallback. Mongo remains reserved and unavailable.
- A server-allocated job UUID, org, actor, kind, primary and role-ordered source UUIDs are bound to AES-256-GCM AAD. HKDF has a distinct v2 federation purpose; random 96-bit nonce per envelope. Ciphertext capped at 128 KiB.
- Validated immutable snapshots contain only typed logical input, source identity, PostgreSQL pinned schema (SQLite uses null), versioned grant, policy/schema/compiled plan digests, credential fingerprint and compiler version. No URI, credential, raw SQL or source rows.
- Domain-separated snapshot, policy-vector and schema-vector hashes bind source order and grant revision. The snapshot digest can be computed before allocation of a job ID for approval; the envelope AAD binds the subsequently allocated job ID.
- Strict canonical ASCII JSON with duplicate-key, unknown-field, unsupported-kind/version and malformed-input rejection after authenticated decryption. Tests exercise tamper, cross-org/actor/job/source substitution, legacy version, bounds, canonical encoding and malformed snapshots.

This is **structural validation only**, not proof of authorization or approval. The next migration must add private immutable source rows and a safe whole-job invalidation/cleanup trigger, then implement single-use durable approval, kind-aware claim and all-source reauthorization, atomic enqueue and quotas. Unknown job kinds must remain unclaimable by older workers. No API/register/worker changes, no migration 016, no production enablement are included here.
