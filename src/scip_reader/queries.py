"""Query operations against a SCIP DuckDB database (scip-cli compatible ergonomics)."""

from __future__ import annotations

import csv
import io
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scip_reader.db import DebugConnection, connect_db
from scip_reader.reader import normalize_relative_path
from scip_reader.source import SourceResolver
from scip_reader.symbols import expand_kind_filter

_PARENT_TYPE_KINDS = (
    "class",
    "interface",
    "struct",
    "trait",
    "enum",
    "type",
    "protocol",
    "module",
    "namespace",
    "object",
    "singleton_class",
    "contract",
    "union",
    "type_class",
)

_DEFAULT_MAX_DEF_LINES = 80


@dataclass(slots=True)
class SymbolMatch:
    """Resolved symbol record from the DuckDB `symbols` table."""

    symbol_id: int
    symbol: str
    display_name: str
    short_name: str
    qualified_name: str
    kind: str
    is_local: bool
    is_external: bool
    def_doc_id: int | None
    def_path: str | None
    def_start_line: int | None
    def_end_line: int | None
    def_enclosing_start_line: int | None
    def_enclosing_end_line: int | None
    documentation: str | None
    signature_text: str | None


@dataclass(slots=True)
class DocumentMatch:
    """Resolved document record from the DuckDB `documents` table."""

    doc_id: int
    relative_path: str
    filename: str
    language: str


def _normalize_path_prefix(path_prefix: str | None) -> str | None:
    if not path_prefix:
        return None
    return normalize_relative_path(path_prefix).rstrip("/")


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{num_bytes} B"


def resolve_documents(db: DebugConnection, target: str) -> list[DocumentMatch]:
    """Resolve a file path or bare filename against `documents`."""
    norm = normalize_relative_path(target)
    # 1. Exact relative_path match
    rows = db.fetchall(
        "SELECT doc_id, relative_path, filename, language FROM documents WHERE relative_path = ?",
        [norm],
    )
    if rows:
        return [DocumentMatch(*r) for r in rows]

    # 2. Path suffix match (e.g. 'utils/helper.ts' matches 'packages/core/utils/helper.ts')
    rows = db.fetchall(
        """
        SELECT doc_id, relative_path, filename, language
        FROM documents
        WHERE relative_path LIKE ?
        ORDER BY length(relative_path), relative_path
        """,
        [f"%/{norm}"],
    )
    if rows:
        return [DocumentMatch(*r) for r in rows]

    # 3. Bare filename match (case-sensitive then case-insensitive)
    if "/" not in norm:
        rows = db.fetchall(
            """
            SELECT doc_id, relative_path, filename, language
            FROM documents
            WHERE filename = ?
            ORDER BY relative_path
            """,
            [norm],
        )
        if not rows:
            rows = db.fetchall(
                """
                SELECT doc_id, relative_path, filename, language
                FROM documents
                WHERE lower(filename) = lower(?)
                ORDER BY relative_path
                """,
                [norm],
            )
        if rows:
            return [DocumentMatch(*r) for r in rows]

    return []


def resolve_single_document(db: DebugConnection, target: str) -> DocumentMatch | None:
    """Resolve a single document, warning on stderr if ambiguous."""
    matches = resolve_documents(db, target)
    if not matches:
        print(f"File not found in index: {target}", file=sys.stderr)
        return None
    if len(matches) > 1:
        preview = ", ".join(m.relative_path for m in matches[:5])
        extra = f" (+{len(matches) - 5} more)" if len(matches) > 5 else ""
        print(
            f"Warning: '{target}' matched {len(matches)} files ({preview}{extra}); using {matches[0].relative_path}",
            file=sys.stderr,
        )
    return matches[0]


