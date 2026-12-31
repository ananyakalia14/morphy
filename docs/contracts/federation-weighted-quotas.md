# Weighted federation quotas (019)

Additive extension of the existing actor/org durable UTC fixed-window limiter. Preparation and execution attempt each consume two units for two sources. Approval and submit consume one unit each. The initial conservative actor/org thresholds are separate from SQL categories, with both minute and daily limits; no existing counters are reset. Denied operations charge neither scope, even at odd remaining capacity. Enforcement for federation is mandatory regardless of the legacy quota toggle.

These limits are provisional defaults for isolated staging, not a capacity measurement. No routes/dispatch have been enabled. Future preparation must call the quota gate before any reflection; every execution attempt/retry charges before reading either source; approval/submit operations charge before processing. A separate bounded concurrency/worker capability contract is still required.
