"""SQL health dashboards for SCIP DuckDB indexes (scip-cli `analyze` equivalent)."""

from __future__ import annotations

import sys
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from scip_reader.db import DebugConnection
from scip_reader.queries import (
    DocumentMatch,
    SymbolMatch,
    resolve_documents,
    resolve_symbols,
)
from scip_reader.reader import normalize_relative_path

PRIORITY_ORDER = ("high", "medium", "low")
PRIORITY_ALIASES = {"1": "high", "2": "medium", "3": "low"}

# SQL expression identifying test files across JS/TS, Python, Go, Rust, Java, etc.
TEST_PATH_SQL = """(
    lower({col}) LIKE 'tests/%'
    OR lower({col}) LIKE 'test/%'
    OR lower({col}) LIKE '%/tests/%'
    OR lower({col}) LIKE '%/test/%'
    OR lower({col}) LIKE '%/__tests__/%'
    OR lower({col}) LIKE '%.test.%'
    OR lower({col}) LIKE '%.spec.%'
    OR lower({col}) LIKE '%_test.%'
    OR lower({col}) LIKE 'test_%'
    OR lower({col}) LIKE '%/test_%'
    OR lower({col}) = 'conftest.py'
    OR lower({col}) LIKE '%/conftest.py'
)"""

_TYPE_KINDS_SQL = (
    "('class', 'interface', 'struct', 'trait', 'enum', 'type', 'type_alias', 'protocol', 'union', 'type_class')"
)
_FUNC_KINDS_SQL = "('function', 'method', 'static_method', 'singleton_method')"
_EXCLUDED_EXPORT_KINDS_SQL = "('parameter', 'type_parameter', 'local', 'namespace', 'module', 'package', 'file')"


@dataclass(frozen=True, slots=True)
class CheckDef:
    """Metadata for a single named health check."""

    name: str
    priority: str
    scope: str  # "project", "file", "both"
    title: str
    description: str


CHECKS: tuple[CheckDef, ...] = (
    CheckDef("cycles", "high", "project", "Import cycles", "Circular file dependency cycles"),
    CheckDef("dead_exports", "high", "both", "Dead exports", "Public symbols with no cross-file references"),
    CheckDef("dead_files", "high", "project", "Dead files", "Files with zero inbound file dependencies"),
    CheckDef("stale_types", "high", "both", "Stale types", "Classes/interfaces/types with no external references"),
    CheckDef("same_file_only", "medium", "both", "Same-file only", "Non-private symbols used only inside their defining file"),
    CheckDef("change_surface", "medium", "file", "Change surface", "Exported symbols in a file ranked by external consumers"),
    CheckDef("unused_imports", "medium", "file", "Unused imports", "Imported symbols with no other usage in the file"),
    CheckDef("single_importer_files", "low", "project", "Single-importer files", "Files imported by only a single file"),
    CheckDef("test_only_consumers", "low", "both", "Test-only consumers", "Production symbols only referenced from test files"),
    CheckDef("single_use_imports", "low", "file", "Single-use imports", "Symbols imported once in this file and used once"),
    CheckDef("coupling", "low", "project", "Coupling hotspots", "Files with highest fan-in + fan-out"),
    CheckDef("bottlenecks", "low", "project", "Bottleneck symbols", "Symbols referenced by the most distinct files"),
    CheckDef("hotspots", "low", "project", "File hotspots", "Files with the most definitions and references"),
    CheckDef("one_line_exports", "low", "both", "One-line exports", "Small exported functions/methods (<= 3 lines)"),
)

CHECK_BY_NAME: dict[str, CheckDef] = {c.name: c for c in CHECKS}


def list_checks() -> int:
    """Print all available analyze checks."""
    for prio in PRIORITY_ORDER:
        for chk in CHECKS:
            if chk.priority == prio:
                print(f"[{chk.priority:<6}] {chk.name:<24} ({chk.scope:<7})  {chk.description}")
    return 0