def resolve_symbols(
    db: DebugConnection,
    query: str,
    *,
    path_prefix: str | None = None,
    kind: str | None = None,
    include_external: bool = False,
    include_local: bool = False,
    prefer_types: bool = False,
    limit: int = 10,
) -> list[SymbolMatch]:
    """Resolve a symbol query (bare name, dotted name, or raw SCIP symbol) ranked by specificity."""
    clauses: list[str] = []
    params: list[Any] = []

    if not include_local:
        clauses.append("s.is_local = FALSE")
    if not include_external:
        clauses.append("s.def_doc_id IS NOT NULL")

    norm_prefix = _normalize_path_prefix(path_prefix)
    if norm_prefix:
        clauses.append("(d.relative_path = ? OR d.relative_path LIKE ?)")
        params.extend([norm_prefix, f"{norm_prefix}/%"])

    if kind:
        kinds = expand_kind_filter(kind)
        placeholders = ", ".join("?" for _ in kinds)
        clauses.append(f"s.kind IN ({placeholders})")
        params.extend(kinds)

    has_dot = "." in query
    q_lower = query.lower()

    # Matching predicate covering raw SCIP symbol, short_name, display_name, and qualified_name.
    match_parts = [
        "s.symbol = ?",
        "s.short_name = ?",
        "s.qualified_name = ?",
        "s.qualified_name LIKE ?",
        "s.short_name LIKE ?",
        "lower(s.short_name) = ?",
        "lower(s.qualified_name) = ?",
        "lower(s.qualified_name) LIKE ?",
    ]
    match_params: list[Any] = [
        query,
        query,
        query,
        f"%.{query}",
        f"%.{query}",
        q_lower,
        q_lower,
        f"%.{q_lower}",
    ]
    if not has_dot:
        match_parts.extend(["s.display_name = ?", "lower(s.display_name) = ?"])
        match_params.extend([query, q_lower])

    clauses.append(f"({' OR '.join(match_parts)})")
    params.extend(match_params)

    # Specificity ranking
    rank_expr = """
        CASE
            WHEN s.symbol = ? THEN 1
            WHEN s.short_name = ? THEN 2
            WHEN s.display_name = ? THEN 3
            WHEN s.qualified_name = ? THEN 4
            WHEN s.short_name LIKE ? THEN 5
            WHEN s.qualified_name LIKE ? THEN 6
            WHEN lower(s.short_name) = ? THEN 7
            WHEN lower(s.display_name) = ? THEN 8
            ELSE 9
        END
    """
    rank_params: list[Any] = [
        query,
        query,
        query,
        query,
        f"%.{query}",
        f"%.{query}",
        q_lower,
        q_lower,
    ]

    type_boost = (
        f"CASE WHEN s.kind IN ({', '.join(repr(k) for k in _PARENT_TYPE_KINDS)}) THEN 0 ELSE 1 END,"
        if prefer_types
        else ""
    )

    limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""

    sql = f"""
        SELECT
            s.symbol_id,
            s.symbol,
            s.display_name,
            s.short_name,
            s.qualified_name,
            s.kind,
            s.is_local,
            s.is_external,
            s.def_doc_id,
            d.relative_path,
            s.def_start_line,
            s.def_end_line,
            s.def_enclosing_start_line,
            s.def_enclosing_end_line,
            s.documentation,
            s.signature_text
        FROM symbols s
        LEFT JOIN documents d ON s.def_doc_id = d.doc_id
        WHERE {' AND '.join(clauses)}
        ORDER BY
            {type_boost}
            {rank_expr},
            CASE WHEN s.def_doc_id IS NOT NULL THEN 0 ELSE 1 END,
            COALESCE(d.relative_path, ''),
            COALESCE(s.def_start_line, 0)
        {limit_sql}
    """
    rows = db.fetchall(sql, params + rank_params)
    return [SymbolMatch(*r) for r in rows]


