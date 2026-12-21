# MORPHY 2.0 — Agentic delivery plan
**Version:** 1.0 • 2026-12-21 • Proposed roadmap, not a deployment claim  
**Baseline:** main @ 61558f2f1bbcd55dfb949750e6754052c97ea97d  
**Product:** governed natural-language analytics workspace; web, CLI and safe multi-source data execution.

## Start here
- [Master roadmap & task register](ROADMAP.md): phases, owners, dependencies, exit gates, ordering.
- [Architecture and backend LLD](BACKEND.md): current/target topology, routes and schemas, state machines, security, deployments.
- [Model engineering & evaluation](MODELS.md): 3 core models, 2 optional capabilities, free local setup, evaluation and rollout.
- [Visual direction v2: six-site audit, brand, art direction and delivery gates](VISUAL_DIRECTION.md) — mandatory creative reference; [interactive design lab](design-lab.html).
- [Lovable UI brief](LOVABLE.md): new visual direction, screen matrix, GSAP/WebGL scope, real data and acceptance.
- [Antigravity engineering brief](ANTIGRAVITY.md): CLI, worker/runtime, connectors, contract integration.
- [Agent handoff prompts & release rules](HANDOFF.md): copy-paste prompts, worktree/PR boundaries and first-week sequence.
- [Editable HLD/LLD in Lucidchart](https://lucid.app/lucidchart/6d3b8aa2-7081-44ba-bfe7-71a79a1afdf1/edit?referringApp=chatgpt): five architecture pages.
- Existing contracts remain normative until versioned replacements land: [API](../API.md), [dashboards](../DASHBOARDS.md), [evaluation](../EVALUATION.md), [AGENTS](../../AGENTS.md), [contributing](../../CONTRIBUTING.md).

## Decisions and non-goals
1. No fresh rewrite. Preserve existing verified authorization, encrypted sources, database adapters, CLI and repaired Supabase control plane. Preserve orphan/historical records; do not fabricate organizations or metadata. Provide fresh-workspace onboarding; owner-led reconciliation separately.
2. Existing hosted experience remains usable without inference: manual governed SQL and deterministic CSV templates. Ollama stays local/dev-only by default. A private/customer-hosted inference service is optional in the target architecture. Remote model egress requires explicit product/security approval, secrets and network review.
3. Three core model roles (generator, retriever, reranker); two optional ML capabilities (PII and intent). First implement lower-resource defaults and benchmark; no pretraining, paid APIs or production GPU purchases required to start. No claims of benchmark scores without runs.
4. UI: original Form Follows Data creative direction, combining editorial scale, cinematic data sculpture, purposeful interactive stages, warm paper/ink and restrained workspace design. See VISUAL_DIRECTION.md for the superseding six-reference audit and logo rights gate. Preserve all working routes and contracts; no forced preloader, no copied assets.
5. Only ChatGPT owns shared backend authorization, API contracts and migrations; Antigravity co-develops backend runtime/connector modules and owns CLI. Lovable owns frontend only. Contracts before consumers. Owner approves production/destructive/data-related changes.
6. Public repo: no tokens, customer data, DB credentials, raw query results or private environment variables in code/docs/tests. Model artifacts and datasets stay out of git. Synthetic fixtures only.
7. Target architecture is modular monolith first, not a premature microservices rewrite. Persistent workers introduced when async execution is required; federation only after single-source correctness and isolation.

## Ownership
| Agent | Primary scope | Never modify unilaterally |
|---|---|---|
| ChatGPT / Codex (integration lead) | backend/app/engine/api.py, security.py, config.py, nl2sql.py, retrieval.py, cache.py, migrations/, API & contract docs, security tests | Lovable/CLI work without coordinated PR; production data |
| Antigravity | cli/, backend runtime/worker/adapter modules assigned in roadmap, worker integration tests | authorization, migrations, route signatures, frontend without contract review |
| Lovable | frontend/, scoped public assets and UI tests | backend/, migrations/, cli/, deployment credentials, RLS rules, production DB |
| Project owner | feature priorities, GitHub access, environment, source allowlists, rollout and budget | approves gates, reviews demo and data recovery |

## Repository evidence and known gaps
- Existing React 19 / TypeScript / Vite app: frontend/src/main.tsx hash routing; Landing, LoginPage, Workspace, LiveEngine, ConnectWizard, QueryWorkbench, Library, Activity. Repository frontend README is an old design guide: this plan supersedes its visual direction only.
- FastAPI backend: backend/app/main.py sample routes, engine/api.py live routes, security.py SQLGlot compiler/crypto, postgres.py/mysql.py/imported.py adapters, nl2sql.py pseudonyms/model, retrieval.py vectors, cache.py and vector_search.py Redis. audit_worker.py exists.
- Migrations 001–008; 008 restores missing profiles, organizations and target_databases. Historical orphan reconciliation is NOT completed by this plan.
- Existing CLI uses OS keyring, Supabase sessions, source commands, saved queries, dashboard, prompt-toolkit; don't rebuild based on stale intro text in cli/README.md.
- Existing README/COMPLETION/VERIFICATION differ in dates and evidence. P0 reruns actual tests and hosted smoke tests; do not treat historical verification as fresh evidence.
- Missing/incomplete: robust onboarding E2E, full UI/accessibility, connection diagnostics, chart configuration, typed contracts, job lifecycle/cancellation, broader catalog, optional reranker, production Redis/monitoring/rotation, formal model tests, persistent workers, federation/new connectors, release and recovery exercises.
