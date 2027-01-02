# Advisory privacy assessment integration

The classifier and SQL lineage modules are imported unchanged from Antigravity's reviewed PR #91 (d065e3475507dc72fb143c06bdf4e8d09165826b) and PR #99 (828132016b09b47223825d4ff279906599d3304e), including their synthetic fixtures and tests.

Protected result preview now optionally assesses the exact governed, compiled SQL and reflected schema snapshot used to reauthorize the stored job. No sampling, provider calls, extra database queries, user-supplied overrides, or changes to the plan hash. Schema and SQL size limits, case-fold collisions, unsupported lineage, and failures yield unavailable/incomplete advisory metadata.

The report is transient, private, not logged or returned, and contains only ordinal/category/cardinality indicators. It is not an approval. All live previews remain the identical withheld envelope, even for complete NONE reports or mismatched result shape. The existing receipt and audit contracts are unchanged. A separate reviewed policy authorizing output positions and cardinality (including indirect inference through filters and grouping) is required before release. No production flags or migrations are changed.