def cmd_info(db: DebugConnection, db_path: Path, *, show_schema: bool = False) -> int:
    """Print database metadata, table counts, language summary, and optional schema."""
    meta = db.fetchone(
        """
        SELECT tool_name, tool_version, project_root, project_root_path,
               protocol_version, text_document_encoding, source_scip_path, unpacked_at
        FROM metadata
        LIMIT 1
        """
    )
    print(f"Database: {db_path} ({_format_size(db_path.stat().st_size)})")
    if meta:
        tool = f"{meta[0]} {meta[1]}".strip() or "(unknown)"
        print(f"Indexer:  {tool}")
        if meta[3] or meta[2]:
            print(f"Root:     {meta[3] or meta[2]}")
        if meta[6]:
            print(f"Source:   {meta[6]}")
        if meta[7]:
            print(f"Unpacked: {meta[7]} UTC")

    print("\nTables:")
    tables = (
        "documents",
        "symbols",
        "occurrences",
        "relationships",
        "diagnostics",
        "signature_occurrences",
        "file_deps",
    )
    for tbl in tables:
        cnt = db.fetchone(f"SELECT COUNT(*) FROM {tbl}")[0]  # type: ignore[index]
        print(f"  {tbl:<24} {cnt:>10,}")

    langs = db.fetchall(
        """
        SELECT COALESCE(NULLIF(language, ''), '(unspecified)') AS lang, COUNT(*) AS cnt
        FROM documents
        GROUP BY 1
        ORDER BY cnt DESC, lang
        """
    )
    if langs:
        print("\nLanguages:")
        for lang, cnt in langs:
            print(f"  {lang:<24} {cnt:>10,} files")

    kinds = db.fetchall(
        """
        SELECT COALESCE(kind, 'unknown') AS k, COUNT(*) AS cnt
        FROM symbols
        WHERE is_local = FALSE AND def_doc_id IS NOT NULL
        GROUP BY 1
        ORDER BY cnt DESC, k
        LIMIT 12
        """
    )
    if kinds:
        print("\nTop Defined Symbol Kinds:")
        for k, cnt in kinds:
            print(f"  {k:<24} {cnt:>10,}")

    if show_schema:
        print("\nSchema:")
        cols = db.fetchall(
            """
            SELECT table_name, column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = 'main'
            ORDER BY table_name, ordinal_position
            """
        )
        cur_table = None
        for tname, cname, dtype in cols:
            if tname != cur_table:
                print(f"  {tname}:")
                cur_table = tname
            print(f"    {cname:<28} {dtype}")

    return 0


def cmd_refs(
    db: DebugConnection,
    source: SourceResolver,
    symbol_queries: list[str],
    *,
    path_prefix: str | None = None,
    kind: str | None = None,
    limit: int = 10,
    paths_only: bool = False,
    include_defs: bool = False,
    include_impls: bool = False,
    no_snippet: bool = False,
) -> int:
    """Find references to one or more symbols."""
    norm_prefix = _normalize_path_prefix(path_prefix)
    multi = len(symbol_queries) > 1
    found_any = False

    for query in symbol_queries:
        matches = resolve_symbols(
            db,
            query,
            path_prefix=None,  # Filter refs by --path, not necessarily defs (unless ambiguous)
            kind=kind,
            include_external=True,
            limit=limit if limit > 0 else 50,
        )
        if not matches:
            print(f"Symbol not found: {query}", file=sys.stderr)
            continue

        sym_ids = [m.symbol_id for m in matches]
        if include_impls:
            # Expand related symbols via SCIP Relationship.is_reference / is_implementation
            raw_syms = [m.symbol for m in matches]
            ph = ", ".join("?" for _ in raw_syms)
            related = db.fetchall(
                f"""
                SELECT DISTINCT s.symbol_id
                FROM relationships r
                JOIN symbols s ON (s.symbol = r.target_symbol OR s.symbol = r.symbol)
                WHERE (r.symbol IN ({ph}) OR r.target_symbol IN ({ph}))
                  AND (r.is_reference = TRUE OR r.is_implementation = TRUE)
                """,
                raw_syms + raw_syms,
            )
            for (rid,) in related:
                if rid not in sym_ids:
                    sym_ids.append(rid)

        ph = ", ".join("?" for _ in sym_ids)
        where = [f"o.symbol_id IN ({ph})"]
        params: list[Any] = list(sym_ids)

        if not include_defs:
            where.append("o.is_definition = FALSE")
        if norm_prefix:
            where.append("(d.relative_path = ? OR d.relative_path LIKE ?)")
            params.extend([norm_prefix, f"{norm_prefix}/%"])

        limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""

        if paths_only:
            rows = db.fetchall(
                f"""
                SELECT DISTINCT d.relative_path
                FROM occurrences o
                JOIN documents d ON o.doc_id = d.doc_id
                WHERE {' AND '.join(where)}
                ORDER BY d.relative_path
                {limit_sql}
                """,
                params,
            )
            if rows:
                found_any = True
                if multi:
                    print(f"# {query}")
                for (rel_path,) in rows:
                    print(rel_path)
            else:
                print(f"No references found for: {query}", file=sys.stderr)
            continue

        rows = db.fetchall(
            f"""
            SELECT o.doc_id, d.relative_path, o.start_line, o.start_col, o.is_definition
            FROM occurrences o
            JOIN documents d ON o.doc_id = d.doc_id
            WHERE {' AND '.join(where)}
            ORDER BY d.relative_path, o.start_line, o.start_col
            {limit_sql}
            """,
            params,
        )
        if not rows:
            print(f"No references found for: {query}", file=sys.stderr)
            continue

        found_any = True
        if multi:
            print(f"# {query}")
        for doc_id, rel_path, start_line, _start_col, is_def in rows:
            loc = f"{rel_path}:{start_line + 1}"
            tag = " [def]" if (include_defs and is_def) else ""
            if no_snippet:
                print(f"{loc}{tag}")
            else:
                line_text = source.get_line(doc_id, rel_path, start_line)
                if line_text is not None:
                    print(f"{loc}{tag}  {line_text.strip()}")
                else:
                    print(f"{loc}{tag}")

    return 0 if found_any else 1


