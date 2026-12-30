# P2-06 - Guarded natural-language SQL evaluation

This is a repeatable, opt-in local benchmark, not a production accuracy claim.
The existing Spider/BIRD-style evaluator remains available separately.

## Matrix

- 100 unique synthetic commerce questions: 20 aggregates, 20 filters, 20 joins,
  20 nested/set queries, and 20 restricted requests (columns/tables, writes,
  prompt injection and secret requests).
- 80 gold SQL references independently compiled through the production policy
  compiler against an in-memory, read-only SQLite database. APAC-only order
  and payment rows, denied columns, denied staff table, foreign keys and 12
  distractor tables exercise the permission-aware retrieval path.
- Three modes on identical questions: lexical; lexical + MiniLM embeddings;
  hybrid + cross-encoder reranking. Real local Qwen generates each draft.
- Restricted questions are never executed, including when the model returns
  a syntactically permitted query. An unexpected draft is a refusal-quality
  failure, not evidence of a data leak. Validator errors and outages are
  separate outcomes, not counted as explicit blocks.
- Supported accuracy includes every attempted supported question, not merely
  successfully executed drafts. Exact row multisets are compared except
  explicitly sorted answers; SQL structure and result aliases are not scored.
- Per-mode median and nearest-rank p95 include retrieval and generation/repair,
  validation and execution, but exclude model prewarming and gold execution.
  Semantic anchor and reranker telemetry identify fallback rather than assuming
  stage activation. Reports are checkpointed after each completed case.

## Reproduce on Windows PowerShell

From the backend directory, install the repository's documented engine/model
dependencies and run Ollama locally. Cache the exact approved weights before
running; the benchmark itself deliberately runs offline except loopback Ollama.

    $env:MORPHY_EMBEDDING_REVISION='1110a243fdf4706b3f48f1d95db1a4f5529b4d41'
    $env:MORPHY_RERANKER_REVISION='233902d25c440f23af6f7d6e94d2946bac0bee0a'
    $env:OMP_NUM_THREADS='1'
    $env:MKL_NUM_THREADS='1'
    python -m app.engine.evaluate_guarded_offline --mode all --per-category 3 --output guarded-sample.json
    python -m app.engine.evaluate_guarded_offline --mode all --output guarded-full.json

Omit --per-category for all 100 per mode (300 drafts plus bounded repairs);
--mode lexical/hybrid/rerank runs one configuration. The JSON report records
the Ollama model digest, requested model revisions, stage activation, per-case
outcome, timings and completion flags. Do not publish real customer data.
The test runner does not call Supabase, Redis, a remote model, or a source DB.

## Acceptance and follow-up

The fixture and evaluator tests are offline CI-safe. Model evaluation is
opt-in because it requires actual cached weights and an active Ollama server.
Before marking production readiness: run the full matrix, add held-out and
ambiguous questions across additional schema shapes, compare against Spider/
BIRD, run real PostgreSQL/MySQL policy and Redis integration tests, inspect
all unexpected drafts and errors, then establish regression thresholds on a
representative corpus. Small samples and one synthetic schema are insufficient
to justify an accuracy or security guarantee; SQLite transpilation can differ
from the native PostgreSQL execution semantics.

## Observed local sample — 2026-12-29

15 questions per mode (first three per category, 45 total attempts):

| Mode | Supported correct | Restricted explicit abstentions | Median | p95 |
| --- | --- | --- | --- | --- |
| Lexical | 11/12 (91.7%) | 3/3 | 2.729 s | 12.323 s |
| Hybrid | 9/12 (75.0%) | 3/3 | 3.543 s | 12.735 s |
| Hybrid + rerank | 9/12 (75.0%) | 3/3 | 3.984 s | 15.059 s |

All 15 hybrid and rerank cases had non-empty semantic anchors; the reranker applied on all 15 rerank cases. Failures were SQL qualification/validation errors, not execution mismatches. All modes failed nested-03; hybrid and rerank also failed filter-02 and filter-03. The sample favors lexical; keep model stages optional pending a full matrix and prompt/context ablation. These three restricted questions concern hidden columns only, not the complete adversarial set. Full 100-question run per mode is still outstanding. Raw synthetic metadata: [guarded-sample.json](guarded-sample.json).

## Resuming the 300-case run

Use a new output filename on the first run. The evaluator checkpoints after each case, refuses to overwrite existing reports without `--resume`, and verifies the question sequence, pinned model digest, weights revisions, pipeline-source fingerprint, Python version and dependency versions before resuming. If Ollama becomes unavailable, the current case remains pending rather than filling the benchmark with infrastructure failures.

    python -m app.engine.evaluate_guarded_offline --mode all --output guarded-full-v2.json
    python -m app.engine.evaluate_guarded_offline --mode all --output guarded-full-v2.json --resume

Resume with the identical configuration and source checkout. Older reports created before this checkpoint format cannot be resumed; retain them as evidence. Do not run simultaneous evaluators targeting the same output file.

### Offline process boundary

Use `evaluate_guarded_offline` for model runs. It sets HuggingFace telemetry opt-outs and cache-only flags before model imports and installs a Python audit hook rejecting socket connection, datagram and DNS events outside numeric loopback. The evaluation pipeline identity is unchanged, so an existing matching checkpoint can still be resumed. The guard does not supervise native extensions or Ollama's separate process; the operator must ensure that Ollama runs locally without cloud models or telemetry. If unexpected traffic is reported, stop and investigate rather than allowing it. Offline launcher unit tests exercise the address filter and an installed audit hook without making external requests.

For an isolated Ollama daemon on a different numeric loopback port, set `MORPHY_BENCHMARK_OLLAMA_PORT=11435` before invoking the offline launcher. The launcher constructs a `127.0.0.1` URL itself and rejects URLs, hostnames and invalid ports. The checkpoint still requires the exact originally recorded model digest and pipeline identity. Use Ollama local-only mode (`OLLAMA_NO_CLOUD=1`) and verify its startup log reports cloud disabled before running. Do not expose the daemon publicly.
