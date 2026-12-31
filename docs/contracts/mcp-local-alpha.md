# MORPHY local MCP alpha (stdio)

This is the first small client-facing MCP slice. It does not execute SQL,
connect directly to target databases, bypass permissions, or expose results.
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

Tools: get_schema and generate_query. No execute/submit/approval/result tool
until explicit human approval, MCP scopes/delegated identity and result egress
are designed and verified. SDK in-memory protocol list-and-call tests plus
mock HTTP transport checks run in CI. Real client interoperability is a
separate staged acceptance test; no remote deployment or compatibility claim.