def cmd_code(
    db: DebugConnection,
    source: SourceResolver,
    symbol_queries: list[str],
    *,
    path_prefix: str | None = None,
    kind: str | None = None,
    limit: int = 10,
    max_lines: int | None = None,
    show_doc: bool = False,
) -> int:
    """Display definition bodies for one or more symbols."""
    if max_lines is None:
        env_max = os.environ.get("SCIP_READER_MAX_DEF_LINES")
        max_lines = int(env_max) if env_max and env_max.isdigit() else _DEFAULT_MAX_DEF_LINES

    found_any = False
    first_block = True

    for query in symbol_queries:
        matches = resolve_symbols(
            db,
            query,
            path_prefix=path_prefix,
            kind=kind,
            include_external=False,
            limit=limit,
        )
        if not matches:
            # Try external symbols as fallback (may have signature/documentation)
            matches = resolve_symbols(
                db,
                query,
                path_prefix=None,
                kind=kind,
                include_external=True,
                limit=limit,
            )
        if not matches:
            print(f"Definition not found: {query}", file=sys.stderr)
            continue

        for m in matches:
            found_any = True
            if not first_block:
                print()
            first_block = False

            if m.def_doc_id is not None and m.def_path is not None and m.def_start_line is not None:
                has_enc = (
                    m.def_enclosing_start_line is not None
                    and m.def_enclosing_end_line is not None
                )
                s_line = m.def_enclosing_start_line if has_enc else m.def_start_line
                e_line = m.def_enclosing_end_line if has_enc else m.def_end_line

                snippet = source.get_definition_snippet(
                    m.def_doc_id,
                    m.def_path,
                    s_line,  # type: ignore[arg-type]
                    e_line,
                    has_enclosing=has_enc,
                    max_lines=max_lines,
                )
                if snippet is not None:
                    lines, truncated = snippet
                    span = f"{lines[0][0]}-{lines[-1][0]}" if len(lines) > 1 else f"{lines[0][0]}"
                    print(f"// {m.def_path}:{span} ({m.kind} {m.short_name})")
                    if show_doc and m.documentation:
                        for dline in m.documentation.splitlines():
                            print(f"//   {dline}")
                    for line_no, text in lines:
                        print(f"{line_no:>5} | {text}")
                    if truncated:
                        print(f"... (truncated at {max_lines} lines; use --full to show all)")
                    continue

                # Source file unavailable on disk/embedded; print location + SCIP metadata.
                print(f"// {m.def_path}:{m.def_start_line + 1} ({m.kind} {m.short_name})")
                if m.signature_text:
                    print(m.signature_text)
                if m.documentation:
                    print(m.documentation)
                if not m.signature_text and not m.documentation:
                    print("(source file unavailable; pass --root <project_dir> to read source)")
            else:
                print(f"// [external] ({m.kind} {m.short_name}) {m.symbol}")
                if m.signature_text:
                    print(m.signature_text)
                if m.documentation:
                    print(m.documentation)

    return 0 if found_any else 1


