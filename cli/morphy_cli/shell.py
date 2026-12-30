"""Interactive prompt-toolkit REPL for MORPHY with auth, org/database selection, and full CLI suite."""

import getpass
import os
from pathlib import Path
import re
import sys
from typing import Any, Optional
from uuid import UUID
import warnings

from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings

from .auth import AuthError, AuthManager
from .client import EngineError, MorphyClient
from .completer import SlashCompleter
from .control import ControlClient, ControlPlaneError
from .queries import QueryStore
from .formatting import (
    format_banner,
    format_clarification,
    format_csv,
    format_examples,
    format_generation,
    format_json,
    format_overview,
    format_records_table,
    format_schema,
    format_table,
)

import httpx

OVERVIEW_PROMPT = re.compile(
    r"^(?:what is this (?:data|dataset|database|table) about|describe this (?:dataset|database|table)|give me an overview of this (?:dataset|database|table)|(?:show(?: me)? )?(?:the )?(?:dataset |data |schema )?overview)[?.!]*$",
    re.IGNORECASE,
)

_HELP_TEXT = """\
Available commands:
  Authentication & Session:
    /login                     Sign in with email and password
    /logout                    Sign out and remove saved session
    /status                    Display session, active org and database context
    /profile                   View, claim, or edit your user profile
    /dashboard                 Display summary dashboard or render a saved dashboard
    /dashboards                List saved dashboards
    /dashboard-create <title>  Create a saved dashboard (optional: shared)
    /dashboard-add <d> <q>     Add saved query panel to dashboard
    /permissions               Display effective permissions on active database
    /perm-revoke <role|user>   Revoke permissions on active database

  Organization & Databases:
    /orgs                      List your organizations
    /use-org <id|name>         Switch active organization
    /dbs                       List target databases in the active organization
    /use-db <id|name|sample>   Switch target database (or switch back to sample)

  Database Administration:
    /connect                   Connect target PostgreSQL database via secure prompt (Admin only)
    /import <file.csv|parquet> Import UTF-8 CSV or Parquet up to 1 MB (Admin only)

  Team & Invitations:
    /members                   List members of active organization
    /invites                   List pending invitations
    /invite <username>         Invite a user to active organization
    /accept <invitation_id>    Accept a pending invitation
    /withdraw <invitation_id>  Withdraw a pending invitation

  Queries & Saved Queries:
    /schema                    Display permitted tables and columns
    /examples                  List starter question examples or suggested queries
    /ask <question>            Generate governed SQL (supports clarification & dataset overview)
    /sql <SELECT ...>          Execute read-only SQL query
    /save-query <name> [sql]   Save current or specified SQL query
    /queries                   List saved queries
    /run-query <name>          Run a saved query by name
    /delete-query <name>       Delete a saved query
    /json                      Show last query result as JSON
    /export <file.csv> [--raw] Export last query result to CSV (formula-safe by default)

  Async Jobs (v2 opt-in):
    /jobs                      List your async query jobs in the active organization
    /job <id>                  Show status of an async job
    /job-submit <SELECT ...>   Submit an approved SQL query as an async job
    /job-cancel <id>           Cancel a queued or running async job
    /job-result <id>           Display authorized JSON result for a succeeded job
    /job-export <id> <file>    Download private csv/parquet export (.csv or .parquet)

  Session Control:
    /doctor                    Check CLI, engine, Ollama, Docker, and system readiness
    /exit or /quit             Leave the session

Tips:
  • Tab completes slash commands.
  • Ctrl+C cancels the current input line; Ctrl+D exits.
  • In live mode, generated SQL is always displayed before confirmation."""


class ShellContext:
    """Holds state for the interactive shell session."""

    def __init__(
        self,
        client: MorphyClient,
        auth_manager: AuthManager,
        query_store: Optional[QueryStore] = None,
    ):
        self.client = client
        self.auth = auth_manager
        self.control = ControlClient(auth_manager)
        self.queries = query_store or QueryStore()
        self.active_org_id: Optional[str] = None
        self.active_org_name: Optional[str] = None
        self.active_db_id: Optional[str] = str(client.database) if client.database else None
        self.active_db_name: Optional[str] = None
        self.last_result: Optional[dict[str, Any]] = None

    def clear_context(self, full_reset: bool = False) -> None:
        """Clear query results and database context to prevent cross-account/workspace leakage."""
        self.last_result = None
        self.active_db_id = None
        self.active_db_name = None
        self.client.set_database(None)
        if full_reset:
            self.active_org_id = None
            self.active_org_name = None

    def get_prompt(self) -> HTML:
        if self.active_db_id:
            db_label = self.active_db_name or self.active_db_id[:8]
            if self.active_org_name:
                context = f"{self.active_org_name}/{db_label}"
            else:
                context = db_label
            return HTML(f"<ansicyan>morphy</ansicyan> [<ansigreen>{context}</ansigreen>] &gt; ")
        return HTML("<ansicyan>morphy</ansicyan> (<ansiyellow>sample</ansiyellow>) &gt; ")


