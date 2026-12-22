"""DuckDB schema definitions, connection helpers, and database discovery."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import duckdb

DEFAULT_DB_NAMES = ("index.duckdb", "scip.duckdb")

SCHEMA_SQL = """
CREATE TABLE metadata (
    protocol_version VARCHAR,
    protocol_version_id INTEGER,
    tool_name VARCHAR,
    tool_version VARCHAR,
    tool_arguments VARCHAR[],
    project_root VARCHAR,
    project_root_path VARCHAR,
    text_document_encoding VARCHAR,
    source_scip_path VARCHAR,
    unpacked_at TIMESTAMP
);

CREATE TABLE documents (
    doc_id INTEGER PRIMARY KEY,
    relative_path VARCHAR NOT NULL UNIQUE,
    filename VARCHAR NOT NULL,
    language VARCHAR,
    position_encoding VARCHAR,
    text VARCHAR
);

CREATE TABLE symbols (
    symbol_id INTEGER PRIMARY KEY,
    symbol VARCHAR NOT NULL,
    doc_scope_id INTEGER,
    is_local BOOLEAN NOT NULL,
    is_external BOOLEAN NOT NULL,
    scheme VARCHAR,
    package_manager VARCHAR,
    package_name VARCHAR,
    package_version VARCHAR,
    descriptors VARCHAR,
    display_name VARCHAR,
    short_name VARCHAR,
    qualified_name VARCHAR,
    parent_symbol VARCHAR,
    kind VARCHAR,
    kind_raw VARCHAR,
    descriptor_suffix VARCHAR,
    documentation VARCHAR,
    signature_language VARCHAR,
    signature_text VARCHAR,
    enclosing_symbol VARCHAR,
    def_doc_id INTEGER,
    def_start_line INTEGER,
    def_start_col INTEGER,
    def_end_line INTEGER,
    def_end_col INTEGER,
    def_enclosing_start_line INTEGER,
    def_enclosing_start_col INTEGER,
    def_enclosing_end_line INTEGER,
    def_enclosing_end_col INTEGER
);

CREATE TABLE occurrences (
    occ_id BIGINT PRIMARY KEY,
    doc_id INTEGER NOT NULL,
    symbol_id INTEGER,
    symbol VARCHAR,
    start_line INTEGER NOT NULL,
    start_col INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    end_col INTEGER NOT NULL,
    enclosing_start_line INTEGER,
    enclosing_start_col INTEGER,
    enclosing_end_line INTEGER,
    enclosing_end_col INTEGER,
    symbol_roles INTEGER NOT NULL,
    is_definition BOOLEAN NOT NULL,
    is_import BOOLEAN NOT NULL,
    is_write_access BOOLEAN NOT NULL,
    is_read_access BOOLEAN NOT NULL,
    is_generated BOOLEAN NOT NULL,
    is_test BOOLEAN NOT NULL,
    is_forward_definition BOOLEAN NOT NULL,
    syntax_kind VARCHAR,
    override_documentation VARCHAR
);

CREATE TABLE relationships (
    symbol_id INTEGER NOT NULL,
    symbol VARCHAR NOT NULL,
    target_symbol VARCHAR NOT NULL,
    is_reference BOOLEAN NOT NULL,
    is_implementation BOOLEAN NOT NULL,
    is_type_definition BOOLEAN NOT NULL,
    is_definition BOOLEAN NOT NULL
);

CREATE TABLE diagnostics (
    doc_id INTEGER NOT NULL,
    occ_id BIGINT NOT NULL,
    start_line INTEGER NOT NULL,
    start_col INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    end_col INTEGER NOT NULL,
    severity VARCHAR,
    code VARCHAR,
    message VARCHAR,
    source VARCHAR,
    tags VARCHAR[]
);

CREATE TABLE signature_occurrences (
    symbol_id INTEGER NOT NULL,
    target_symbol VARCHAR,
    start_line INTEGER NOT NULL,
    start_col INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    end_col INTEGER NOT NULL,
    symbol_roles INTEGER NOT NULL,
    syntax_kind VARCHAR
);
"""

POST_LOAD_SQL = """
CREATE TABLE file_deps AS
SELECT
    o.doc_id AS from_doc_id,
    s.def_doc_id AS to_doc_id,
    d_from.relative_path AS from_path,
    d_to.relative_path AS to_path,
    COUNT(*)::BIGINT AS ref_count,
    COUNT(*) FILTER (WHERE o.is_import)::BIGINT AS import_count
FROM occurrences o
JOIN symbols s ON o.symbol_id = s.symbol_id
JOIN documents d_from ON o.doc_id = d_from.doc_id
JOIN documents d_to ON s.def_doc_id = d_to.doc_id
WHERE s.is_local = FALSE
  AND s.def_doc_id IS NOT NULL
  AND o.doc_id <> s.def_doc_id
  AND o.is_definition = FALSE