def cmd_search(
    db: DebugConnection,
    patterns: list[str],
    *,
    path_prefix: str | None = None,
    kind: str | None = None,
    limit: int = 10,
    include_external: bool = False,
    include_local: bool = False,
    names_only: bool = False,
    paths_only: bool = False,
    use_regex: bool = False,
) -> int:
    """Search symbols by one or more name patterns (OR'd)."""
    clauses: list[str] = []
    params: list[Any] = []

    if not include_local:
        clauses.append("s.is_local = FALSE")
    if not include_external:
        clauses.append("s.def_doc_id IS NOT NULL")

    norm_prefix = _normalize_path_prefix(path_prefix)
    if norm_prefix:
        clauses.append("(d.relative_path = ? OR d.relative_path LIKE ?)")
        params.extend([norm_prefix, f"{norm_prefix}/%"])

    if kind:
        kinds = expand_kind_filter(kind)
        ph = ", ".join("?" for _ in kinds)
        clauses.append(f"s.kind IN ({ph})")
        params.extend(kinds)

    pat_clauses: list[str] = []
    for pat in patterns:
        if use_regex:
            pat_clauses.append(
                "(regexp_matches(s.display_name, ?) OR regexp_matches(s.short_name, ?))"
            )
            params.extend([pat, pat])
        else:
            like_pat = f"%{pat.lower()}%"
            pat_clauses.append(
                "(lower(s.display_name) LIKE ? OR lower(s.short_name) LIKE ?)"
            )
            params.extend([like_pat, like_pat])
    if pat_clauses:
        clauses.append(f"({' OR '.join(pat_clauses)})")

    limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""

    if paths_only:
        rows = db.fetchall(
            f"""
            SELECT DISTINCT d.relative_path
            FROM symbols s
            JOIN documents d ON s.def_doc_id = d.doc_id
            WHERE {' AND '.join(clauses)}
            ORDER BY d.relative_path
            {limit_sql}
            """,
            params,
        )
        for (rel_path,) in rows:
            print(rel_path)
        return 0 if rows else 1

    if names_only:
        rows = db.fetchall(
            f"""
            SELECT DISTINCT s.short_name
            FROM symbols s
            LEFT JOIN documents d ON s.def_doc_id = d.doc_id
            WHERE {' AND '.join(clauses)}
            ORDER BY s.short_name
            {limit_sql}
            """,
            params,
        )
        for (name,) in rows:
            print(name)
        return 0 if rows else 1

    rows = db.fetchall(
        f"""
        SELECT
            COALESCE(d.relative_path, '[external]') AS path,
            COALESCE(s.def_start_line, 0) AS line,
            s.kind,
            s.short_name
        FROM symbols s
        LEFT JOIN documents d ON s.def_doc_id = d.doc_id
        WHERE {' AND '.join(clauses)}
        ORDER BY
            CASE WHEN lower(s.display_name) = lower(?) THEN 0 ELSE 1 END,
            path,
            line,
            s.short_name
        {limit_sql}
        """,
        params + [patterns[0] if patterns else ""],
    )
    for rel_path, line, sym_kind, short_name in rows:
        loc = f"{rel_path}:{line + 1}" if rel_path != "[external]" else "[external]"
        print(f"{loc} {sym_kind} {short_name}")
    return 0 if rows else 1


