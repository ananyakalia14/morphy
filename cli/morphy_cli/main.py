"""MORPHY governed query terminal.

Supports both interactive (REPL with prompt-toolkit) and noninteractive
(--sql) modes. Install with ``python -m pip install -e ./cli``.
"""

import argparse
import sys
from uuid import UUID

from .auth import AuthManager
from .client import EngineError, MorphyClient
from .doctor import collect_diagnostics, format_doctor_report
from .formatting import format_csv, format_json, format_table

import httpx


def _run_doctor(argv: list[str]) -> None:
    doc_parser = argparse.ArgumentParser(
        prog="morphy doctor",
        description="Inspect CLI, engine, local Ollama, Docker, and system readiness",
    )
    doc_parser.add_argument(
        "--url",
        default="http://127.0.0.1:8000",
        help="Engine base URL (default: http://127.0.0.1:8000)",
    )
    doc_parser.add_argument(
        "--json",
        action="store_true",
        help="Output diagnostics as JSON",
    )
    args = doc_parser.parse_args(argv)
    try:
        report = collect_diagnostics(engine_url=args.url)
    except ValueError as exc:
        doc_parser.error(str(exc))
    if args.json:
        print(format_json(report))
    else:
        print(format_doctor_report(report))


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "doctor":
        _run_doctor(sys.argv[2:])
        return

    parser = argparse.ArgumentParser(
        prog="morphy",
        description="MORPHY — governed natural-language database terminal",
        epilog=(
            "Examples:\n"
            "  morphy                            Open the sample REPL\n"
            "  morphy doctor                     Check CLI, engine, Ollama, and Docker readiness\n"
            "  morphy --database <UUID>          Query an organization database\n"
            "  morphy --sql 'SELECT 1'           Run one query and exit\n"
            "  morphy --sql 'SELECT 1' --json    Output results in JSON format\n"
            "  morphy --sql 'SELECT 1' --csv     Output results in CSV format\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8000",
        help="Engine base URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--sql",
        metavar="QUERY",
        help="Run one read-only SQL query and exit",
    )
    parser.add_argument(
        "--database",
        type=UUID,
        metavar="UUID",
        help="Query an organization database using saved session or MORPHY_ACCESS_TOKEN",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output noninteractive query results as JSON",
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        help="Output noninteractive query results as CSV (formula-safe by default)",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Disable CSV formula-injection neutralization when using --csv",
    )
    args = parser.parse_args()

    auth = AuthManager()
    auth.restore_session()

    try:
        client = MorphyClient(
            args.url,
            args.database,
            token=lambda: auth.get_valid_token(),
        )
    except SystemExit as exc:
        parser.error(str(exc))

    # Noninteractive mode: execute single SQL statement and exit
    if args.sql:
        try:
            result = client.query(args.sql)
            if args.json:
                print(format_json(result))
            elif args.csv:
                print(
                    format_csv(
                        result["columns"],
                        result["rows"],
                        formula_safe=not args.raw,
                    ),
                    end="",
                )
            else:
                print(
                    format_table(
                        result["columns"],
                        result["rows"],
                        result["row_count"],
                        result["elapsed_ms"],
                    )
                )
        except EngineError as error:
            print(f"Error: {error.detail}", file=sys.stderr)
            if error.status_code >= 500:
                sys.exit(2)
            sys.exit(1)
        except httpx.HTTPError as error:
            print(f"Network error: {error}", file=sys.stderr)
            sys.exit(2)
        except KeyboardInterrupt:
            print("\nCancelled.", file=sys.stderr)
            sys.exit(130)
        finally:
            client.close()
        return

    # Interactive REPL mode
    try:
        from .shell import run_repl

        run_repl(client, auth_manager=auth)
    except KeyboardInterrupt:
        print()
        sys.exit(130)
    finally:
        client.close()
