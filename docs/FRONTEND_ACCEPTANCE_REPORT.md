# Frontend Acceptance Report

- **Date:** 2027-01-02 (`engine/rc-final-gates` off `ecf6c62`)
- **Visual identity:** Existing MORPHY CSS tokens, typography (`Syne` / `JetBrains Mono`), and layout classes preserved without redesign.
- **Navigation fix:** Added `#query`, `#privacy`, `#jobs`, `#federation`, and `#mcp` to `isWorkspaceHash` in `frontend/src/main.tsx` and initial `tab` resolution in `frontend/src/Workspace.tsx` so direct deep links resolve straight to the intended workspace tab.

## 1. Functional Surface Coverage

| Area | Component(s) | Status | Verification |
| --- | --- | --- | --- |
| Sign-up, sign-in, password recovery | `LoginPage.tsx` | Existing (preserved) | Type-checked & Vite built |
| Workspace creation, invites, roles, ownership transfer | `Workspace.tsx` | Existing (preserved) | Type-checked & Vite built |
| Database connection wizard (all 11 sources) | `ConnectWizard.tsx` | Updated with honest readiness status badges | Type-checked & Vite built; unverified sources remain disabled |
| Natural-language query workbench & SQL validation/execution | `LiveEngine.tsx`, `QueryWorkbench.tsx` | Existing (preserved) | Type-checked & Vite built |
| Saved queries, dashboards, charts, exports | `Library.tsx` | Existing (preserved) | Type-checked & Vite built |
| **Secure BYOK / AI provider settings** | `ProviderSettings.tsx` (new) | Implemented (admin-only, 5 hosted providers + Ollama note, explicit free-tier confirmation, probe, delete, 503 disabled state) | Type-checked & Vite built |
| **Privacy receipt & sensitivity viewer** | `PrivacyReceiptPanel.tsx` (new) | Implemented (masked categories, sanitized outbound payload, blocked ops, approvals, receipt ID/timestamp, SHA-256, preview check, conservative disclaimer) | Type-checked & Vite built |
| **Async jobs, human approvals & federation planner** | `GovernancePanel.tsx` (new) | Implemented (job status/cancel/export, release review inspect/revoke, PG–SQLite federation prepare/approve with explicit confirm) | Type-checked & Vite built |
| **MCP connection instructions** | `McpSetupPanel.tsx` (new) | Implemented (copyable stdio & Streamable HTTP templates, zero pre-filled secrets, 14-tool security matrix) | Type-checked & Vite built |
| Audit activity log | `Activity.tsx` | Existing (preserved) | Type-checked & Vite built |
| Cloudflare fail-closed `/api` gateway (PR #117) | `frontend/cloudflare/gateway.mjs` | Merged cleanly | **7/7 Node tests passed** |

## 2. Build & Security Checks

- `npm ci --no-audit --no-fund` → **146 packages installed**.
- `npm run build` (`tsc --noEmit && vite build`) → **Succeeded in 8.90s** (`2138 modules`, zero TypeScript errors).
- `node --test cloudflare/gateway.test.mjs` → **7 passed, 0 failed** (233.98 ms).
- `python frontend/tests/e2e/morphy_e2e.py` (real headless Google Chrome via Playwright against Vite + mocked loopback Supabase & `/api`) → **9/9 passed, 0 page errors** in 14s:
  - `auth`, `database_connections` (incl. disabled badges for DuckDB/ClickHouse/MongoDB/Snowflake/BigQuery + PG connect flow), `byok` (free-tier gate, save clears key input, probe, delete, 503 disabled fallback), `privacy_receipts` (`[REDACTED:email]`, `egress_content_blocked`, `withheld`), `job_execution` (`SUCCEEDED`, cancel), `exports` (parquet handle), `federation` (prepare + confirm approve), `mcp_setup`, and `mobile_viewport` (`390×844`).
- Zero `service_role` keys referenced anywhere in `frontend/src/`. `VITE_ENGINE_URL` defaults to same-origin `/api`.

## 3. Remaining Interactive Verification Gaps (External Dependencies)

1. Live browser E2E against a **real disposable staging Supabase + FastAPI backend** (email confirmation, OAuth, avatar Storage) awaits staging provisioning (current Playwright suite verifies all UI flows against mocked loopback Supabase & `/api` contracts).
2. Cloudflare Workers preview deployment (`wrangler deploy` on personal account) awaits account selection and staging `MORPHY_ENGINE_ORIGIN`.
3. Automated axe accessibility audit and visual screenshot diffing can be added after live staging startup.