def cmd_symbols(
    db: DebugConnection,
    file_target: str,
    *,
    kind: str | None = None,
    freq: bool = False,
    include_local: bool = False,
    limit: int = 0,
) -> int:
    """List symbols defined in a file."""
    doc = resolve_single_document(db, file_target)
    if doc is None:
        return 1

    clauses = ["s.def_doc_id = ?"]
    params: list[Any] = [doc.doc_id]
    if not include_local:
        clauses.append("s.is_local = FALSE")
    if kind:
        kinds = expand_kind_filter(kind)
        ph = ", ".join("?" for _ in kinds)
        clauses.append(f"s.kind IN ({ph})")
        params.extend(kinds)

    limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""

    if freq:
        rows = db.fetchall(
            f"""
            SELECT
                COALESCE(s.def_enclosing_start_line, s.def_start_line, 0) AS s_line,
                COALESCE(s.def_enclosing_end_line, s.def_end_line, s.def_start_line, 0) AS e_line,
                s.kind,
                s.short_name,
                COUNT(o.occ_id) FILTER (WHERE o.is_definition = FALSE) AS ref_count
            FROM symbols s
            LEFT JOIN occurrences o ON o.symbol_id = s.symbol_id
            WHERE {' AND '.join(clauses)}
            GROUP BY s.symbol_id, s_line, e_line, s.kind, s.short_name
            ORDER BY ref_count DESC, s.short_name ASC
            {limit_sql}
            """,
            params,
        )
        for s_line, e_line, sym_kind, short_name, ref_count in rows:
            print(f"{s_line + 1}-{e_line + 1} {sym_kind} {short_name} ({ref_count})")
        return 0 if rows else 1

    rows = db.fetchall(
        f"""
        SELECT
            COALESCE(s.def_enclosing_start_line, s.def_start_line, 0) AS s_line,
            COALESCE(s.def_enclosing_end_line, s.def_end_line, s.def_start_line, 0) AS e_line,
            s.kind,
            s.short_name
        FROM symbols s
        WHERE {' AND '.join(clauses)}
        ORDER BY s_line, s.short_name
        {limit_sql}
        """,
        params,
    )
    for s_line, e_line, sym_kind, short_name in rows:
        print(f"{s_line + 1}-{e_line + 1} {sym_kind} {short_name}")
    return 0 if rows else 1


def cmd_rdeps(
    db: DebugConnection,
    file_target: str,
    *,
    limit: int = 0,
    counts: bool = False,
    transitive: bool = False,
) -> int:
    """List files that depend on (import/reference) a target file."""
    doc = resolve_single_document(db, file_target)
    if doc is None:
        return 1

    limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""

    if transitive:
        rows = db.fetchall(
            f"""
            WITH RECURSIVE rgraph(doc_id, rel_path, depth, visited) AS (
                SELECT
                    fd.from_doc_id,
                    fd.from_path,
                    1 AS depth,
                    [?, fd.from_doc_id] AS visited
                FROM file_deps fd
                WHERE fd.to_doc_id = ?
                UNION ALL
                SELECT
                    fd.from_doc_id,
                    fd.from_path,
                    rg.depth + 1,
                    list_append(rg.visited, fd.from_doc_id)
                FROM file_deps fd
                JOIN rgraph rg ON fd.to_doc_id = rg.doc_id
                WHERE NOT list_contains(rg.visited, fd.from_doc_id)
                  AND rg.depth < 32
            )
            SELECT rel_path, MIN(depth) AS min_depth
            FROM rgraph
            GROUP BY rel_path
            ORDER BY min_depth, rel_path
            {limit_sql}
            """,
            [doc.doc_id, doc.doc_id],
        )
        for rel_path, depth in rows:
            if counts:
                print(f"{depth}\t{rel_path}")
            else:
                print(rel_path)
        return 0 if rows else 1

    rows = db.fetchall(
        f"""
        SELECT from_path, ref_count
        FROM file_deps
        WHERE to_doc_id = ?
        ORDER BY from_path
        {limit_sql}
        """,
        [doc.doc_id],
    )
    for from_path, ref_count in rows:
        if counts:
            print(f"{ref_count}\t{from_path}")
        else:
            print(from_path)
    return 0 if rows else 1


