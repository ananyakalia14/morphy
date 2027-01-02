# Frontend Acceptance Report

- **Date:** 2027-01-02
- **Branch:** `engine/release-candidate-integration` (includes PR #117 Cloudflare hosting preview)
- **Visual identity:** Existing MORPHY CSS tokens, typography (`Syne` / `JetBrains Mono`), and layout classes preserved without redesign.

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
- `npm run build` (`tsc --noEmit && vite build`) → **Succeeded in 7.74s** (`2138 modules`, zero TypeScript errors).
- `node --test cloudflare/gateway.test.mjs` → **7 passed, 0 failed**.
- Zero `service_role` keys referenced anywhere in `frontend/src/`. `VITE_ENGINE_URL` defaults to same-origin `/api`.

## 3. Remaining Interactive Verification Gaps (External Dependencies)

1. Live browser E2E testing against a **disposable staging Supabase + FastAPI backend** (email confirmation, OAuth, avatar Storage, BYOK round-trip, privacy receipt rendering, federation approval flow) awaits SkyDive staging environment provisioning.
2. Cloudflare Workers preview deployment (`wrangler deploy` on personal account) awaits account selection and staging `MORPHY_ENGINE_ORIGIN`.
3. Automated Playwright desktop/mobile screenshots and axe accessibility audit require a running staging instance.
