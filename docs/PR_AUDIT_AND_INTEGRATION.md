# PR Audit and Release Integration Classification

- **Audited:** 2027-01-02 against `origin/engine/morphy-backend-privacy-mvp-rc` (PR #116 @ `d565b56`)
- **Total open PRs audited:** 56
- **Integration branch:** `engine/release-candidate-integration` (branched from PR #116)
- **Migration chain verified:** `001`–`008` preserved, **`009` reserved**, `010`–`031` consecutive and unique.

## 1. Consolidated into PR #116 (43 PRs — do NOT merge separately)

| PR Range / Numbers | Status | Notes |
| --- | --- | --- |
| `#54`, `#60`–`#64` | Incorporated (ancestor of #116) | ClickHouse adapter, MongoDB contract & adapter, federation logical plan/executor/PG–SQLite bridge. |
| `#70`–`#72`, `#74`–`#86` | Incorporated (ancestor of #116) | Full typed federation staging lifecycle & migrations `016`–`023`. |
| `#87`–`#89`, `#92`, `#94`–`#95`, `#97`–`#98`, `#100`, `#102`–`#107`, `#109`, `#112`–`#116` | Incorporated (ancestor of #116) | Free-provider benchmark, local MCP alpha, BYOK settings (`024`), privacy egress/literals/previews/receipts (`025`), Gemini/NVIDIA catalog (`026`), review/attestation/gate/latch/evaluation (`027`–`031`), scoped MCP discovery/search, PR #115 consolidation. |
| `#91` (`engine/sensitivity-classifier`) | Incorporated (cherry-picked into #115/#116) | 8/8 file blobs match #116. |
| `#99` (`engine/sql-output-lineage`) | Incorporated (cherry-picked into #115/#116) | 4/4 file blobs match #116. |
| `#108` (`engine/connector-hardening-contracts`) | Incorporated (cherry-picked into #115/#116) | 7/8 blobs identical; `docs/CONNECTOR_INTEGRATION_READINESS_MATRIX.md` updated in #115. |
| `#110` (`test/adversarial-privacy-pr107`) | Incorporated (cherry-picked into #115/#116) | 1/2 blobs identical; test expectations updated in #115 to assert remediated behavior. |
| `#111` (`engine/connector-perf-benchmarks`) | Incorporated (cherry-picked into #115/#116) | 2/2 file blobs match #116. |

## 2. Independent PRs Integrated into `engine/release-candidate-integration` (5 PRs)

| PR | Branch | Disposition |
| --- | --- | --- |
| `#117` | `engine/cloudflare-hosting-preview` | **Merged cleanly** (zero conflicts): Cloudflare Workers Static Assets + fail-closed `/api` gateway + CI workflow. |
| `#96` | `sdk/typed-client-interfaces` | **Imported and expanded**: Python & TypeScript SDKs upgraded to full v2 parity (all 5 hosted providers, privacy receipts, federation, MCP validation) with unit tests. |
| `#93` | `engine/benchmark-suite` | **Imported and expanded**: offline benchmark suite + 6-provider mocked AI evaluation harness across all required SQL/safety categories. |
| `#90` | `test/mcp-cli-interop` | **Imported and updated**: MCP stdio interop suite, synthetic engine fixture, CLI v2 compat tests, and client setup docs. |
| `#101` | `test/adversarial-privacy-audit` | **Imported and adapted**: historical audit report preserved; adversarial assertions verify remediations F-01 through F-06 hold. |

## 3. Superseded / Deferred Open PRs (3 PRs — left out of RC)

| PR | Branch | Classification | Reason |
| --- | --- | --- | --- |
| `#22` | `engine/local-duckdb` | **Superseded** | Replaced by `backend/app/engine/adapters/duckdb.py` already in `main` and #116. Recommend closing without merge. |
| `#23` | `engine/platform-operations` | **Independent / Deferred** | Adds `migrations/008_platform_operations.sql`, which collides with `008_restore_missing_control_plane.sql` on `main`. Requires renumbering (`009` remains reserved unless owner reassigns) and separate review of staff MFA ops. |
| `#24` | `web/morphy-motion` | **Superseded** | Superseded by `web/visual-direction-v2` (#28) already merged into `main`. Recommend closing without merge. |

## 4. Merge & Safety Compliance

- No PR was merged into `main`.
- No production database or Supabase project was modified.
- Migration `009` remains reserved.
- All staging/unverified features default to OFF.
