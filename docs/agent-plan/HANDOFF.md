# Start the three agents — copy-paste prompts, integration workflow

## First action by project owner
1. Review/merge this documentation PR into main. Open GitHub repository ananyakalia14/morphy; all agents use SAME latest main with docs/agent-plan/. The repo is public, do not paste tokens or customer data.
2. Give agents the prompts below. Give Antigravity and ChatGPT separate local worktrees/checkouts and feature branches. In Lovable confirm GitHub connection supports existing frontend/ and a safe web branch or separate export workflow; if not, use a separate Lovable project/preview then port only frontend code in a reviewed branch. Never grant Lovable direct main sync if it can overwrite backend. No need to buy compute or API credits.
3. First freeze contract & baseline: C runs P0-01/02/05, A runs P0-03, L runs P0-04. L can create visual concept using synthetic fixtures while P0-05 completes; implementation uses confirmed contract. Show owner the visual system first. Do not start three broad "build everything" jobs; one scoped PR per agent, task IDs in title.
4. Owner provides staging identity/source fixture and access approvals, not passwords in chat/git. Confirm P0 gate. Parallel P1 core UI/engine/CLI. Once P1 verified, start P2 model pipeline (local). Then follow roadmap dependencies.
5. At each checkpoint give ChatGPT PR links, test evidence, and any conflicts for review. Merge only passing PRs; after each merge everyone rebase/merge latest main into own branch without force pushing main. Do not ask agents to silently reconcile migrations/contracts. No standing background monitor implied.

## Prompt 1 — Lovable (paste)
> You are the frontend-only agent for MORPHY (GitHub ananyakalia14/morphy). Read AGENTS.md, docs/agent-plan/README.md, ROADMAP.md, LOVABLE.md, BACKEND.md, HANDOFF.md, docs/API.md and docs/DASHBOARDS.md. Start with P0-04 and P1-01. Verify your GitHub sync can target frontend/ only on web/revamp-foundation; if not, stop direct sync and produce an isolated design/export for a reviewed port. Preserve existing React/TypeScript/Vite and Supabase session workflows, existing hash URLs and API client. Do not modify backend, migrations, CLI, secrets, or deployment settings. Revamp the entire UI into an original, minimalist, editorial product inspired by Uber/Stripe clarity (not a copy): neutral palette, accessible typography, compact data workspace, GSAP motion, optional lazy WebGL on landing, restrained real-loading wordmark preloader with fallback and reduced motion. Use the detailed screen matrix and visual/performance acceptance in LOVABLE.md. First deliver the responsive landing, navigation/shell, sign-in/signup and labeled sample Explore design preview with screenshots at 390/768/1440 widths. Use synthetic fixtures, never fake live data. Don't invent endpoints; consume P0-05 contract. Build and test; show me the preview and submit a frontend-only PR to main. Stop after this task; list next tasks P1-02/03/04/07 and blockers. Owner will approve visual direction before full revamp.

## Prompt 2 — ChatGPT / Codex (paste)
> You are MORPHY integration lead and backend/security owner. GitHub ananyakalia14/morphy. Read AGENTS.md, README.md, docs/API.md, COMPLETION.md, VERIFICATION.md, docs/agent-plan/README.md, ROADMAP.md, BACKEND.md, MODELS.md, HANDOFF.md. Work on engine/contract-baseline from latest main. Start P0-01/02/05: inspect real code and migrations, generate current OpenAPI/fixture contract, map all Supabase RPC and UI/CLI callers, run CI tests and authorized staging smoke tests, classify gaps and preserve all existing Supabase records (historical orphan recovery separate). No destructive migrations or production inference; preserve hosted governed SQL/deterministic CSV path. Current auth, policy SQL compiler, pseudonyms, connector behavior and dashboard viewer policy are authoritative. Add accurate typed fixtures and contract docs, regression tests if needed, without breaking clients. Coordinate Antigravity's adapter/runtime ownership; do not overlap Lovable frontend files. Submit PR with SHA, routes, tests/skip reasons, evidence and next P1-05 tasks; stop before P2 until P0/P1 gates. Future phases: implement model/provider/retrieval/reranking pipeline locally using MODELS.md; own security, migrations, v2 routes and job/revocation rules; review other agents and release gates. Do not enable remote inference or spend money without approval.

