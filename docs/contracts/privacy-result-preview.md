# External result privacy preview (staging alpha)

Existing result reads and exports are unchanged. A separate staging-only route
`GET /api/v2/jobs/{job_id}/privacy-preview?org_id={org_id}` uses the same
actor/org manifest visibility, result-read quota, job reauthorization, artifact
integrity and final locked policy checks as the normal result route. It audits
`job.result_privacy_preview`. Requires existing jobs/results flags plus
`MORPHY_RESULT_PREVIEW_STAGING=1`; unavailable on Vercel. Do not enable on
production. No MCP tool invokes this route yet.

The route currently releases no real data: it has no trusted output-lineage or
classification approval source. It returns the same constant
`{"status":"withheld","columns":[],"rows":[]}` for every valid authorized
artifact, without original labels, row counts, null patterns or raw hashes.
The response uses private/no-store headers; X-Morphy-Privacy-Policy identifies
the projection version and X-Morphy-Privacy-SHA256 hashes the exact response
body (not the underlying result). These are runtime integrity metadata, not
a signed/tamper-evident durable receipt.

The pure projection contract supports explicitly approved numeric positions
only when a trusted policy separately approves row cardinality. Positions are
not inferred from labels; unapproved columns are omitted, released labels
are generic, and invalid/non-numeric/candidate-identifier cells withhold the
entire preview. No request parameter or agent can configure these approvals.
Tests use synthetic data. Numeric approval is not a privacy guarantee:
aggregation leakage, differencing and sensitive metrics still need explicit
policy and human review. Future integration must bind classification to
verified output lineage, job/tenant and current policy revision; never pass
user or model-provided labels/allowlists as trusted classifications.

No new migration, hosted provider, agent execution permission or raw result
egress is enabled.

## Durable preview receipts (stacked draft)

Migration 025 creates a private, RLS-enabled table with no public/anon/authenticated/service_role grants. After final locked authorization, the server records a metadata-only prepared-response receipt, deduplicated per actor, job, artifact epoch, policy and safe-body digest. The preview includes X-Morphy-Privacy-Receipt-ID. `GET /api/v2/jobs/{job_id}/privacy-receipts/{receipt_id}?org_id=...` reauthorizes the same result and requires the original receipt actor; mismatches and revoked/expired access are denied. Deleting the result manifest, job or actor cascades receipt deletion. No raw SQL, question, cell, column label or original artifact hash is stored. A receipt confirms response preparation, not delivery, anonymity or tamper-evidence. Staging gate remains off.
