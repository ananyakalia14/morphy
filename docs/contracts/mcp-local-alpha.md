# MORPHY local MCP alpha (stdio)

This is the first small client-facing MCP slice. It does not execute SQL,
connect directly to target databases, bypass permissions, or expose raw results.
The server runs locally over stdio only with optional official MCP Python SDK
2.x. It forwards the ordinary user's Supabase access token to the existing
loopback engine; the existing engine authenticates and authorizes every call.
Operator configures a fixed allowlist of source UUIDs; both allowlist and
backend permissions apply. No token or arbitrary URL is a tool argument.

Install from backend with python -m pip install -r requirements-mcp.txt.
Set MORPHY_MCP_LOCAL_ENABLED=1, MORPHY_MCP_ENGINE_URL=http://127.0.0.1:8000,
MORPHY_MCP_SOURCE_IDS to comma-separated approved fixture source UUIDs, and
MORPHY_MCP_USER_TOKEN to a current ordinary test-user access token in a
private shell/client environment. Never commit a token in client configs.
Run python -m app.mcp_server from backend as the MCP client subprocess.
Credentials expire normally; there is no refresh or remote OAuth in alpha.
An MCP host may send returned schema/drafts to its own AI provider; test with
synthetic data only pending workspace egress consent and external client review.

Default tools: get_schema and generate_query. Optional protected job status and withheld-only receipt tools are described below. No execute/submit/approval/raw-result/export tools until explicit human approval, MCP scopes/delegated identity and result egress are designed and verified. SDK in-memory protocol list-and-call tests plus
mock HTTP transport checks run in CI. Real client interoperability is a
separate staged acceptance test; no remote deployment or compatibility claim.


## Optional protected result metadata (staging alpha)

Set MORPHY_MCP_RESULT_TOOLS_ENABLED=1 and configure MORPHY_MCP_RESULT_JOBS as a
comma-separated list of exact organization/source/job UUID triples separated
by slashes. Every source must already be in MORPHY_MCP_SOURCE_IDS. This is
a local operator allowlist of existing jobs, not a durable human execution
approval or delegated MCP identity. No job is created by any of these tools.
Backend jobs/results/privacy-preview gates must also be enabled in staging;
the same ordinary user's bearer token and existing authorization apply.

- get_job_status: checks the full approved triple against the backend job
  record, returns only state and cancellation flag.
- get_privacy_preview: only for succeeded, non-cancelled approved SQL jobs.
  Calls the protected preview API, verifies its exact canonical withheld-only
  bytes, policy version, response digest and receipt UUID. It rejects all
  projected, raw, malformed or oversized result responses, even if the
  backend were to return them.
- get_privacy_receipt: reads actor-bound receipt metadata via backend
  reauthorization, validates job/organization/disposition/digest, omits
  arbitrary response fields. No raw content or row counts.

No model/client can configure the allowlist, and there is no tool to submit
SQL, approve execution, cancel jobs, retrieve raw results or export them. By
default the new tools are absent from discovery. Treat this as a synthetic
staging feature; actual agent-result disclosure requires trusted classification,
lineage, human approval and scope design. No production or remote MCP change.

Tests cover the exact backend wire contract, mocked HTTP, invalid authorization
scope, tampering and the pinned MCP SDK 2.x in-memory protocol.


## Optional governed draft validation (staging alpha)

With MORPHY_MCP_VALIDATION_ENABLED=1 and MORPHY_MCP_VALIDATION_SOURCES set to
comma-separated organization/source UUID pairs (slashes within each pair),
the local MCP server registers validate_query. Every source must also be
configured in MORPHY_MCP_SOURCE_IDS. The backend requires jobs enabled and
MORPHY_MCP_VALIDATION_STAGING=1, blocks Vercel, and enforces a mandatory
job-submit quota before target metadata reflection.

POST /api/v2/mcp/validate-query accepts org_id, database_id, and a bounded SQL
draft. It loads actor permissions and target metadata, compiles with the existing
governed SQL compiler, then rechecks current authorization, credential and policy
under the organization lock. It audits successful policy validation. It does not
execute the submitted query, create a job, grant human approval, produce a
reference to approved SQL, or return compiled SQL/plan hashes/results. Response
is exactly {"status":"policy_validated","requires_human_approval":true,
"execution_enabled":false}. Validation is a current-policy check, not proof
of target execution success or future permission. Remote/federated execution
and human approval still require separate design. Use synthetic fixture data.


## Optional scoped discovery and metadata search

Set MORPHY_MCP_DISCOVERY_ENABLED=1 and MORPHY_MCP_DISCOVERY_SOURCES to comma-separated organization/source UUID pairs (maximum 100 pairs and 10 workspaces), each source already in MORPHY_MCP_SOURCE_IDS. Set MORPHY_MCP_DISCOVERY_STAGING=1 on the staging backend in addition to jobs enabled. Default tools remain unchanged. list_workspaces and list_data_sources return only operator-configured, currently permitted workspace/source UUIDs and supported configured dialects (PostgreSQL, MySQL, MariaDB, SQLite/CSV); no friendly names, credentials, connection details, or arbitrary organization enumeration. An inaccessible workspace produces no discovery results. Backend candidate lists are bounded and current membership and effective query permission are enforced; the local facade strictly validates response scope.

search_schema requires an approved organization/source pair and a bounded local substring search. It reflects current permitted metadata only, checks mandatory schema quota and reauthorizes source credentials and policy after reflection, and returns up to 25 matching table/column/type triples. Known secret-like identifiers and control characters are omitted, but metadata can still be sensitive; use only synthetic fixtures before external client consent and egress review. No database rows, samples, raw results, SQL execution or approval tools are introduced. MongoDB/ClickHouse/federation are not registered as SQL job discovery sources until their typed authorization contract is released.
