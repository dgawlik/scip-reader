"""Command-line interface for scip-reader."""

from __future__ import annotations

import argparse
import contextlib
import sys
from collections.abc import Sequence
from pathlib import Path

import duckdb

from scip_reader import __version__
from scip_reader.analyze import cmd_analyze, list_checks
from scip_reader.db import DebugConnection, connect_db, find_database
from scip_reader.queries import (
    cmd_code,
    cmd_deps,
    cmd_info,
    cmd_members,
    cmd_query,
    cmd_rdeps,
    cmd_refs,
    cmd_search,
    cmd_symbols,
)
from scip_reader.source import SourceResolver
from scip_reader.unpacker import unpack_scip_to_duckdb


def _make_shared_parent() -> argparse.ArgumentParser:
    """Shared options accepted either before or after a subcommand."""
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "-d",
        "--db",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="Path to DuckDB database (default: auto-discover index.duckdb or $SCIP_READER_DB)",
    )
    parent.add_argument(
        "--root",
        default=argparse.SUPPRESS,
        metavar="DIR",
        help="Project root directory for reading source files (overrides SCIP project_root)",
    )
    parent.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Log executed SQL queries to stderr (also SCIP_READER_DEBUG=1)",
    )
    return parent


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    shared = _make_shared_parent()

    parser = argparse.ArgumentParser(
        prog="scip-reader",
        description=(
            "Unpack SCIP protobuf index files into DuckDB tables and query code intelligence "
            "(scip-cli compatible commands)."
        ),
        parents=[shared],
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # unpack
    p_unpack = sub.add_parser(
        "unpack",
        help="Read a .scip (or .scip.gz) protobuf index and dump all tables to DuckDB",
        description="Stream a SCIP protobuf index file and materialize tables, views, and indexes in DuckDB.",
    )
    p_unpack.add_argument("scip_file", help="Path to input .scip (or .scip.gz) file")
    p_unpack.add_argument(
        "-o",
        "--output",
        metavar="DB_PATH",
        help="Output DuckDB path (default: index.duckdb in current directory)",
    )
    p_unpack.add_argument(
        "--skip-local",
        action="store_true",
        help="Skip local symbols and local-only occurrences for a smaller database",
    )
    p_unpack.add_argument(
        "--no-text",
        action="store_true",
        help="Do not store embedded Document.text contents in DuckDB",
    )
    p_unpack.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress summary output",
    )

    # info
    p_info = sub.add_parser(
        "info",
        parents=[shared],
        help="Show index metadata, table counts, languages, and optional schema",
    )
    p_info.add_argument(
        "--schema",
        action="store_true",
        help="Include full DuckDB table and column schema",
    )

    # refs
    p_refs = sub.add_parser(
        "refs",
        parents=[shared],
        help="Find references to one or more symbols",
    )
    p_refs.add_argument("symbols", nargs="+", metavar="SYMBOL", help="Symbol name(s) to look up")
    p_refs.add_argument("--path", dest="path_prefix", metavar="PREFIX", help="Filter references to path prefix")
    p_refs.add_argument("--kind", metavar="KIND", help="Filter by symbol kind (function, class, method, ...)")
    p_refs.add_argument("--limit", type=int, default=10, help="Max results (default: 10, 0=unlimited)")
    p_refs.add_argument("--paths-only", action="store_true", help="Print unique referencing file paths only")
    p_refs.add_argument("--include-defs", action="store_true", help="Include definition locations in output")
    p_refs.add_argument(
        "--include-impls",
        action="store_true",
        help="Include references to related/implemented symbols via SCIP relationships",
    )
    p_refs.add_argument("--no-snippet", action="store_true", help="Omit source line text")

    # code
    p_code = sub.add_parser(
        "code",
        parents=[shared],
        help="Show definition source code snippets for one or more symbols",
    )
    p_code.add_argument("symbols", nargs="+", metavar="SYMBOL", help="Symbol name(s) (e.g. greet, Widget.run)")
    p_code.add_argument("--path", dest="path_prefix", metavar="PREFIX", help="Filter definitions to path prefix")
    p_code.add_argument("--kind", metavar="KIND", help="Filter by symbol kind")
    p_code.add_argument("--limit", type=int, default=10, help="Max definitions per query (default: 10)")
    p_code.add_argument("--max-lines", type=int, default=None, help="Max lines per body (default: 80, 0=unlimited)")
    p_code.add_argument("--full", action="store_true", help="Show full definition body without line limit")
    p_code.add_argument("--doc", action="store_true", help="Include SCIP docstring comments above body")

    # search
    p_search = sub.add_parser(
        "search",
        parents=[shared],
        help="Search symbols by name pattern(s)",
    )
    p_search.add_argument("patterns", nargs="+", metavar="PATTERN", help="Name pattern(s) (OR'd)")
    p_search.add_argument("--path", dest="path_prefix", metavar="PREFIX", help="Filter to path prefix")
    p_search.add_argument("--kind", metavar="KIND", help="Filter by symbol kind")
    p_search.add_argument("--limit", type=int, default=10, help="Max results (default: 10, 0=unlimited)")
    p_search.add_argument("--include-external", action="store_true", help="Include external (undefined) symbols")
    p_search.add_argument("--include-local", action="store_true", help="Include local symbols")
    p_search.add_argument("--names-only", action="store_true", help="Print unique symbol names only")
    p_search.add_argument("--paths-only", action="store_true", help="Print unique defining file paths only")
    p_search.add_argument("--regex", action="store_true", help="Treat patterns as regular expressions")

    # symbols
    p_symbols = sub.add_parser(
        "symbols",
        parents=[shared],
        help="List all symbols defined in a file (bare filename OK)",
    )
    p_symbols.add_argument("file", metavar="FILE", help="File path or bare filename")
    p_symbols.add_argument("--kind", metavar="KIND", help="Filter by symbol kind")
    p_symbols.add_argument("--freq", action="store_true", help="Sort by reference frequency descending")
    p_symbols.add_argument("--include-local", action="store_true", help="Include local symbols")
    p_symbols.add_argument("--limit", type=int, default=0, help="Max results (default: 0=all)")

    # rdeps
    p_rdeps = sub.add_parser(
        "rdeps",
        parents=[shared],
        help="List files that depend on (import/reference) a file",
    )
    p_rdeps.add_argument("file", metavar="FILE", help="Target file path or bare filename")
    p_rdeps.add_argument("--limit", type=int, default=0, help="Max results (default: 0=all)")
    p_rdeps.add_argument("--counts", action="store_true", help="Prefix each path with reference count (or depth)")
    p_rdeps.add_argument("--transitive", action="store_true", help="Include transitive reverse dependencies")

    # deps
    p_deps = sub.add_parser(
        "deps",
        parents=[shared],
        help="List outbound dependencies of a file or symbol",
    )
    p_deps.add_argument("target", metavar="TARGET", help="File path or symbol name")
    p_deps.add_argument("--path", dest="path_prefix", metavar="PREFIX", help="Disambiguate symbol by path prefix")
    p_deps.add_argument("--limit", type=int, default=50, help="Max results (default: 50, 0=unlimited)")
    p_deps.add_argument("--paths-only", action="store_true", help="Print unique target file paths only")
    p_deps.add_argument("--include-external", action="store_true", help="Include external package symbols")
    mode_grp = p_deps.add_mutually_exclusive_group()
    mode_grp.add_argument("--file", dest="force_mode", action="store_const", const="file", help="Treat target as file")
    mode_grp.add_argument("--symbol", dest="force_mode", action="store_const", const="symbol", help="Treat target as symbol")

    # members
    p_members = sub.add_parser(
        "members",
        parents=[shared],
        help="List members of a class, interface, struct, trait, enum, or module",
    )
    p_members.add_argument("symbol", metavar="SYMBOL", help="Parent symbol name")
    p_members.add_argument("--path", dest="path_prefix", metavar="PREFIX", help="Filter parent symbol by path prefix")
    p_members.add_argument("--kind", metavar="KIND", help="Filter members by kind")
    p_members.add_argument("--limit", type=int, default=0, help="Max results (default: 0=all)")
    p_members.add_argument("--names-only", action="store_true", help="Print bare member names only")

    # query
    p_query = sub.add_parser(
        "query",
        parents=[shared],
        help="Execute SQL directly against the DuckDB database (read-only by default)",
    )
    p_query.add_argument("sql", metavar="SQL", help="SQL query string, or '-' to read from stdin")
    p_query.add_argument(
        "--format",
        dest="fmt",
        choices=("tsv", "csv", "json", "jsonl", "table"),
        default="tsv",
        help="Output format (default: tsv)",
    )
    p_query.add_argument("--write", action="store_true", help="Open database read-write")
    p_query.add_argument("--no-header", action="store_true", help="Omit header row (tsv/csv/table)")

    # analyze
    p_analyze = sub.add_parser(
        "analyze",
        parents=[shared],
        help="Run SQL health dashboards (dead exports, cycles, coupling, bottlenecks)",
    )
    p_analyze.add_argument("target", nargs="?", default=None, help="Optional project dir, file, or symbol target")
    p_analyze.add_argument("--list-checks", action="store_true", help="List available check names and exit")
    p_analyze.add_argument(
        "--check",
        action="append",
        dest="checks",
        metavar="NAME",
        help="Run only specified check(s) (repeatable or comma-separated)",
    )
    p_analyze.add_argument(
        "--priority",
        action="append",
        dest="priorities",
        metavar="LEVEL",
        help="Filter by priority tier: high, medium, low (or 1, 2, 3)",
    )
    p_analyze.add_argument("--limit", type=int, default=20, help="Global finding row budget (default: 20, 0=unlimited)")
    p_analyze.add_argument(
        "--per-check-limit",
        type=int,
        default=0,
        help="Max finding rows per check section (default: 0=unlimited)",
    )
    p_analyze.add_argument("--include-tests", action="store_true", help="Include test files in project/dir analysis")

    return parser