GROUP BY o.doc_id, s.def_doc_id, d_from.relative_path, d_to.relative_path;

CREATE VIEW definitions AS
SELECT
    o.occ_id,
    o.doc_id,
    d.relative_path,
    d.language,
    o.symbol_id,
    s.symbol,
    s.display_name,
    s.short_name,
    s.qualified_name,
    s.kind,
    s.is_local,
    o.start_line,
    o.start_col,
    o.end_line,
    o.end_col,
    o.enclosing_start_line,
    o.enclosing_start_col,
    o.enclosing_end_line,
    o.enclosing_end_col,
    o.is_forward_definition
FROM occurrences o
JOIN documents d ON o.doc_id = d.doc_id
JOIN symbols s ON o.symbol_id = s.symbol_id
WHERE o.is_definition = TRUE;

CREATE VIEW symbol_references AS
SELECT
    o.occ_id,
    o.doc_id,
    d.relative_path,
    o.symbol_id,
    s.symbol,
    s.display_name,
    s.short_name,
    s.qualified_name,
    s.kind,
    s.def_doc_id,
    o.start_line,
    o.start_col,
    o.end_line,
    o.end_col,
    o.is_import,
    o.is_write_access,
    o.is_read_access,
    o.is_test
FROM occurrences o
JOIN documents d ON o.doc_id = d.doc_id
JOIN symbols s ON o.symbol_id = s.symbol_id
WHERE o.is_definition = FALSE;

CREATE INDEX idx_documents_filename ON documents (filename);
CREATE INDEX idx_symbols_symbol ON symbols (symbol);
CREATE INDEX idx_symbols_display_name ON symbols (display_name);
CREATE INDEX idx_symbols_short_name ON symbols (short_name);
CREATE INDEX idx_symbols_parent_symbol ON symbols (parent_symbol);
CREATE INDEX idx_symbols_def_doc_id ON symbols (def_doc_id);
CREATE INDEX idx_occurrences_doc_id ON occurrences (doc_id);
CREATE INDEX idx_occurrences_symbol_id ON occurrences (symbol_id);
CREATE INDEX idx_relationships_symbol_id ON relationships (symbol_id);
CREATE INDEX idx_relationships_target ON relationships (target_symbol);
CREATE INDEX idx_file_deps_from ON file_deps (from_doc_id);
CREATE INDEX idx_file_deps_to ON file_deps (to_doc_id);
"""


def find_database(explicit_path: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the DuckDB database path from flag, env var, or upward directory walk."""
    if explicit_path:
        path = Path(explicit_path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"DuckDB database not found: {path}")
        return path

    env_db = os.environ.get("SCIP_READER_DB")
    if env_db:
        path = Path(env_db).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"DuckDB database from SCIP_READER_DB not found: {path}")
        return path

    cur = Path.cwd().resolve()
    for directory in (cur, *cur.parents):
        for name in DEFAULT_DB_NAMES:
            candidate = directory / name
            if candidate.is_file():
                return candidate

    raise FileNotFoundError(
        "No DuckDB index found (searched for index.duckdb / scip.duckdb in current and parent directories). "
        "Run 'scip-reader unpack <file.scip>' or pass --db <path>."
    )


def connect_db(
    db_path: str | os.PathLike[str],
    *,
    read_only: bool = True,
) -> duckdb.DuckDBPyConnection:
    """Open a DuckDB connection."""
    return duckdb.connect(str(db_path), read_only=read_only)


class DebugConnection:
    """Thin wrapper around DuckDBPyConnection with optional SQL debug logging."""

    def __init__(self, conn: duckdb.DuckDBPyConnection, debug: bool = False) -> None:
        self.conn = conn
        self.debug = debug or os.environ.get("SCIP_READER_DEBUG") == "1"

    def execute(self, sql: str, params: list[Any] | tuple[Any, ...] | None = None) -> duckdb.DuckDBPyRelation | duckdb.DuckDBPyConnection:
        if self.debug:
            compact = " ".join(sql.split())
            if len(compact) > 220:
                compact = compact[:217] + "..."
            print(f"SQL: {compact} | params: {params}", file=sys.stderr)
        if params is not None:
            return self.conn.execute(sql, params)
        return self.conn.execute(sql)

    def fetchall(self, sql: str, params: list[Any] | tuple[Any, ...] | None = None) -> list[tuple[Any, ...]]:
        return self.execute(sql, params).fetchall()

    def fetchone(self, sql: str, params: list[Any] | tuple[Any, ...] | None = None) -> tuple[Any, ...] | None:
        return self.execute(sql, params).fetchone()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> DebugConnection:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