class SafeInMemoryHistory(InMemoryHistory):
    """In-memory REPL history that refuses to store inline /connect arguments."""

    @staticmethod
    def _is_inline_connect(text: str) -> bool:
        stripped = text.lstrip()
        lowered = stripped.lower()
        return (
            lowered.startswith("/connect")
            and len(lowered) > 8
            and lowered[8].isspace()
        )

    def append_string(self, string: str) -> None:
        if self._is_inline_connect(string):
            return
        super().append_string(string)


def _execute_sql(ctx: ShellContext, sql: str) -> str:
    """Execute SQL via the engine client and cache result."""
    result = ctx.client.query(sql)
    ctx.last_result = result
    return format_table(
        result["columns"], result["rows"], result["row_count"], result["elapsed_ms"]
    )


def _handle_command(ctx: ShellContext, line: str, session: Optional[PromptSession] = None) -> Optional[str]:
    """Dispatch a single command line."""
    cmd = line.strip()
    if cmd in ("/exit", "/quit"):
        return None

    if cmd == "/help":
        return _HELP_TEXT

    if cmd == "/doctor":
        from .doctor import collect_diagnostics, format_doctor_report

        return format_doctor_report(collect_diagnostics(engine_url=ctx.client.base_url))

    # ── Status ──────────────────────────────────────────────────────────
    if cmd == "/status":
        auth_status = ctx.auth.status()
        lines = ["=== MORPHY Session Status ==="]
        lines.append(f"Engine URL:       {ctx.client.base_url}")
        lines.append(f"Supabase URL:     {auth_status.get('supabase_url', '(not configured)')}")
        lines.append(f"Authenticated:    {auth_status.get('authenticated', False)}")
        if auth_status.get("email"):
            lines.append(f"User:             {auth_status['email']}")
        if auth_status.get("user_id"):
            lines.append(f"User ID:          {auth_status['user_id']}")
        if auth_status.get("expires_in_seconds") is not None:
            lines.append(f"Token TTL:        {auth_status['expires_in_seconds']}s")
        lines.append(f"Active Org:       {ctx.active_org_name or '(none)'} ({ctx.active_org_id or 'none'})")
        lines.append(f"Active Database:  {ctx.active_db_name or '(none)'} ({ctx.active_db_id or 'sample mode'})")
        return "\n".join(lines)

    # ── Login ───────────────────────────────────────────────────────────
    if cmd.startswith("/login"):
        parts = cmd.split(maxsplit=2)
        email = parts[1] if len(parts) > 1 else ""
        if not email and session:
            try:
                email = session.prompt("Email: ").strip()
            except (KeyboardInterrupt, EOFError):
                return "Login cancelled."

        if not email:
            return "Usage: /login <email>"

        try:
            password = getpass.getpass("Password: ")
        except (KeyboardInterrupt, EOFError):
            return "Login cancelled."

        try:
            sess = ctx.auth.login(email, password)
            ctx.client.set_token_source(lambda: ctx.auth.get_valid_token())
            ctx.clear_context(full_reset=True)
            return f"Successfully signed in as {sess.email}."
        except AuthError as err:
            return f"Authentication failed: {err}"

    # ── Logout ──────────────────────────────────────────────────────────
    if cmd == "/logout":
        ctx.auth.logout()
        ctx.client.set_token_source(None)
        ctx.clear_context(full_reset=True)
        return "Signed out. Saved credentials cleared."

    # ── Organizations ───────────────────────────────────────────────────
    if cmd == "/orgs":
        try:
            orgs = ctx.control.list_organizations()
            if not orgs:
                return "No organizations found. Create one with /org-create <name> or via the website."
            return format_records_table(["ID", "Name", "Created"], orgs, ["id", "name", "created_at"])
        except (AuthError, ControlPlaneError) as err:
            return f"Error listing organizations: {err}"

    if cmd.startswith("/use-org"):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /use-org <id|name>"
        query = parts[1].strip()
        try:
            orgs = ctx.control.list_organizations()
            matched = [o for o in orgs if o["id"].startswith(query) or o["name"].lower() == query.lower()]
            if not matched:
                return f"Organization '{query}' not found. Use /orgs to view available organizations."
            org = matched[0]
            ctx.clear_context(full_reset=False)
            ctx.active_org_id = org["id"]
            ctx.active_org_name = org["name"]
            return f"Active organization set to: {ctx.active_org_name} ({ctx.active_org_id})"
        except (AuthError, ControlPlaneError) as err:
            return f"Error selecting organization: {err}"

    # ── Target Databases ────────────────────────────────────────────────
    if cmd == "/dbs":
        try:
            dbs = ctx.control.list_databases(ctx.active_org_id)
            if not dbs:
                return "No target databases found in current context."
            return format_records_table(["ID", "Name", "Dialect"], dbs, ["id", "name", "dialect"])
        except (AuthError, ControlPlaneError) as err:
            return f"Error listing databases: {err}"

    if cmd.startswith("/use-db"):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /use-db <id|name|sample>"
        target = parts[1].strip()
        if target.lower() == "sample":
            ctx.clear_context(full_reset=False)
            return "Switched to sample workspace (synthetic commerce dataset)."

        try:
            dbs = ctx.control.list_databases(ctx.active_org_id)
            matched = [d for d in dbs if d["id"].startswith(target) or d["name"].lower() == target.lower()]
            if not matched:
                # Direct UUID fallback
                try:
                    uuid_val = UUID(target)
                    ctx.clear_context(full_reset=False)
                    ctx.active_db_id = str(uuid_val)
                    ctx.active_db_name = target[:8]
                    ctx.client.set_database(uuid_val)
                    return f"Active database set to {ctx.active_db_id}."
                except ValueError:
                    return f"Database '{target}' not found. Run /dbs to view available databases."
            db_row = matched[0]
            ctx.clear_context(full_reset=False)
            ctx.active_db_id = str(db_row["id"])
            ctx.active_db_name = db_row["name"]
            try:
                ctx.client.set_database(UUID(ctx.active_db_id))
            except ValueError:
                ctx.client.set_database(ctx.active_db_id)
            return f"Active database set to: {ctx.active_db_name} [{db_row.get('dialect', 'db')}] ({ctx.active_db_id})"
        except (AuthError, ControlPlaneError) as err:
            return f"Error setting database: {err}"

    # ── Connections & CSV Import ─────────────────────────────────────────
    cmd_lower = cmd.lower()
    if cmd_lower == "/connect" or (
        cmd_lower.startswith("/connect") and len(cmd_lower) > 8 and cmd_lower[8].isspace()
    ):
        if not ctx.active_db_id:
            return "Select a database first with /use-db <id> before configuring a connection."
        parts = cmd.split(maxsplit=1)
        if len(parts) >= 2 and parts[1].strip():
            return (
                "Inline `/connect <uri>` is disabled so database credentials are never stored in shell history. "
                "Run `/connect` with no arguments to enter the URI via a hidden prompt."
            )
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                uri = getpass.getpass("PostgreSQL URI (hidden): ").strip()
        except getpass.GetPassWarning:
            return "Cannot read database URI securely: terminal does not support hidden input."
        except (KeyboardInterrupt, EOFError):
            return "Cancelled."
        if not uri:
            return "Cancelled: no connection URI provided."
        try:
            res = ctx.client.connect_database(uri)
            return f"Connected successfully. Reflected {res.get('tables', 0)} tables."
        except EngineError as err:
            return f"Connection error: {err.detail}"

    if cmd.startswith("/import"):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /import <path_to_csv_or_parquet_file>"
        file_path = Path(parts[1].strip().strip('"').strip("'"))
        if not file_path.is_file():
            return f"File not found: {file_path}"
        if not ctx.active_db_id:
            return "Select a database first with /use-db <id> before importing data."
        try:
            is_parquet = file_path.suffix.lower() == ".parquet"
            data = file_path.read_bytes()
            if len(data) > 1_048_576:
                return "Choose a CSV or Parquet file up to 1 MB."
            if hasattr(ctx.client, "import_file"):
                res = ctx.client.import_file(data, is_parquet=is_parquet)
            else:
                res = ctx.client.import_csv(data)
            file_type = "Parquet" if is_parquet else "CSV"
            return f"Imported {res.get('rows', 0)} rows from {file_type} into '{res.get('table', 'records')}'. Columns: {', '.join(res.get('columns', []))}"
        except EngineError as err:
            return f"Import error: {err.detail}"
        except Exception as err:
            return f"Failed to read file: {err}"

    # ── Profile & Team Management ───────────────────────────────────────
    if cmd == "/profile":
        try:
            profile = ctx.control.get_profile()
            if not profile:
                return "No profile claimed yet. Claim with /profile claim <username> <display_name>"
            return f"Username:     {profile.get('username')}\nDisplay Name: {profile.get('display_name')}\nUser ID:      {profile.get('id')}"
        except (AuthError, ControlPlaneError) as err:
            return f"Profile error: {err}"

    if cmd.startswith("/profile claim"):
        parts = cmd.split(maxsplit=3)
        if len(parts) < 4:
            return "Usage: /profile claim <username> <display_name>"
        try:
            ctx.control.claim_profile(parts[2], parts[3])
            return "Profile successfully claimed!"
        except (AuthError, ControlPlaneError) as err:
            return f"Error claiming profile: {err}"

    if cmd.startswith("/profile edit"):
        parts = cmd.split(maxsplit=2)
        if len(parts) < 3:
            return "Usage: /profile edit <display_name>"
        try:
            ctx.control.update_profile(parts[2])
            return f"Display name updated to: {parts[2].strip()}"
        except (AuthError, ControlPlaneError) as err:
            return f"Error updating profile: {err}"

    if cmd == "/members":
        if not ctx.active_org_id:
            return "Select an active organization first with /use-org <id>"
        try:
            members = ctx.control.list_members(ctx.active_org_id)
            if not members:
                return "No members found."
            return format_records_table(["User ID", "Username", "Role ID"], members, ["user_id", "username", "role_id"])
        except (AuthError, ControlPlaneError) as err:
            return f"Error listing members: {err}"

    if cmd == "/invites":
        try:
            invites = ctx.control.list_invitations()
            if not invites:
                return "No pending invitations."
            return format_records_table(["Invitation ID", "Organization", "Status"], invites, ["id", "organization_name", "status"])
        except (AuthError, ControlPlaneError) as err:
            return f"Error listing invitations: {err}"

    if cmd.startswith("/withdraw") or cmd.startswith("/invite withdraw"):
        parts = cmd.split(maxsplit=2 if cmd.startswith("/invite withdraw") else 1)
        inv_id = parts[-1].strip() if len(parts) > (2 if cmd.startswith("/invite withdraw") else 1) else ""
        if not inv_id or inv_id == "withdraw":
            return "Usage: /withdraw <invitation_id>"
        try:
            ctx.control.withdraw_invitation(inv_id)
            return f"Invitation {inv_id} withdrawn successfully."
        except (AuthError, ControlPlaneError) as err:
            return f"Error withdrawing invitation: {err}"

    if cmd.startswith("/invite"):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2 or not ctx.active_org_id:
            return "Usage: /invite <username> (with an active organization set)"
        prefix = parts[1].strip()
        try:
            people = ctx.control.find_people(prefix)
            if not people:
                return f"No users found matching '{prefix}'."
            target_user = people[0]
            roles = ctx.control.list_roles(ctx.active_org_id)
            viewer_role = next((r["id"] for r in roles if r["name"] == "VIEWER"), roles[0]["id"] if roles else None)
            if not viewer_role:
                return "No suitable role found to invite user."
            ctx.control.invite_person(ctx.active_org_id, target_user["id"], viewer_role)
            return f"Invitation sent to {target_user['username']}."
        except (AuthError, ControlPlaneError) as err:
            return f"Error sending invitation: {err}"

    if cmd.startswith("/accept"):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /accept <invitation_id>"
        inv_id = parts[1].strip()
        try:
            ctx.control.accept_invitation(inv_id)
            return f"Invitation {inv_id} accepted!"
        except (AuthError, ControlPlaneError) as err:
            return f"Error accepting invitation: {err}"

    # ── Saved Queries & Dashboard ───────────────────────────────────────
    if cmd.startswith("/save-query"):
        parts = cmd.split(maxsplit=2)
        if len(parts) < 2:
            return "Usage: /save-query <name> [sql]"
        name = parts[1].strip()
        sql = parts[2].strip() if len(parts) > 2 else ""
        if not sql:
            if ctx.last_result and ctx.last_result.get("sql"):
                sql = ctx.last_result["sql"]
            else:
                return "No previous query result to save. Specify SQL: /save-query <name> <SELECT ...>"
        record = ctx.queries.save(name, sql, database_id=ctx.active_db_id)
        return f"Query '{name}' saved successfully for database '{record['database_id']}'."

    if cmd == "/queries":
        saved = ctx.queries.list(database_id=ctx.active_db_id)
        if not saved:
            return "No saved queries found. Use /save-query <name> [sql] to save a query."
        return format_records_table(["Name", "SQL", "Database", "Saved At"], saved, ["name", "sql", "database_id", "created_at"])

    if cmd.startswith("/run-query"):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /run-query <name>"
        name = parts[1].strip()
        record = ctx.queries.get(name)
        if not record:
            return f"Saved query '{name}' not found. Use /queries to list saved queries."
        print(f"Running saved query '{name}':\n{record['sql']}\n")
        return _execute_sql(ctx, record["sql"])

    if cmd.startswith("/delete-query"):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /delete-query <name>"
        name = parts[1].strip()
        if ctx.queries.delete(name):
            return f"Saved query '{name}' deleted."
        return f"Saved query '{name}' not found."

    # ── Permissions & Access Policies ───────────────────────────────────
    if cmd == "/permissions":
        if not ctx.active_db_id:
            return "Active database: sample (governed synthetic APAC policy)."
        try:
            perm = ctx.control.effective_permission(ctx.active_db_id)
            mode = perm.get("mode", "NONE")
            cols = perm.get("table_columns", {})
            rules = perm.get("row_rules", [])
            lines = [f"Effective permission on {ctx.active_db_id}:", f"Mode: {mode}"]
            if cols:
                lines.append("Permitted Columns:")
                for tbl, c_list in cols.items():
                    lines.append(f"  • {tbl}: {', '.join(c_list)}")
            if rules:
                lines.append("Row Rules:")
                for r in rules:
                    lines.append(f"  • {r.get('table')}.{r.get('column')} {r.get('op')} {r.get('value')}")
            return "\n".join(lines)
        except (AuthError, ControlPlaneError) as err:
            return f"Error fetching permissions: {err}"

    if cmd.startswith("/perm-revoke"):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /perm-revoke <role_id|user_id>"
        target = parts[1].strip()
        if not ctx.active_org_id or not ctx.active_db_id:
            return "Select an organization and database first (/use-org and /use-db)."
        try:
            roles = ctx.control.list_roles(ctx.active_org_id)
            matched_role = [
                r for r in roles if r["id"] == target or r["name"].lower() == target.lower()
            ]
            if matched_role:
                ctx.control.revoke_permission(
                    ctx.active_org_id, ctx.active_db_id, role_id=matched_role[0]["id"]
                )
                return f"Revoked permission for role '{matched_role[0]['name']}' ({matched_role[0]['id']}) on database {ctx.active_db_id}."
            else:
                ctx.control.revoke_permission(
                    ctx.active_org_id, ctx.active_db_id, user_id=target
                )
                return f"Revoked permission for user '{target}' on database {ctx.active_db_id}."
        except (AuthError, ControlPlaneError) as err:
            return f"Error revoking permission: {err}"

    # ── Dashboards & Panels ─────────────────────────────────────────────
    if cmd == "/dashboards":
        try:
            boards = ctx.control.list_dashboards(ctx.active_org_id, ctx.active_db_id)
            if not boards:
                return "No saved dashboards found. Create one with /dashboard-create <title>."
            rows = []
            for b in boards:
                panels = b.get("dashboard_panels") or []
                rows.append({
                    "id": b.get("id"),
                    "title": b.get("title"),
                    "shared": "yes" if b.get("shared") else "no",
                    "panels": str(len(panels)),
                    "updated_at": (b.get("updated_at") or "")[:19],
                })
            return format_records_table(
                ["ID", "Title", "Shared", "Panels", "Updated"],
                rows,
                ["id", "title", "shared", "panels", "updated_at"],
            )
        except (AuthError, ControlPlaneError) as err:
            return f"Error listing dashboards: {err}"

    if cmd.startswith("/dashboard-create"):
        parts = cmd.split(maxsplit=2)
        if len(parts) < 2:
            return "Usage: /dashboard-create <title> [shared]"
        title = parts[1].strip()
        shared = False
        if len(parts) > 2 and parts[2].strip().lower() in ("true", "1", "yes", "shared"):
            shared = True
        if not ctx.active_org_id or not ctx.active_db_id:
            return "Select an organization and database first (/use-org and /use-db)."
        try:
            dash_id = ctx.control.create_dashboard(
                ctx.active_org_id, ctx.active_db_id, title, shared=shared
            )
            return f"Dashboard '{title}' created successfully ({dash_id})."
        except (AuthError, ControlPlaneError) as err:
            return f"Error creating dashboard: {err}"

    if cmd.startswith("/dashboard-add"):
        parts = cmd.split()
        if len(parts) < 3:
            return "Usage: /dashboard-add <dashboard_id> <query_id> [position]"
        d_id = parts[1].strip()
        q_id = parts[2].strip()
        pos = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        if not ctx.active_db_id:
            return "Select a database first (/use-db)."
        try:
            ctx.control.add_dashboard_panel(d_id, ctx.active_db_id, q_id, position=pos)
            return f"Panel with query {q_id} added to dashboard {d_id} at position {pos}."
        except (AuthError, ControlPlaneError) as err:
            return f"Error adding dashboard panel: {err}"

    if cmd == "/dashboard" or cmd.startswith("/dashboard "):
        target_board_id = None
        parts = cmd.split(maxsplit=2)
        if len(parts) == 2 and parts[1].strip().lower() != "render":
            target_board_id = parts[1].strip()
        elif len(parts) >= 3 and parts[1].strip().lower() == "render":
            target_board_id = parts[2].strip()

        # If a specific dashboard ID or title was requested, render its panels
        if target_board_id:
            try:
                board = ctx.control.get_dashboard(target_board_id)
                if not board:
                    all_boards = ctx.control.list_dashboards(ctx.active_org_id, ctx.active_db_id)
                    matched = [
                        b for b in all_boards
                        if b["id"].startswith(target_board_id)
                        or b["title"].lower() == target_board_id.lower()
                    ]
                    if matched:
                        board = matched[0]
                if not board:
                    return f"Dashboard '{target_board_id}' not found. Use /dashboards to list dashboards."

                panels = board.get("dashboard_panels") or []
                panels.sort(key=lambda p: (p.get("position", 0), str(p.get("query_id", ""))))
                out = [
                    "=" * 60,
                    f"DASHBOARD: {board.get('title')} ({board.get('id')})",
                    f"Shared: {'yes' if board.get('shared') else 'no'} | Panels: {len(panels)}",
                    "=" * 60,
                ]
                if not panels:
                    out.append("No panels configured on this dashboard yet.")
                    return "\n".join(out)

                for idx, panel in enumerate(panels, 1):
                    qid = panel.get("query_id")
                    out.append(f"\n--- Panel {idx} [Query {qid}] ---")
                    try:
                        res = ctx.client.render_panel(board["id"], qid)
                        ctx.last_result = res
                        tbl = format_table(
                            res["columns"], res["rows"], res["row_count"], res["elapsed_ms"]
                        )
                        out.append(tbl)
                    except EngineError as eng_err:
                        out.append(f"Panel execution error: {eng_err.detail}")
                    except Exception as exc:
                        out.append(f"Failed to render panel: {exc}")
                return "\n".join(out)
            except (AuthError, ControlPlaneError) as err:
                return f"Error retrieving dashboard: {err}"

        # Otherwise display workspace overview dashboard
        auth_status = ctx.auth.status()
        user_str = auth_status.get("email") or "Unauthenticated"
        org_str = ctx.active_org_name or "(none)"
        db_str = ctx.active_db_name or ("sample" if not ctx.active_db_id else ctx.active_db_id[:8])
        mode_str = "LIVE (governed)" if ctx.client.is_live else "SAMPLE (synthetic)"

        table_count = "unknown"
        try:
            schema_data = ctx.client.schema()
            table_count = str(len(schema_data.get("tables", {})))
        except Exception:
            pass

        saved_count = len(ctx.queries.list(database_id=ctx.active_db_id))
        last_q = "(none)"
        if ctx.last_result:
            last_q = f"{ctx.last_result.get('row_count', 0)} rows in {ctx.last_result.get('elapsed_ms', 0)} ms"

        dash_lines = [
            "┌────────────────────────────────────────────────────────┐",
            "│                   MORPHY DASHBOARD                     │",
            "├────────────────────────────────────────────────────────┤",
            f"│  Workspace Mode:   {mode_str:<35}│",
            f"│  Current User:     {user_str[:35]:<35}│",
            f"│  Active Org:       {org_str[:35]:<35}│",
            f"│  Active Database:  {db_str[:35]:<35}│",
            f"│  Permitted Tables: {table_count:<35}│",
            f"│  Saved Queries:    {str(saved_count):<35}│",
            f"│  Last Execution:   {last_q:<35}│",
            "├────────────────────────────────────────────────────────┤",
            "│  Quick actions:                                        │",
            "│    /ask <prompt>       Generate governed SQL           │",
            "│    /dashboards         List and render dashboards      │",
            "│    /queries            List and manage saved queries   │",
            "│    /dbs                Browse organization databases   │",
            "│    /schema             Inspect table column types      │",
            "└────────────────────────────────────────────────────────┘",
        ]
        return "\n".join(dash_lines)

    # ── Export & JSON ───────────────────────────────────────────────────
    if cmd == "/json":
        if not ctx.last_result:
            return "No previous query result to display."
        return format_json(ctx.last_result)

    # ── Async Jobs (v2 opt-in, PR #47 / PR #49) ──────────────────────────
    if cmd == "/jobs":
        if not ctx.active_org_id:
            return "Select an organization first with /use-org <id|name>."
        try:
            data = ctx.client.list_jobs(ctx.active_org_id)
        except (EngineError, ValueError) as err:
            return f"Jobs error: {getattr(err, 'detail', err)}"
        jobs = data.get("jobs") or []
        if not jobs:
            return "No async jobs found in this organization."
        lines = ["=== Async Jobs ==="]
        for j in jobs:
            err_note = f" ({j['error_code']})" if j.get("error_code") else ""
            lines.append(
                f"  {j['id']}  [{j['state']}{err_note}]  attempt={j.get('attempt', 0)}/{j.get('max_attempts', 3)}"
            )
        return "\n".join(lines)

    if cmd == "/job" or cmd.startswith("/job "):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /job <job_id>"
        if not ctx.active_org_id:
            return "Select an organization first with /use-org <id|name>."
        try:
            j = ctx.client.get_job(parts[1].strip(), ctx.active_org_id)
        except (EngineError, ValueError) as err:
            return f"Job error: {getattr(err, 'detail', err)}"
        return format_json(j)

    if cmd == "/job-submit" or cmd.startswith("/job-submit "):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /job-submit <SELECT ...>"
        if not ctx.active_org_id or not ctx.active_db_id:
            return "Select an organization and database first with /use-org and /use-db."
        sql = parts[1].strip()
        try:
            job = ctx.client.submit_job(ctx.active_org_id, ctx.active_db_id, sql)
        except (EngineError, ValueError) as err:
            return f"Job submit error: {getattr(err, 'detail', err)}"
        return f"Job submitted: {job['id']} [{job['state']}]"

    if cmd == "/job-cancel" or cmd.startswith("/job-cancel "):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /job-cancel <job_id>"
        if not ctx.active_org_id:
            return "Select an organization first with /use-org <id|name>."
        try:
            job = ctx.client.cancel_job(parts[1].strip(), ctx.active_org_id)
        except (EngineError, ValueError) as err:
            return f"Job cancel error: {getattr(err, 'detail', err)}"
        return f"Job {job['id']} [{job['state']}]"

    if cmd == "/job-result" or cmd.startswith("/job-result "):
        parts = cmd.split(maxsplit=1)
        if len(parts) < 2:
            return "Usage: /job-result <job_id>"
        if not ctx.active_org_id:
            return "Select an organization first with /use-org <id|name>."
        try:
            res = ctx.client.get_job_results(parts[1].strip(), ctx.active_org_id)
        except (EngineError, ValueError) as err:
            return f"Job result error: {getattr(err, 'detail', err)}"
        ctx.last_result = res
        return format_table(
            res["columns"], res["rows"], res["row_count"], res["elapsed_ms"]
        )

    if cmd == "/job-export" or cmd.startswith("/job-export "):
        parts = cmd.split(maxsplit=2)
        if len(parts) < 3:
            return "Usage: /job-export <job_id> <filename.csv|filename.parquet>"
        if not ctx.active_org_id:
            return "Select an organization first with /use-org <id|name>."
        job_id = parts[1].strip()
        out_path = Path(parts[2].strip())
        suffix = out_path.suffix.lower()
        if suffix == ".csv":
            fmt = "csv"
        elif suffix == ".parquet":
            fmt = "parquet"
        else:
            return "Export file must end with .csv or .parquet."
        try:
            handle = ctx.client.create_export(ctx.active_org_id, job_id, fmt)
            blob = ctx.client.download_export(handle["id"], ctx.active_org_id)
            out_path.write_bytes(blob)
            return f"Saved {len(blob)} bytes ({fmt}) to {out_path}."
        except (EngineError, ValueError, OSError) as err:
            return f"Job export error: {getattr(err, 'detail', err)}"

    if cmd == "/export" or cmd.startswith("/export "):
        parts = cmd.split()
        if len(parts) < 2:
            return "Usage: /export <filename.csv> [--raw]"
        raw = False
        file_tokens = []
        for token in parts[1:]:
            if token == "--raw":
                raw = True
            else:
                file_tokens.append(token)
        if not file_tokens:
            return "Usage: /export <filename.csv> [--raw]"
        if not ctx.last_result:
            return "No previous query result to export."
        out_path = Path(" ".join(file_tokens))
        csv_content = format_csv(
            ctx.last_result["columns"],
            ctx.last_result["rows"],
            formula_safe=not raw,
        )
        try:
            out_path.write_text(csv_content, encoding="utf-8")
            mode_note = " (raw)" if raw else " (formula-safe)"
            return f"Saved {ctx.last_result.get('row_count', 0)} rows{mode_note} to {out_path}."
        except Exception as err:
            return f"Failed to write CSV: {err}"

    # ── Schema & Examples ───────────────────────────────────────────────
    if cmd == "/schema":
        metadata = ctx.client.schema()
        return format_schema(metadata.get("tables", {}))

    if cmd == "/examples":
        metadata = ctx.client.schema()
        examples = metadata.get("question_examples") or metadata.get("examples")
        if examples:
            return format_examples(examples)
        tables = metadata.get("tables", {})
        if tables:
            suggestions = []
            for table, cols in tables.items():
                col_names = list(cols.keys()) if isinstance(cols, dict) else list(cols)
                preview = ", ".join(f'"{c}"' for c in col_names[:3])
                suggestions.append(f'SELECT COUNT(*) AS row_count FROM "{table}"')
                if preview:
                    suggestions.append(f'SELECT {preview} FROM "{table}" LIMIT 10')
            return "Suggested starter queries for permitted tables:\n" + "\n".join(f"  • /sql {s}" for s in suggestions)
        return "No permitted tables or examples available for this database."

    # ── Natural Language /ask ───────────────────────────────────────────
    if cmd == "/ask" or cmd.startswith("/ask "):
        question = cmd[5:].strip() if cmd.startswith("/ask ") else ""
        if not question:
            try:
                metadata = ctx.client.schema()
            except Exception:
                metadata = {}
            examples = metadata.get("question_examples") or metadata.get("examples") or []
            if examples:
                return "Usage: /ask <question>\n\nStarter questions to try:\n" + format_examples(examples)
            return "Usage: /ask <question>"

        # Check for overview requests
        if OVERVIEW_PROMPT.match(question.strip()):
            try:
                metadata = ctx.client.schema()
                tables = metadata.get("tables", {})
                question_examples = metadata.get("question_examples") or metadata.get("examples") or []
                return format_overview(tables, question_examples)
            except EngineError as err:
                return f"Schema overview error: {err.detail}"

        # Generate SQL (with clarification support in live mode)
        try:
            try:
                generated = ctx.client.generate(question, include_clarification=True)
            except TypeError:
                generated = ctx.client.generate(question)
        except EngineError as err:
            return f"Generation error: {err.detail}"

        # Interactive clarification flow
        if generated.get("kind") == "clarification":
            message = generated.get("message", "Clarify your question:")
            choices = generated.get("choices", [])
            print(f"\n{message}\n")
            for idx, choice in enumerate(choices, 1):
                col = choice.get("column", "")
                q = choice.get("question", "")
                print(f"  [{idx}] {col}  \u2192  {q}")
            print()
            try:
                choice_input = input(f"Choose a column [1-{len(choices)}] (or press Enter to cancel): ").strip()
            except (EOFError, KeyboardInterrupt):
                return "(clarification cancelled)"
            if not choice_input:
                return "(clarification cancelled)"

            selected_choice = None
            if choice_input.isdigit():
                choice_idx = int(choice_input) - 1
                if 0 <= choice_idx < len(choices):
                    selected_choice = choices[choice_idx]
            else:
                for choice in choices:
                    if choice.get("column", "").lower() == choice_input.lower():
                        selected_choice = choice
                        break

            if not selected_choice:
                return f"Invalid choice '{choice_input}'. Query cancelled."

            try:
                generated = ctx.client.generate(selected_choice["question"], require_template=True)
            except EngineError as err:
                return f"Generation error: {err.detail}"

        output = format_generation(generated)

        # In sample mode: execute immediately
        if not ctx.client.is_live:
            try:
                res_table = _execute_sql(ctx, generated["sql"])
                return output + "\n\n" + res_table
            except EngineError as err:
                return output + f"\n\nQuery error: {err.detail}"

        # In live mode: Always display generated SQL first, then request confirmation
        print(output)
        try:
            confirm = input("Execute this SQL? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "Cancelled."
        if confirm == "y":
            try:
                return _execute_sql(ctx, generated["sql"])
            except EngineError as err:
                return f"Query error: {err.detail}"
        return "(not executed)"

    # ── Direct SQL Execution ────────────────────────────────────────────
    if cmd.startswith("/sql "):
        sql = cmd[5:].strip()
        if not sql:
            return "Usage: /sql <SELECT ...>"
        try:
            return _execute_sql(ctx, sql)
        except EngineError as err:
            return f"Query error: {err.detail}"

    return "Unknown command. Use /sql followed by a SELECT query, or /help."


def run_repl(client: MorphyClient, auth_manager: Optional[AuthManager] = None):
    """Launch the interactive prompt-toolkit REPL."""
    auth = auth_manager or AuthManager()
    # Try restoring session silently
    auth.restore_session()
    client.set_token_source(lambda: auth.get_valid_token())

    ctx = ShellContext(client, auth)
    auth_status = auth.status()

    banner = format_banner(
        version="0.5.0",
        engine_url=client.base_url,
        database=client.database,
        user_email=auth_status.get("email"),
        org_name=ctx.active_org_name,
    )
    print(banner)

    bindings = KeyBindings()

    @bindings.add("c-c")
    def _(event):
        """Ctrl+C clears current input line without exiting REPL."""
        event.current_buffer.reset()
        print()

    session: PromptSession = PromptSession(
        message=ctx.get_prompt,
        completer=SlashCompleter(is_live=client.is_live),
        history=SafeInMemoryHistory(),
        key_bindings=bindings,
        complete_while_typing=False,
    )

    while True:
        try:
            line = session.prompt().strip()
        except KeyboardInterrupt:
            continue
        except EOFError:
            print()
            break

        if not line:
            continue

        try:
            output = _handle_command(ctx, line, session)
        except EngineError as error:
            print(f"Error: {error.detail}")
            continue
        except httpx.HTTPError as error:
            print(f"Network error: {error}")
            continue

        if output is None:
            break
        print(output)