def _configure_stdio() -> None:
    """Ensure UTF-8 output on Windows consoles where default encoding may be cp1252."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 0

    try:
        return _dispatch(args)
    except BrokenPipeError:
        return 0
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except duckdb.Error as exc:
        print(f"DuckDB error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _dispatch(args: argparse.Namespace) -> int:
    cmd = args.command
    debug = bool(getattr(args, "debug", False))
    explicit_db = getattr(args, "db", None)
    explicit_root = getattr(args, "root", None)

    if cmd == "unpack":
        out_path = Path(args.output) if args.output else Path.cwd() / "index.duckdb"
        stats = unpack_scip_to_duckdb(
            args.scip_file,
            out_path,
            skip_local=args.skip_local,
            store_text=not args.no_text,
        )
        if not args.quiet:
            size_mb = stats.db_size_bytes / (1024 * 1024)
            size_str = (
                f"{size_mb:.2f} MB"
                if size_mb >= 1.0
                else f"{stats.db_size_bytes / 1024:.1f} KB"
            )
            print(
                f"Unpacked {stats.scip_path.name} -> {stats.db_path} ({size_str}) in {stats.elapsed_seconds:.2f}s"
            )
            print(
                f"  documents={stats.documents:,}  symbols={stats.symbols:,}  "
                f"occurrences={stats.occurrences:,}  relationships={stats.relationships:,}  "
                f"diagnostics={stats.diagnostics:,}  file_deps={stats.file_deps:,}"
            )
        return 0

    if cmd == "analyze" and args.list_checks:
        return list_checks()

    db_path = find_database(explicit_db)

    if cmd == "query":
        return cmd_query(
            db_path,
            args.sql,
            fmt=args.fmt,
            write=args.write,
            no_header=args.no_header,
            debug=debug,
        )

    conn = connect_db(db_path, read_only=True)
    with DebugConnection(conn, debug=debug) as db:
        if cmd == "info":
            return cmd_info(db, db_path, show_schema=args.schema)

        if cmd == "refs":
            source = SourceResolver(db, db_path, explicit_root=explicit_root)
            return cmd_refs(
                db,
                source,
                args.symbols,
                path_prefix=args.path_prefix,
                kind=args.kind,
                limit=args.limit,
                paths_only=args.paths_only,
                include_defs=args.include_defs,
                include_impls=args.include_impls,
                no_snippet=args.no_snippet,
            )

        if cmd == "code":
            source = SourceResolver(db, db_path, explicit_root=explicit_root)
            max_lines = 0 if args.full else args.max_lines
            return cmd_code(
                db,
                source,
                args.symbols,
                path_prefix=args.path_prefix,
                kind=args.kind,
                limit=args.limit,
                max_lines=max_lines,
                show_doc=args.doc,
            )

        if cmd == "search":
            return cmd_search(
                db,
                args.patterns,
                path_prefix=args.path_prefix,
                kind=args.kind,
                limit=args.limit,
                include_external=args.include_external,
                include_local=args.include_local,
                names_only=args.names_only,
                paths_only=args.paths_only,
                use_regex=args.regex,
            )

        if cmd == "symbols":
            return cmd_symbols(
                db,
                args.file,
                kind=args.kind,
                freq=args.freq,
                include_local=args.include_local,
                limit=args.limit,
            )

        if cmd == "rdeps":
            return cmd_rdeps(
                db,
                args.file,
                limit=args.limit,
                counts=args.counts,
                transitive=args.transitive,
            )

        if cmd == "deps":
            return cmd_deps(
                db,
                args.target,
                path_prefix=args.path_prefix,
                limit=args.limit,
                paths_only=args.paths_only,
                include_external=args.include_external,
                force_mode=args.force_mode,
            )

        if cmd == "members":
            return cmd_members(
                db,
                args.symbol,
                path_prefix=args.path_prefix,
                kind=args.kind,
                limit=args.limit,
                names_only=args.names_only,
            )

        if cmd == "analyze":
            return cmd_analyze(
                db,
                args.target,
                checks=args.checks,
                priorities=args.priorities,
                limit=args.limit,
                per_check_limit=args.per_check_limit,
                include_tests=args.include_tests,
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