def _parse_priorities(priority_specs: list[str] | None) -> set[str]:
    if not priority_specs:
        return set(PRIORITY_ORDER)
    selected: set[str] = set()
    for spec in priority_specs:
        for part in spec.split(","):
            token = part.strip().lower()
            token = PRIORITY_ALIASES.get(token, token)
            if token not in PRIORITY_ORDER:
                raise ValueError(f"Unknown priority '{token}'. Expected high, medium, low (or 1, 2, 3).")
            selected.add(token)
    return selected


def _parse_checks(check_specs: list[str] | None) -> set[str] | None:
    if not check_specs:
        return None
    selected: set[str] = set()
    for spec in check_specs:
        for part in spec.split(","):
            token = part.strip().lower()
            if not token:
                continue
            if token not in CHECK_BY_NAME:
                valid = ", ".join(c.name for c in CHECKS)
                raise ValueError(f"Unknown check '{token}'. Available: {valid}")
            selected.add(token)
    return selected


def _is_test_path(path: str) -> bool:
    p = path.lower()
    return (
        p.startswith(("tests/", "test/", "test_"))
        or "/tests/" in p
        or "/test/" in p
        or "/__tests__/" in p
        or ".test." in p
        or ".spec." in p
        or "_test." in p
        or "/test_" in p
        or p == "conftest.py"
        or p.endswith("/conftest.py")
    )


def _find_dependency_cycles(edges: list[tuple[str, str]]) -> list[list[str]]:
    """Find strongly connected components of size >= 2 using iterative Tarjan's algorithm."""
    adj: dict[str, list[str]] = defaultdict(list)
    nodes: set[str] = set()
    for u, v in edges:
        if u != v:
            adj[u].append(v)
            nodes.add(u)
            nodes.add(v)

    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    for start in sorted(nodes):
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, ni = call_stack[-1]
            neighbors = adj.get(v, ())
            if ni < len(neighbors):
                call_stack[-1] = (v, ni + 1)
                w = neighbors[ni]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack and indices[w] < lowlink[v]:
                    lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) >= 2:
                        sccs.append(sorted(comp))

    sccs.sort(key=lambda c: (-len(c), c[0]))
    return sccs


