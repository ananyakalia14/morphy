# Legacy SQL kind isolation (018)

Deploy migration 016 and 018 before this API/worker code in any isolated staging environment. Existing production remains unchanged and async features remain disabled.

SQL-only visibility predicate now filters the persisted kind, shared by job list/status/cancel and result/export/download. Legacy job authorization and worker reject non-SQL kinds before decrypting, opening adapters, or writing storage. The legacy enqueue function denies a replay colliding with a non-SQL job even with an identical request hash and primary source. No new kind may be enqueued under the existing migration 016 CHECK.

The live regression uses a rolled-back transaction to synthesize a typed result and export, checks the same SQL visibility and manifest paths used by HTTP routes, and verifies legacy replay denial. No new dispatcher or API route.