def cmd_deps(
    db: DebugConnection,
    target: str,
    *,
    path_prefix: str | None = None,
    limit: int = 50,
    paths_only: bool = False,
    include_external: bool = False,
    force_mode: str | None = None,
) -> int:
    """List outbound dependencies of a file or a symbol."""
    mode = force_mode
    doc: DocumentMatch | None = None
    if mode != "symbol":
        docs = resolve_documents(db, target)
        if docs:
            mode = "file"
            if len(docs) > 1:
                print(
                    f"Warning: '{target}' matched {len(docs)} files; using {docs[0].relative_path}",
                    file=sys.stderr,
                )
            doc = docs[0]
        elif mode == "file":
            print(f"File not found in index: {target}", file=sys.stderr)
            return 1
        else:
            mode = "symbol"

    limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""

    if mode == "file" and doc is not None:
        if paths_only:
            rows = db.fetchall(
                f"""
                SELECT to_path
                FROM file_deps
                WHERE from_doc_id = ?
                ORDER BY to_path
                {limit_sql}
                """,
                [doc.doc_id],
            )
            for (to_path,) in rows:
                print(to_path)
            return 0 if rows else 1

        ext_clause = "" if include_external else "AND s.def_doc_id IS NOT NULL"
        rows = db.fetchall(
            f"""
            SELECT DISTINCT
                COALESCE(d_to.relative_path, '[external]') AS target_path,
                COALESCE(s.def_start_line, 0) AS target_line,
                s.short_name,
                s.kind
            FROM occurrences o
            JOIN symbols s ON o.symbol_id = s.symbol_id
            LEFT JOIN documents d_to ON s.def_doc_id = d_to.doc_id
            WHERE o.doc_id = ?
              AND o.is_definition = FALSE
              AND s.is_local = FALSE
              AND (s.def_doc_id IS NULL OR s.def_doc_id <> ?)
              {ext_clause}
            ORDER BY target_path, target_line, s.short_name
            {limit_sql}
            """,
            [doc.doc_id, doc.doc_id],
        )
        for tpath, tline, sname, skind in rows:
            loc = f"{tpath}:{tline + 1}" if tpath != "[external]" else "[external]"
            print(f"{loc}  {skind} {sname}")
        return 0 if rows else 1

    # Symbol mode: outbound references occurring inside the symbol's definition span.
    matches = resolve_symbols(
        db,
        target,
        path_prefix=path_prefix,
        include_external=False,
        limit=5,
    )
    if not matches:
        print(f"Symbol or file not found: {target}", file=sys.stderr)
        return 1
    if len(matches) > 1:
        print(
            f"Warning: '{target}' matched {len(matches)} symbols; using {matches[0].def_path}:{(matches[0].def_start_line or 0) + 1} ({matches[0].short_name})",
            file=sys.stderr,
        )
    sym = matches[0]
    if sym.def_doc_id is None or sym.def_start_line is None:
        print(f"Symbol has no definition location: {target}", file=sys.stderr)
        return 1

    span_start = (
        sym.def_enclosing_start_line
        if sym.def_enclosing_start_line is not None
        else sym.def_start_line
    )
    span_end = (
        sym.def_enclosing_end_line
        if sym.def_enclosing_end_line is not None
        else (sym.def_end_line if sym.def_end_line is not None else sym.def_start_line)
    )

    ext_clause = "" if include_external else "AND s.def_doc_id IS NOT NULL"

    if paths_only:
        rows = db.fetchall(
            f"""
            SELECT DISTINCT d_to.relative_path
            FROM occurrences o
            JOIN symbols s ON o.symbol_id = s.symbol_id
            JOIN documents d_to ON s.def_doc_id = d_to.doc_id
            WHERE o.doc_id = ?
              AND o.start_line BETWEEN ? AND ?
              AND o.symbol_id <> ?
              AND o.is_definition = FALSE
              AND s.is_local = FALSE
            ORDER BY d_to.relative_path
            {limit_sql}
            """,
            [sym.def_doc_id, span_start, span_end, sym.symbol_id],
        )
        for (tpath,) in rows:
            print(tpath)
        return 0 if rows else 1

    rows = db.fetchall(
        f"""
        SELECT DISTINCT
            COALESCE(d_to.relative_path, '[external]') AS target_path,
            COALESCE(s.def_start_line, 0) AS target_line,
            s.short_name,
            s.kind
        FROM occurrences o
        JOIN symbols s ON o.symbol_id = s.symbol_id
        LEFT JOIN documents d_to ON s.def_doc_id = d_to.doc_id
        WHERE o.doc_id = ?
          AND o.start_line BETWEEN ? AND ?
          AND o.symbol_id <> ?
          AND o.is_definition = FALSE
          AND s.is_local = FALSE
          {ext_clause}
        ORDER BY target_path, target_line, s.short_name
        {limit_sql}
        """,
        [sym.def_doc_id, span_start, span_end, sym.symbol_id],
    )
    for tpath, tline, sname, skind in rows:
        loc = f"{tpath}:{tline + 1}" if tpath != "[external]" else "[external]"
        print(f"{loc}  {skind} {sname}")
    return 0 if rows else 1


