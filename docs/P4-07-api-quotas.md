# P4-07: Authenticated request and organization quotas

Migrations 014 and 015 are additive and leaves the feature off until `MORPHY_QUOTAS_ENABLED=1` is explicitly set. Apply migrations on a disposable control plane first; do not enable production until CI, load test and owner sign-off.

| Operation | Actor/min | Org/min | Actor/UTC day | Org/UTC day |
| --- | ---: | ---: | ---: | ---: |
| SQL query (including panel render) | 30 | 120 | 500 | 2000 |
| Generation (including deterministic CSV) | 6 | 24 | 100 | 400 |
| Async job submission | 10 | 40 | 200 | 800 |
| Result read | 40 | 160 | 1000 | 4000 |
| Export creation and download (shared) | 10 | 40 | 100 | 400 |
| Schema reflection | 20 | 80 | 250 | 1000 |
| Connection verification | 4 | 12 | 40 | 120 |
| CSV / Parquet import | 4 | 16 | 60 | 240 |

Limits are proposed local/staging defaults, not customer subscription entitlements. Both minute and UTC-day counters are charged atomically for an authorized request before expensive query, model, preparation or storage work. A failed/aborted attempt counts; duplicate idempotent job requests also count against request capacity (but cannot create duplicate jobs). Worker retries do not consume request quota. Operations are isolated by organization and authenticated actor; no client can choose the operation or invoke the private function. Dedicated transaction-scoped advisory locks prevent parallel oversubscription. Counter rows roll over in place and cascade with tenant/auth-user removal.

A denial returns HTTP 429 with bounded Retry-After; a quota backend failure returns generic 503 (fail closed when enabled). No raw SQL, questions, credentials, user-visible quota internals or tokens are stored. Existing checks and reauthorization remain authoritative. Disabled mode performs no quota DB call.

This is request-frequency enforcement, not worker concurrency, token billing, upload limits or a network-level denial-of-service firewall. Fixed windows allow bursts near boundaries. Migration 015 extends the same counters for admin connection checks, imports and metadata reflection. Import authorizes before reading the body, then rechecks under its original write transaction; connection preauthorizes when quotas are enabled. The preauthorization transaction closes before quota charging, avoiding self-deadlock. Inexpensive status polling, global ingress and byte-based throttling remain outside this scope. Separate global concurrency and ingress controls are follow-ups. The worker-runtime branch owns worker capacity and load telemetry.

Tests cover private grants, concurrent request caps, cross-organization/action isolation, rollover/day limits, fail-closed errors, and quota placement before expensive work. The GitHub SQL-policy job runs the real PostgreSQL test. No migration or environment change is made on production by this PR.
