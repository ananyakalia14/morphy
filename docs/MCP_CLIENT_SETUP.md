# MORPHY Local MCP Client Setup & Configuration Guide

> **Alpha scope (PR #88):** Local `stdio` only. Exposes **only** `get_schema` and `generate_query` (draft-only SQL — **never** executes SQL, connects directly to target databases, bypasses permissions, or returns query result rows). Use **synthetic fixtures only** pending workspace egress consent and external client review.

## Security Rules

- **Never commit** `MORPHY_MCP_USER_TOKEN` or real Supabase tokens into client config files or Git repositories.
- `MORPHY_MCP_ENGINE_URL` must be a **loopback origin** (`http://127.0.0.1:<port>`, `http://localhost:<port>`, or `http://[::1]:<port>`). Remote URLs, embedded credentials, paths, queries, and fragments are rejected.
- `MORPHY_MCP_SOURCE_IDS` is an operator-configured comma-separated allowlist of approved UUIDs. Both this allowlist and backend permissions apply.
- `MORPHY_MCP_LOCAL_ENABLED` defaults off and is refused when `VERCEL` is set.
- An MCP host may send returned schema/drafts to its own AI provider. Test with synthetic data only.

## Installation

From `backend/`:

```bash
python -m pip install -r requirements-mcp.txt
```

Verify the official MCP Python SDK **2.x** is installed (`mcp>=2,<3`).

## Required Environment Variables

| Variable | Description | Example |
| --- | --- | --- |
| `MORPHY_MCP_LOCAL_ENABLED` | Must equal `1` | `1` |
| `MORPHY_MCP_ENGINE_URL` | Loopback MORPHY engine origin | `http://127.0.0.1:8000` |
| `MORPHY_MCP_SOURCE_IDS` | Comma-separated approved source UUIDs (no trailing commas) | `11111111-1111-4111-8111-111111111111` |
| `MORPHY_MCP_USER_TOKEN` | Ordinary user access token (inject from private shell; no refresh in alpha) | `<set-in-env>` |

## Quick Synthetic Fixture (Zero DB / Zero Credentials)

In terminal 1 (from `backend/`):

```bash
python tests/fixtures/mcp_synthetic_engine.py --port 8000
```

## 1. MCP Inspector (CLI & UI)

**CLI discovery and calls (non-interactive):**

```bash
npx -y @modelcontextprotocol/inspector --cli \
  -e MORPHY_MCP_LOCAL_ENABLED=1 \
  -e MORPHY_MCP_ENGINE_URL=http://127.0.0.1:8000 \
  -e MORPHY_MCP_SOURCE_IDS=11111111-1111-4111-8111-111111111111 \
  -e MORPHY_MCP_USER_TOKEN="$MORPHY_MCP_USER_TOKEN" \
  --cwd /absolute/path/to/backend \
  --method tools/list \
  -- python -m app.mcp_server
```

**Interactive UI:**

```bash
npx -y @modelcontextprotocol/inspector python -m app.mcp_server
```

## 2. Claude Desktop (`claude_desktop_config.json`)

> Path on Windows: `%APPDATA%\Claude\claude_desktop_config.json`
> Path on macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`

```json
{
  "mcpServers": {
    "morphy": {
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "/absolute/path/to/backend",
      "env": {
        "MORPHY_MCP_LOCAL_ENABLED": "1",
        "MORPHY_MCP_ENGINE_URL": "http://127.0.0.1:8000",
        "MORPHY_MCP_SOURCE_IDS": "11111111-1111-4111-8111-111111111111",
        "MORPHY_MCP_USER_TOKEN": "${MORPHY_MCP_USER_TOKEN}"
      }
    }
  }
}
```

*(Note: verify your Claude Desktop version supports env interpolation; otherwise inject the token via a private launcher script rather than storing a literal token in the JSON file.)*

## 3. Claude Code (`.mcp.json` or CLI)

```bash
claude mcp add --transport stdio morphy \
  -e MORPHY_MCP_LOCAL_ENABLED=1 \
  -e MORPHY_MCP_ENGINE_URL=http://127.0.0.1:8000 \
  -e MORPHY_MCP_SOURCE_IDS=11111111-1111-4111-8111-111111111111 \
  -e MORPHY_MCP_USER_TOKEN="$MORPHY_MCP_USER_TOKEN" \
  -- python -m app.mcp_server
```

## 4. Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "morphy": {
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "/absolute/path/to/backend",
      "env": {
        "MORPHY_MCP_LOCAL_ENABLED": "1",
        "MORPHY_MCP_ENGINE_URL": "http://127.0.0.1:8000",
        "MORPHY_MCP_SOURCE_IDS": "11111111-1111-4111-8111-111111111111",
        "MORPHY_MCP_USER_TOKEN": "${env:MORPHY_MCP_USER_TOKEN}"
      }
    }
  }
}
```

## 5. VS Code (`.vscode/mcp.json`)

```json
{
  "servers": {
    "morphy": {
      "type": "stdio",
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "${workspaceFolder}/backend",
      "env": {
        "MORPHY_MCP_LOCAL_ENABLED": "1",
        "MORPHY_MCP_ENGINE_URL": "http://127.0.0.1:8000",
        "MORPHY_MCP_SOURCE_IDS": "11111111-1111-4111-8111-111111111111",
        "MORPHY_MCP_USER_TOKEN": "${input:morphyUserToken}"
      }
    }
  },
  "inputs": [
    {
      "id": "morphyUserToken",
      "type": "promptString",
      "description": "Temporary ordinary MORPHY user access token (never commit)",
      "password": true
    }
  ]
}
```

## Troubleshooting

- **`Local MCP configuration unavailable.`**: Check that `MORPHY_MCP_LOCAL_ENABLED=1`, `MORPHY_MCP_USER_TOKEN` is non-empty ASCII, and `MORPHY_MCP_SOURCE_IDS` has 1–100 valid UUIDs with no trailing comma.
- **`Configure a loopback MORPHY engine origin.`**: Ensure `MORPHY_MCP_ENGINE_URL` uses `http://` or `https://` with `localhost`, `127.0.0.1`, or `::1` and no path/query/userinfo.
- **`MORPHY request unavailable or denied.`**: Intentionally redacted. Check that the loopback engine is running, the bearer token is not expired (`401`), and the user has permission on the requested source (`403`).
- **Slow `generate_query` timeouts**: The server allows up to `195s` for local model generation; some MCP hosts enforce shorter default tool-call timeouts (30s–60s).
