"""Result formatting for the MORPHY terminal."""

import csv
import io
import json
from typing import Any, Sequence


def format_table(columns: list[str], rows: list[list], row_count: int, elapsed_ms: float) -> str:
    """Format query results as a readable aligned table."""
    if not columns:
        return f"(empty result · {elapsed_ms} ms)"

    # Convert values to display strings, respecting NULLs.
    str_rows = []
    for row in rows:
        str_rows.append(["\u2205" if v is None else str(v) for v in row])

    # Compute column widths.
    widths = [len(c) for c in columns]
    for row in str_rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    # Cap each column at 48 characters for readability.
    widths = [min(w, 48) for w in widths]

    def truncate(text: str, width: int) -> str:
        return text if len(text) <= width else text[: width - 1] + "\u2026"

    lines = []
    header = " \u2502 ".join(truncate(c, w).ljust(w) for c, w in zip(columns, widths))
    lines.append(header)
    lines.append("\u2500" * len(header))
    for row in str_rows:
        line = " \u2502 ".join(truncate(cell, w).ljust(w) for cell, w in zip(row, widths))
        lines.append(line)

    capped = " (capped)" if row_count >= 1000 else ""
    lines.append(f"\n{row_count} row{'s' if row_count != 1 else ''}{capped} · {elapsed_ms} ms")
    return "\n".join(lines)


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def _csv_cell(value: Any, *, formula_safe: bool) -> Any:
    if value is None:
        return ""
    if formula_safe and isinstance(value, str):
        if value.startswith(_FORMULA_PREFIXES) or (
            len(value) > 0 and ord(value[0]) < 32
        ):
            return "'" + value
        stripped = value.lstrip(" \t\r\n")
        if stripped.startswith(_FORMULA_PREFIXES):
            return "'" + value
    return value


def format_csv(columns: list[str], rows: list[list], *, formula_safe: bool = True) -> str:
    """Export query results as a standard RFC-4180 CSV string."""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow([_csv_cell(c, formula_safe=formula_safe) for c in columns])
    for row in rows:
        writer.writerow([_csv_cell(cell, formula_safe=formula_safe) for cell in row])
    return output.getvalue()


def format_records_table(headers: list[str], items: list[dict[str, Any]], keys: list[str]) -> str:
    """Format an arbitrary list of objects as an aligned CLI table."""
    if not items:
        return "(none)"
    rows = [[str(item.get(k, "")) for k in keys] for item in items]
    return format_table(headers, rows, len(items), 0.0).split("\n\n")[0]


def format_schema(tables: dict) -> str:
    """Format schema metadata as an indented tree."""
    if not tables:
        return "(no permitted tables)"
    lines = []
    for table, columns in tables.items():
        lines.append(f"  {table}")
        if isinstance(columns, dict):
            for col, dtype in columns.items():
                lines.append(f"    {col}: {dtype}")
        elif isinstance(columns, list):
            for col in columns:
                lines.append(f"    {col}")
    return "\n".join(lines)


def format_examples(examples: list[str]) -> str:
    """Format example question titles."""
    if not examples:
        return "(no examples available)"
    return "\n".join(f"  • {title}" for title in examples)


def format_clarification(message: str, choices: list[dict[str, str]]) -> str:
    """Format an interactive clarification request with numbered options."""
    lines = [f"{message}\n"]
    for idx, choice in enumerate(choices, 1):
        col = choice.get("column", "")
        q = choice.get("question", "")
        lines.append(f"  [{idx}] {col}  \u2192  {q}")
    return "\n".join(lines)