## Prompt 3 — Antigravity (paste)
> You are MORPHY CLI and backend runtime/adapter agent. Repo ananyakalia14/morphy. Read AGENTS.md, cli/README.md, docs/API.md, docs/agent-plan/README.md, ROADMAP.md, BACKEND.md, ANTIGRAVITY.md, MODELS.md, HANDOFF.md. Start on cli/baseline-doctor from latest main, task P0-03. Audit actual CLI, test morphy/sq aliases, session and existing live/manual SQL/deterministic CSV flows against disposable source, local starter scripts and Ollama/Docker readiness. Preserve existing CLI and server contract. No real credentials in output, no breaking API changes, no migrations/security.py/frontend edits. Implement only small fixes clearly within CLI scope after baseline and coordinate P0-05 contract with ChatGPT. Produce test logs, documented limitations, PR and next P1-06. Later take scoped engine/adapter-protocol, worker runtime and result storage tasks as assigned, plus CLI parity with v2 once C freezes contract; never reimplement auth/policy. No production deploy or paid service without owner approval.

## Cross-agent handoff template
```
Task ID / owner:
Base SHA / branch:
What changed / files:
Contract changes (none or version + diff):
Dependencies / migration IDs:
Tests executed / results / skips:
Preview / PR:
Known limitations / risks:
Security & privacy checks:
Next task / handoff to:
Owner decision needed:
```
Use GitHub PRs as durable record. Add tests and fixture examples with each feature. Each agent reads latest version of docs/agent-plan, docs/API, AGENTS before implementation. C reviews cross-component compatibility. Agent may propose deviations via ADR (context, options, decision, consequences, migration/rollback); no unilateral API path or schema change.

## Contract & branch workflow
- Main integration; engine/<topic>, cli/<topic>, web/<topic>. Contract/migration changes C only, reviewed first; A/L consume contract with fixtures then real preview. Use GitHub required status checks if owner enables branch protection. Never force push main. Keep PR focused, no formatting entire repo or unrelated refactors. Commit only assigned files. 
- Suggested PR sequence: baseline contract → design shell/CLI parity/engine hardening → real UI flow PRs → local model provider/retrieval/reranker → catalog/migrations → adapter/worker/job routes → UI/CLI job integration → optional connectors/federation → release. Feature flags prevent premature consumer availability.
- Additive migrations after 008, with unique next number allocated by C, transaction and idempotent recovery strategy where appropriate, dry-run staging, backup, RLS, explicit approvals for prod; no editing old applied migration or deleting data.
- Every route change: Pydantic contract, request/response examples, OpenAPI, fixture, auth/policy validation, API errors, client test, docs. Backward compatible v1 path stays until planned migration and owner approval.
- CI merge checks: frontend npm ci/build, backend pytest, CLI aliases/test matrix and targeted integration, no secrets, no unreviewed dependency/licensing changes, screenshots and responsive/accessibility checks for UI, threat tests for policy changes. A failed or skipped critical integration means feature remains disabled/unverified. Use separate model opt-in tests, no automatic production dependency. Test only disposable data. 
- Release decision checklist: staging confirmation, recovery backup, security denial suite, migration review, performance and model metrics, preview review, no critical/high unresolved security issues, rollback and monitoring readiness; owner authorizes production updates. Existing domain/Vercel deployment is not changed by this docs PR. 

## First week target
| Time | ChatGPT | Lovable | Antigravity |
|---|---|---|---|
| Day 1 | P0 baseline, contract | P0 audit, design exploration | P0 CLI/run environment |
| Days 2–3 | contract/identity regression, staging fixtures | P1 shell/landing/login preview | CLI session and local readiness |
| Days 4–5 | P1 auth/permission test and review | onboarding/sources/workbench after contract | parity tests, command diagnostics |
| Days 6–7 | end-to-end integration gate | saved queries/governance/team/dashboard baseline | CLI consistency and evidence |
Dates are illustrative. Verify every gate before next phase, not calendar promises.

## Definition of done for whole system
User can create account/workspace, connect or import an allowed source, configure user/role access, explore only permitted schema, ask supported questions or write SQL, inspect validated draft, explicitly run, see bounded accurate results, save/share definitions and view charts under current viewer policy; stable CLI equivalent; model locally evaluated; optional worker/durable results/federation on approved infrastructure with independent safety and failure tests; observable, recoverable, documented and accessible. "Complete" differs by release tier: MVP (P1/P2), collaborative (P3), async (P4), enterprise (P5); P6 release gate applies to each. Do not market later features until deployed/verified.