def _doc_filter_sql(
    alias: str,
    *,
    dir_prefix: str | None = None,
    doc_id: int | None = None,
    include_tests: bool = False,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if doc_id is not None:
        clauses.append(f"{alias}.doc_id = ?")
        params.append(doc_id)
    elif dir_prefix:
        clauses.append(f"({alias}.relative_path = ? OR {alias}.relative_path LIKE ?)")
        params.extend([dir_prefix, f"{dir_prefix}/%"])
    if not include_tests and doc_id is None:
        clauses.append(f"NOT {TEST_PATH_SQL.format(col=f'{alias}.relative_path')}")
    return (" AND ".join(clauses) if clauses else "TRUE"), params


def _run_check(
    db: DebugConnection,
    check_name: str,
    *,
    dir_prefix: str | None = None,
    doc: DocumentMatch | None = None,
    include_tests: bool = False,
    fetch_limit: int = 200,
) -> list[str]:
    """Execute a single check and return formatted finding rows."""
    doc_id = doc.doc_id if doc else None
    d_where, d_params = _doc_filter_sql(
        "d", dir_prefix=dir_prefix, doc_id=doc_id, include_tests=include_tests
    )

    if check_name == "cycles":
        edge_clauses: list[str] = []
        edge_params: list[Any] = []
        if dir_prefix:
            edge_clauses.append("(from_path LIKE ? AND to_path LIKE ?)")
            edge_params.extend([f"{dir_prefix}/%", f"{dir_prefix}/%"])
        if not include_tests:
            edge_clauses.append(f"NOT {TEST_PATH_SQL.format(col='from_path')}")
            edge_clauses.append(f"NOT {TEST_PATH_SQL.format(col='to_path')}")
        where = " AND ".join(edge_clauses) if edge_clauses else "TRUE"
        edges = db.fetchall(f"SELECT from_path, to_path FROM file_deps WHERE {where}", edge_params)
        sccs = _find_dependency_cycles([(u, v) for u, v in edges])
        return [
            f"cycle ({len(comp)} files): " + " <-> ".join(comp)
            for comp in sccs[:fetch_limit]
        ]

    if check_name == "dead_exports":
        rows = db.fetchall(
            f"""
            SELECT d.relative_path, COALESCE(s.def_start_line, 0) AS line, s.kind, s.short_name
            FROM symbols s
            JOIN documents d ON s.def_doc_id = d.doc_id
            WHERE {d_where}
              AND s.is_local = FALSE
              AND s.kind NOT IN {_EXCLUDED_EXPORT_KINDS_SQL}
              AND s.display_name NOT LIKE '\\_%' ESCAPE '\\'
              AND NOT EXISTS (
                  SELECT 1
                  FROM occurrences o
                  WHERE o.symbol_id = s.symbol_id
                    AND o.is_definition = FALSE
                    AND o.doc_id <> s.def_doc_id
              )
            ORDER BY d.relative_path, line, s.short_name
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        return [f"{p}:{ln + 1}  {k} {n}" for p, ln, k, n in rows]

    if check_name == "dead_files":
        rows = db.fetchall(
            f"""
            SELECT d.relative_path, COUNT(s.symbol_id) AS def_count
            FROM documents d
            LEFT JOIN symbols s ON s.def_doc_id = d.doc_id AND s.is_local = FALSE
            WHERE {d_where}
              AND NOT EXISTS (
                  SELECT 1 FROM file_deps fd WHERE fd.to_doc_id = d.doc_id
              )
            GROUP BY d.doc_id, d.relative_path
            ORDER BY d.relative_path
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        return [f"{p}  ({cnt} symbols)" for p, cnt in rows]

    if check_name == "stale_types":
        rows = db.fetchall(
            f"""
            SELECT d.relative_path, COALESCE(s.def_start_line, 0) AS line, s.kind, s.short_name
            FROM symbols s
            JOIN documents d ON s.def_doc_id = d.doc_id
            WHERE {d_where}
              AND s.is_local = FALSE
              AND s.kind IN {_TYPE_KINDS_SQL}
              AND s.display_name NOT LIKE '\\_%' ESCAPE '\\'
              AND NOT EXISTS (
                  SELECT 1
                  FROM occurrences o
                  WHERE o.symbol_id = s.symbol_id
                    AND o.is_definition = FALSE
                    AND o.doc_id <> s.def_doc_id
              )
            ORDER BY d.relative_path, line, s.short_name
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        return [f"{p}:{ln + 1}  {k} {n}" for p, ln, k, n in rows]

    if check_name == "same_file_only":
        rows = db.fetchall(
            f"""
            SELECT
                d.relative_path,
                COALESCE(s.def_start_line, 0) AS line,
                s.kind,
                s.short_name,
                COUNT(o.occ_id) FILTER (WHERE o.doc_id = s.def_doc_id AND o.is_definition = FALSE) AS same_refs,
                COUNT(o.occ_id) FILTER (WHERE o.doc_id <> s.def_doc_id AND o.is_definition = FALSE) AS ext_refs
            FROM symbols s
            JOIN documents d ON s.def_doc_id = d.doc_id
            LEFT JOIN occurrences o ON o.symbol_id = s.symbol_id
            WHERE {d_where}
              AND s.is_local = FALSE
              AND s.kind NOT IN {_EXCLUDED_EXPORT_KINDS_SQL}
              AND s.display_name NOT LIKE '\\_%' ESCAPE '\\'
            GROUP BY s.symbol_id, d.relative_path, line, s.kind, s.short_name
            HAVING same_refs > 0 AND ext_refs = 0
            ORDER BY same_refs DESC, d.relative_path, line
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        return [f"{p}:{ln + 1}  {k} {n}  ({sr} same-file refs)" for p, ln, k, n, sr, _ in rows]

    if check_name == "change_surface" and doc is not None:
        rows = db.fetchall(
            f"""
            SELECT
                COALESCE(s.def_start_line, 0) AS line,
                s.kind,
                s.short_name,
                COUNT(DISTINCT o.doc_id) AS ext_files,
                COUNT(o.occ_id) AS ext_refs
            FROM symbols s
            JOIN occurrences o ON o.symbol_id = s.symbol_id
            WHERE s.def_doc_id = ?
              AND s.is_local = FALSE
              AND o.is_definition = FALSE
              AND o.doc_id <> s.def_doc_id
            GROUP BY s.symbol_id, line, s.kind, s.short_name
            ORDER BY ext_files DESC, ext_refs DESC, s.short_name
            LIMIT {fetch_limit}
            """,
            [doc.doc_id],
        )
        return [
            f"{doc.relative_path}:{ln + 1}  {k} {n}  ({ef} files, {er} refs)"
            for ln, k, n, ef, er in rows
        ]

    if check_name == "unused_imports" and doc is not None:
        rows = db.fetchall(
            f"""
            SELECT
                MIN(o.start_line) AS line,
                s.short_name,
                s.kind
            FROM occurrences o
            JOIN symbols s ON o.symbol_id = s.symbol_id
            WHERE o.doc_id = ?
              AND o.is_import = TRUE
              AND NOT EXISTS (
                  SELECT 1
                  FROM occurrences o2
                  WHERE o2.doc_id = o.doc_id
                    AND o2.symbol_id = o.symbol_id
                    AND o2.is_import = FALSE
              )
            GROUP BY o.symbol_id, s.short_name, s.kind
            ORDER BY line, s.short_name
            LIMIT {fetch_limit}
            """,
            [doc.doc_id],
        )
        return [f"{doc.relative_path}:{ln + 1}  {k} {n}" for ln, n, k in rows]

    if check_name == "single_use_imports" and doc is not None:
        rows = db.fetchall(
            f"""
            SELECT
                MIN(o.start_line) AS line,
                s.short_name,
                s.kind
            FROM occurrences o
            JOIN symbols s ON o.symbol_id = s.symbol_id
            WHERE o.doc_id = ?
              AND o.is_import = TRUE
            GROUP BY o.symbol_id, s.short_name, s.kind
            HAVING (
                SELECT COUNT(*)
                FROM occurrences o2
                WHERE o2.symbol_id = o.symbol_id
                  AND o2.is_definition = FALSE
                  AND o2.is_import = FALSE
            ) = 1
            ORDER BY line, s.short_name
            LIMIT {fetch_limit}
            """,
            [doc.doc_id],
        )
        return [f"{doc.relative_path}:{ln + 1}  {k} {n}" for ln, n, k in rows]

    if check_name == "single_importer_files":
        rows = db.fetchall(
            f"""
            SELECT
                d.relative_path,
                MIN(fd.from_path) AS sole_importer,
                COUNT(*) AS importer_count
            FROM documents d
            JOIN file_deps fd ON fd.to_doc_id = d.doc_id
            WHERE {d_where}
            GROUP BY d.doc_id, d.relative_path
            HAVING COUNT(*) = 1
            ORDER BY d.relative_path
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        out: list[str] = []
        for target_path, importer, _ in rows:
            tag = " [test-only]" if _is_test_path(importer) else ""
            out.append(f"{target_path}  <- {importer}{tag}")
        return out

    if check_name == "test_only_consumers":
        test_expr = TEST_PATH_SQL.format(col="d_ref.relative_path")
        rows = db.fetchall(
            f"""
            SELECT
                d.relative_path,
                COALESCE(s.def_start_line, 0) AS line,
                s.kind,
                s.short_name,
                COUNT(DISTINCT o.doc_id) AS test_files
            FROM symbols s
            JOIN documents d ON s.def_doc_id = d.doc_id
            JOIN occurrences o ON o.symbol_id = s.symbol_id
                AND o.is_definition = FALSE
                AND o.doc_id <> s.def_doc_id
            JOIN documents d_ref ON o.doc_id = d_ref.doc_id
            WHERE {d_where}
              AND s.is_local = FALSE
              AND s.kind NOT IN {_EXCLUDED_EXPORT_KINDS_SQL}
            GROUP BY s.symbol_id, d.relative_path, line, s.kind, s.short_name
            HAVING COUNT(*) FILTER (WHERE NOT {test_expr}) = 0
               AND COUNT(*) FILTER (WHERE {test_expr}) > 0
            ORDER BY test_files DESC, d.relative_path, line
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        return [
            f"{p}:{ln + 1}  {k} {n}  ({tf} test files)"
            for p, ln, k, n, tf in rows
        ]

    if check_name == "coupling":
        rows = db.fetchall(
            f"""
            WITH fan_in AS (
                SELECT to_doc_id AS doc_id, COUNT(*) AS cnt FROM file_deps GROUP BY to_doc_id
            ),
            fan_out AS (
                SELECT from_doc_id AS doc_id, COUNT(*) AS cnt FROM file_deps GROUP BY from_doc_id
            )
            SELECT
                d.relative_path,
                COALESCE(fi.cnt, 0) AS fin,
                COALESCE(fo.cnt, 0) AS fout,
                COALESCE(fi.cnt, 0) + COALESCE(fo.cnt, 0) AS total
            FROM documents d
            LEFT JOIN fan_in fi ON fi.doc_id = d.doc_id
            LEFT JOIN fan_out fo ON fo.doc_id = d.doc_id
            WHERE {d_where}
              AND (COALESCE(fi.cnt, 0) + COALESCE(fo.cnt, 0)) > 0
            ORDER BY total DESC, fin DESC, d.relative_path
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        return [f"{p}  (in={fi}, out={fo}, total={tot})" for p, fi, fo, tot in rows]

    if check_name == "bottlenecks":
        rows = db.fetchall(
            f"""
            SELECT
                d.relative_path,
                COALESCE(s.def_start_line, 0) AS line,
                s.kind,
                s.short_name,
                COUNT(DISTINCT o.doc_id) AS ext_files,
                COUNT(o.occ_id) AS ext_refs
            FROM symbols s
            JOIN documents d ON s.def_doc_id = d.doc_id
            JOIN occurrences o ON o.symbol_id = s.symbol_id
                AND o.is_definition = FALSE
                AND o.doc_id <> s.def_doc_id
            WHERE {d_where}
              AND s.is_local = FALSE
            GROUP BY s.symbol_id, d.relative_path, line, s.kind, s.short_name
            ORDER BY ext_files DESC, ext_refs DESC, s.short_name
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        return [
            f"{p}:{ln + 1}  {k} {n}  ({ef} files, {er} refs)"
            for p, ln, k, n, ef, er in rows
        ]

    if check_name == "hotspots":
        rows = db.fetchall(
            f"""
            SELECT
                d.relative_path,
                COUNT(DISTINCT s.symbol_id) AS defs,
                COUNT(o.occ_id) AS occs
            FROM documents d
            LEFT JOIN symbols s ON s.def_doc_id = d.doc_id AND s.is_local = FALSE
            LEFT JOIN occurrences o ON o.doc_id = d.doc_id
            WHERE {d_where}
            GROUP BY d.doc_id, d.relative_path
            HAVING COUNT(o.occ_id) > 0
            ORDER BY occs DESC, defs DESC, d.relative_path
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        return [f"{p}  ({defs} defs, {occs} occurrences)" for p, defs, occs in rows]

    if check_name == "one_line_exports":
        rows = db.fetchall(
            f"""
            SELECT
                d.relative_path,
                COALESCE(s.def_enclosing_start_line, s.def_start_line, 0) AS s_line,
                COALESCE(s.def_enclosing_end_line, s.def_end_line, s.def_start_line, 0) AS e_line,
                s.kind,
                s.short_name
            FROM symbols s
            JOIN documents d ON s.def_doc_id = d.doc_id
            WHERE {d_where}
              AND s.is_local = FALSE
              AND s.kind IN {_FUNC_KINDS_SQL}
              AND s.display_name NOT LIKE '\\_%' ESCAPE '\\'
              AND s.def_enclosing_start_line IS NOT NULL
              AND s.def_enclosing_end_line IS NOT NULL
              AND (s.def_enclosing_end_line - s.def_enclosing_start_line + 1) <= 3
            ORDER BY d.relative_path, s_line, s.short_name
            LIMIT {fetch_limit}
            """,
            d_params,
        )
        return [
            f"{p}:{sl + 1}-{el + 1}  {k} {n}  ({el - sl + 1} lines)"
            for p, sl, el, k, n in rows
        ]

    return []


def _analyze_symbol(db: DebugConnection, sym: SymbolMatch, limit: int) -> int:
    """Print focused pressure/consumer/dependency dashboard for a single symbol."""
    loc = f"{sym.def_path}:{(sym.def_start_line or 0) + 1}" if sym.def_path else "[external]"
    print(f"Symbol: {sym.short_name} ({sym.kind}) @ {loc}")

    counts = db.fetchone(
        """
        SELECT
            COUNT(*) FILTER (WHERE is_definition = FALSE) AS total_refs,
            COUNT(*) FILTER (WHERE is_definition = FALSE AND doc_id <> COALESCE(?, -1)) AS ext_refs,
            COUNT(DISTINCT doc_id) FILTER (WHERE is_definition = FALSE AND doc_id <> COALESCE(?, -1)) AS ext_files
        FROM occurrences
        WHERE symbol_id = ?
        """,
        [sym.def_doc_id, sym.def_doc_id, sym.symbol_id],
    )
    if counts:
        print(f"Pressure: {counts[0]} total refs ({counts[1]} external across {counts[2]} files)")

    cap = limit if limit > 0 else 20
    consumers = db.fetchall(
        f"""
        SELECT d.relative_path, COUNT(*) AS cnt
        FROM occurrences o
        JOIN documents d ON o.doc_id = d.doc_id
        WHERE o.symbol_id = ?
          AND o.is_definition = FALSE
          AND o.doc_id <> COALESCE(?, -1)
        GROUP BY d.relative_path
        ORDER BY cnt DESC, d.relative_path
        LIMIT {cap}
        """,
        [sym.symbol_id, sym.def_doc_id],
    )
    if consumers:
        print("\n[high] External consumers:")
        for path, cnt in consumers:
            print(f"  {path} ({cnt} refs)")

    if sym.def_doc_id is not None and sym.def_start_line is not None:
        s_line = (
            sym.def_enclosing_start_line
            if sym.def_enclosing_start_line is not None
            else sym.def_start_line
        )
        e_line = (
            sym.def_enclosing_end_line
            if sym.def_enclosing_end_line is not None
            else (sym.def_end_line if sym.def_end_line is not None else sym.def_start_line)
        )
        deps = db.fetchall(
            f"""
            SELECT DISTINCT COALESCE(d.relative_path, '[external]'), s.kind, s.short_name
            FROM occurrences o
            JOIN symbols s ON o.symbol_id = s.symbol_id
            LEFT JOIN documents d ON s.def_doc_id = d.doc_id
            WHERE o.doc_id = ?
              AND o.start_line BETWEEN ? AND ?
              AND o.symbol_id <> ?
              AND o.is_definition = FALSE
              AND s.is_local = FALSE
            ORDER BY 1, 3
            LIMIT {cap}
            """,
            [sym.def_doc_id, s_line, e_line, sym.symbol_id],
        )
        if deps:
            print("\n[medium] Outbound dependencies:")
            for path, kind, name in deps:
                print(f"  {path}  {kind} {name}")

    return 0


def cmd_analyze(
    db: DebugConnection,
    target: str | None = None,
    *,
    checks: list[str] | None = None,
    priorities: list[str] | None = None,
    limit: int = 20,
    per_check_limit: int = 0,
    include_tests: bool = False,
) -> int:
    """Run SQL health dashboards at project, directory, file, or symbol scope."""
    try:
        allowed_priorities = _parse_priorities(priorities)
        selected_checks = _parse_checks(checks)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    dir_prefix: str | None = None
    doc: DocumentMatch | None = None

    if target:
        norm = normalize_relative_path(target).rstrip("/")
        # 1. Check exact/suffix file match
        docs = resolve_documents(db, target)
        # 2. Check directory match
        dir_count = db.fetchone(
            "SELECT COUNT(*) FROM documents WHERE relative_path LIKE ?",
            [f"{norm}/%"],
        )[0]  # type: ignore[index]

        if docs and (len(docs) == 1 or dir_count == 0):
            if len(docs) > 1:
                print(
                    f"Warning: '{target}' matched {len(docs)} files; analyzing {docs[0].relative_path}",
                    file=sys.stderr,
                )
            doc = docs[0]
        elif dir_count > 0:
            dir_prefix = norm
        else:
            # 3. Symbol target
            syms = resolve_symbols(db, target, include_external=True, limit=5)
            if not syms:
                print(f"Target not found (not a file, directory, or symbol): {target}", file=sys.stderr)
                return 1
            if len(syms) > 1:
                print(
                    f"Warning: '{target}' matched {len(syms)} symbols; analyzing {syms[0].def_path or '[external]'} ({syms[0].short_name})",
                    file=sys.stderr,
                )
            return _analyze_symbol(db, syms[0], limit=limit)

    scope_mode = "file" if doc is not None else "project"
    if doc is not None:
        header = f"Analyze file: {doc.relative_path}"
    elif dir_prefix is not None:
        header = f"Analyze directory: {dir_prefix}/"
    else:
        header = "Analyze project"
    print(header)

    remaining_budget = limit if limit > 0 else None
    printed_sections = 0

    for prio in PRIORITY_ORDER:
        if prio not in allowed_priorities:
            continue
        for chk in CHECKS:
            if chk.priority != prio:
                continue
            if selected_checks is not None and chk.name not in selected_checks:
                continue
            if scope_mode == "file" and chk.scope == "project":
                continue
            if scope_mode == "project" and chk.scope == "file":
                continue
            if remaining_budget is not None and remaining_budget <= 0:
                break

            fetch_cap = 200
            if per_check_limit > 0:
                fetch_cap = min(fetch_cap, per_check_limit + 1)
            if remaining_budget is not None:
                fetch_cap = min(fetch_cap, remaining_budget + 1)

            rows = _run_check(
                db,
                chk.name,
                dir_prefix=dir_prefix,
                doc=doc,
                include_tests=include_tests,
                fetch_limit=fetch_cap,
            )
            if not rows:
                continue

            show_count = len(rows)
            truncated = False
            if per_check_limit > 0 and show_count > per_check_limit:
                show_count = per_check_limit
                truncated = True
            if remaining_budget is not None and show_count > remaining_budget:
                show_count = remaining_budget
                truncated = True

            print(f"\n[{chk.priority}] {chk.title} ({chk.name}):")
            for line in rows[:show_count]:
                print(f"  {line}")
            if truncated:
                print("  ... (truncated)")

            printed_sections += 1
            if remaining_budget is not None:
                remaining_budget -= show_count

    if printed_sections == 0:
        print("\nNo findings.")

    return 0
