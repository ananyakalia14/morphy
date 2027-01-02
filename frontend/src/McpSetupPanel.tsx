import { useState } from "react";
import { Copy, Check } from "lucide-react";

const STDIO_SNIPPET = `{
  "mcpServers": {
    "morphy": {
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "<path-to-morphy>/backend",
      "env": {
        "MORPHY_MCP_LOCAL_ENABLED": "1",
        "MORPHY_MCP_ENGINE_URL": "http://127.0.0.1:8000",
        "MORPHY_MCP_SOURCE_IDS": "<approved-source-uuid>",
        "MORPHY_MCP_USER_TOKEN": "<short-lived-user-token>"
      }
    }
  }
}`;

const HTTP_SNIPPET = `{
  "mcpServers": {
    "morphy-remote": {
      "type": "streamable-http",
      "url": "https://<your-staging-engine>/api/v2/mcp-remote/message",
      "headers": {
        "Authorization": "Bearer <short-lived-user-token>"
      }
    }
  }
}`;

const TOOL_ROWS: Array<[string, string, string]> = [
  ["get_schema", "Default (source allowlist)", "Metadata only"],
  ["generate_query", "Default (source allowlist)", "Draft SQL only (never executed)"],
  ["list_workspaces / list_data_sources / search_schema", "MORPHY_MCP_DISCOVERY_ENABLED=1", "Scoped UUIDs & metadata only"],
  ["validate_query", "MORPHY_MCP_VALIDATION_ENABLED=1", "Policy check only"],
  ["get_job_status / get_privacy_receipt / get_data_lineage", "MORPHY_MCP_RESULT_TOOLS_ENABLED=1", "Withheld/metadata only"],
  ["prepare_federation", "MORPHY_MCP_FEDERATION_ENABLED=1", "Requires human approval"],
  ["execute_query / submit_job", "Default OFF (staging gated)", "Requires explicit human_approval_id"],
  ["get_results / export_results", "Default OFF (remote auth incomplete)", "Raw rows & exports blocked"],
];

export function McpSetupPanel() {
  const [copied, setCopied] = useState<string>("");

  function copy(id: string, text: string) {
    void navigator.clipboard.writeText(text).then(() => {
      setCopied(id);
      setTimeout(() => setCopied(""), 1800);
    });
  }

  return (
    <section className="panel" aria-label="MCP client connection instructions">
      <h2>MCP Server Connection</h2>
      <p>
        Connect Claude Desktop, Claude Code, Cursor, or VS Code to MORPHY through the governed
        local <b>stdio</b> server or authenticated remote <b>Streamable HTTP</b> gateway. Never
        commit user tokens or connect an MCP agent directly to customer databases.
      </p>

      <div className="compiled">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <h3>Local stdio (Claude Desktop / Cursor / VS Code)</h3>
          <button type="button" onClick={() => copy("stdio", STDIO_SNIPPET)}>
            {copied === "stdio" ? <Check size={14} /> : <Copy size={14} />}{" "}
            {copied === "stdio" ? "Copied" : "Copy"}
          </button>
        </div>
        <pre>{STDIO_SNIPPET}</pre>
      </div>

      <div className="compiled">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <h3>Remote Streamable HTTP (default OFF: MORPHY_MCP_REMOTE_ENABLED=0)</h3>
          <button type="button" onClick={() => copy("http", HTTP_SNIPPET)}>
            {copied === "http" ? <Check size={14} /> : <Copy size={14} />}{" "}
            {copied === "http" ? "Copied" : "Copy"}
          </button>
        </div>
        <pre>{HTTP_SNIPPET}</pre>
      </div>

      <div className="data-scroll">
        <table>
          <thead>
            <tr>
              <th>Tool(s)</th>
              <th>Gate</th>
              <th>Security boundary</th>
            </tr>
          </thead>
          <tbody>
            {TOOL_ROWS.map(([name, gate, note]) => (
              <tr key={name}>
                <td>
                  <code>{name}</code>
                </td>
                <td>
                  <code>{gate}</code>
                </td>
                <td>{note}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