def format_overview(tables: dict, question_examples: list[str]) -> str:
    """Format a dataset overview with starter questions and suggested queries."""
    lines = ["Dataset Overview (based on permitted schema):"]
    if tables:
        lines.append("\nPermitted Tables & Columns:")
        for table, cols in tables.items():
            col_list = list(cols.keys()) if isinstance(cols, dict) else list(cols)
            lines.append(f"  \u2022 {table}: {', '.join(col_list)}")

    if question_examples:
        lines.append("\nStarter questions to try:")
        for example in question_examples:
            lines.append(f"  \u2022 /ask {example}")

    if tables:
        lines.append("\nSuggested queries:")
        for table, cols in tables.items():
            col_list = list(cols.keys()) if isinstance(cols, dict) else list(cols)
            preview = ", ".join(f'"{c}"' for c in col_list[:3])
            lines.append(f'  \u2022 /sql SELECT COUNT(*) AS row_count FROM "{table}"')
            if preview:
                lines.append(f'  \u2022 /sql SELECT {preview} FROM "{table}" LIMIT 10')

    return "\n".join(lines)


def format_generation(gen: dict) -> str:
    """Format a generation response showing SQL and metadata."""
    lines = []
    lines.append(gen["sql"])
    meta = []
    if gen.get("provider"):
        if gen["provider"] == "morphy-template":
            meta.append("Built from permitted columns")
            meta.append("morphy-template")
        else:
            meta.append(gen["provider"])
    if gen.get("attempts"):
        meta.append(f"{gen['attempts']} attempt{'s' if gen['attempts'] != 1 else ''}")
    if gen.get("cache"):
        meta.append(f"cache {gen['cache']}")
    if meta:
        lines.append(f"({' · '.join(meta)})")
    return "\n".join(lines)


def format_json(data: Any) -> str:
    """Pretty-print arbitrary data as JSON."""
    return json.dumps(data, indent=2, default=str)


def format_banner(
    *,
    version: str = "0.5.0",
    engine_url: str = "http://127.0.0.1:8000",
    database: Any = None,
    user_email: Any = None,
    org_name: Any = None,
) -> str:
    """Render the stylish Claude-Code-inspired ASCII brand banner."""
    ORANGE = "\033[38;5;208m"
    DIM = "\033[90m"
    BOLD = "\033[1m"
    GREEN = "\033[92m"
    RESET = "\033[0m"
    WHITE = "\033[97m"
    CYAN = "\033[96m"

    logo = f"""
{ORANGE}{BOLD}  ███╗   ███╗ ██████╗ ██████╗ ██████╗ ██╗  ██╗██╗   ██╗
  ████╗ ████║██╔═══██╗██╔══██╗██╔══██╗██║  ██║╚██╗ ██╔╝
  ██╔████╔██║██║   ██║██████╔╝██████╔╝███████║ ╚████╔╝ 
  ██║╚██╔╝██║██║   ██║██╔══██╗██╔═══╝ ██╔══██║  ╚██╔╝  
  ██║ ╚═╝ ██║╚██████╔╝██║  ██║██║     ██║  ██║   ██║   
  ╚═╝     ╚═╝ ╚═════╝ ╚═╝  ╚═╝╚═╝     ╚═╝  ╚═╝   ╚═╝   {RESET}
  {DIM}Governed Natural-Language Database Terminal{RESET}  {CYAN}v{version}{RESET}"""

    lines = [logo]
    if database:
        db_label = f"{org_name}/{database}" if org_name else str(database)
        lines.append(f"  {GREEN}●{RESET} Database:  {WHITE}{BOLD}{db_label}{RESET} {DIM}(live query mode){RESET}")
        if user_email:
            lines.append(f"  {GREEN}●{RESET} User:      {WHITE}{BOLD}{user_email}{RESET}")
    else:
        lines.append(f"  {GREEN}●{RESET} Workspace: {WHITE}{BOLD}SAMPLE{RESET} {DIM}(synthetic commerce · APAC policy){RESET}")

    lines.append(f"  {GREEN}●{RESET} Engine:    {WHITE}{BOLD}{engine_url}{RESET}")
    lines.append(f"\n  {DIM}Type {CYAN}/help{DIM} for commands · {CYAN}Tab{DIM} to autocomplete · {CYAN}Ctrl+C{DIM} to clear · {CYAN}Ctrl+D{DIM} to exit{RESET}\n")
    return "\n".join(lines)
