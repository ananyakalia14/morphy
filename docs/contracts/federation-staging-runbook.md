# Disposable staging federation worker launch

Default worker remains SQL-only. For a disposable migrated local database
(001–008, 010–022), configure the same private control DSN, encryption key,
result root and independent result key on API and worker. Existing
MORPHY_JOBS_ENABLED and MORPHY_RESULTS_ENABLED must be 1. Explicitly set
MORPHY_FEDERATION_STAGING=1 only in the isolated environment; do not set
it on Vercel or production.

From backend:
```
python -m app.engine.jobs --kind federation --healthcheck
python -m app.engine.jobs --kind federation --once
```

The healthcheck verifies the private volume and required table/function
presence, including the dedicated federation claim and complete-enqueue
constraint function. It does not validate the real permissions of an
external database or prove readiness for production. For a local persistent
fixture loop, omit --once. Start retention separately as in the existing
worker operations guide. An explicit human preview/approval interaction
must precede submission. Test with synthetic disposable data, verify both
sources, encrypted result, cancellation, revocation and CSV/Parquet
exports. Stop workers and discard the fixture data after testing.