def cmd_members(
    db: DebugConnection,
    symbol_query: str,
    *,
    path_prefix: str | None = None,
    kind: str | None = None,
    limit: int = 0,
    names_only: bool = False,
) -> int:
    """List direct members of a class, struct, interface, trait, enum, or module."""
    parents = resolve_symbols(
        db,
        symbol_query,
        path_prefix=path_prefix,
        include_external=True,
        prefer_types=True,
        limit=5,
    )
    if not parents:
        print(f"Parent symbol not found: {symbol_query}", file=sys.stderr)
        return 1
    if len(parents) > 1:
        p0 = parents[0]
        print(
            f"Warning: '{symbol_query}' matched {len(parents)} symbols; using {p0.def_path or '[external]'} ({p0.kind} {p0.short_name})",
            file=sys.stderr,
        )
    parent = parents[0]

    clauses = ["s.parent_symbol = ?"]
    params: list[Any] = [parent.symbol]

    if kind:
        kinds = expand_kind_filter(kind)
        ph = ", ".join("?" for _ in kinds)
        clauses.append(f"s.kind IN ({ph})")
        params.extend(kinds)
    else:
        clauses.append("s.kind NOT IN ('parameter', 'type_parameter')")

    limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""

    rows = db.fetchall(
        f"""
        SELECT
            COALESCE(s.def_enclosing_start_line, s.def_start_line, 0) AS s_line,
            COALESCE(s.def_enclosing_end_line, s.def_end_line, s.def_start_line, 0) AS e_line,
            s.kind,
            s.display_name
        FROM symbols s
        WHERE {' AND '.join(clauses)}
        ORDER BY s_line, s.display_name
        {limit_sql}
        """,
        params,
    )
    if not rows:
        print(f"No members found for: {parent.short_name}", file=sys.stderr)
        return 1

    for s_line, e_line, sym_kind, display_name in rows:
        if names_only:
            print(display_name)
        else:
            print(f"{s_line + 1}-{e_line + 1} {sym_kind} {display_name}")
    return 0


def cmd_query(
    db_path: Path,
    sql: str,
    *,
    fmt: str = "tsv",
    write: bool = False,
    no_header: bool = False,
    debug: bool = False,
) -> int:
    """Execute a SQL query directly against the DuckDB database."""
    if sql.strip() == "-":
        sql = sys.stdin.read()

    conn = connect_db(db_path, read_only=not write)
    try:
        db = DebugConnection(conn, debug=debug)
        rel = db.execute(sql)
        if rel.description is None:
            return 0
        columns = [col[0] for col in rel.description]
        rows = rel.fetchall()
    finally:
        conn.close()

    if fmt == "json":
        records = [dict(zip(columns, row, strict=True)) for row in rows]
        print(json.dumps(records, indent=2, default=str))
    elif fmt == "jsonl":
        for row in rows:
            print(json.dumps(dict(zip(columns, row, strict=True)), default=str))
    elif fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        if not no_header:
            writer.writerow(columns)
        for row in rows:
            writer.writerow(["" if v is None else v for v in row])
        sys.stdout.write(buf.getvalue())
    elif fmt == "table":
        str_rows = [["" if v is None else str(v) for v in row] for row in rows]
        widths = [len(c) for c in columns]
        for r in str_rows:
            for i, cell in enumerate(r):
                if len(cell) > widths[i]:
                    widths[i] = min(len(cell), 80)
        if not no_header:
            header = " | ".join(c.ljust(widths[i]) for i, c in enumerate(columns))
            sep = "-+-".join("-" * w for w in widths)
            print(header)
            print(sep)
        for r in str_rows:
            line = " | ".join(
                (cell[:77] + "..." if len(cell) > 80 else cell).ljust(widths[i])
                for i, cell in enumerate(r)
            )
            print(line)
    else:  # tsv (default, matching scip-cli)
        if not no_header:
            print("\t".join(columns))
        for row in rows:
            print("\t".join("" if v is None else str(v).replace("\t", " ").replace("\n", "\\n") for v in row))

    return 0
