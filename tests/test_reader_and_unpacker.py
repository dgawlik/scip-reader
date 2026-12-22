"""Tests for streaming SCIP protobuf reader and DuckDB unpacker."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from scip_reader.reader import decode_project_root_uri, iter_scip_index
from scip_reader.unpacker import unpack_scip_to_duckdb
from tests.fixtures import build_sample_project


def test_decode_project_root_uri_cross_platform() -> None:
    assert decode_project_root_uri("file:///C:/Users/alice/repo") == "C:/Users/alice/repo"
    assert decode_project_root_uri("file:///home/alice/my%20repo") == "/home/alice/my repo"
    assert decode_project_root_uri("file://server/share/repo") == "//server/share/repo"
    assert decode_project_root_uri("") == ""


@pytest.mark.parametrize("gzipped", [False, True])
def test_stream_and_unpack_scip_to_duckdb(tmp_path: Path, gzipped: bool) -> None:
    scip_path = build_sample_project(tmp_path, gzipped=gzipped, embed_text=True)

    events = list(iter_scip_index(scip_path))
    kinds = [k for k, _ in events]
    assert kinds[0] == "metadata"
    assert kinds.count("document") == 6
    assert kinds.count("external_symbol") == 1

    db_path = tmp_path / "index.duckdb"
    stats = unpack_scip_to_duckdb(scip_path, db_path)
    assert db_path.is_file()
    assert stats.documents == 6
    assert stats.diagnostics == 1
    assert stats.relationships == 2
    assert stats.signature_occurrences == 1
    assert stats.file_deps >= 5

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        # Verify typed_range & typed_enclosing_range on greet
        row = con.execute(
            """
            SELECT display_name, kind, documentation, signature_text,
                   def_start_line, def_enclosing_start_line, def_enclosing_end_line
            FROM symbols WHERE display_name = 'greet'
            """
        ).fetchone()
        assert row == (
            "greet",
            "function",
            "Greets a user by name.",
            "function greet(name: string): string",
            0,
            0,
            2,
        )

        # Verify local symbols in different documents do NOT collide
        locals_rows = con.execute(
            """
            SELECT d.relative_path, s.symbol, s.display_name, s.parent_symbol
            FROM symbols s
            JOIN documents d ON s.doc_scope_id = d.doc_id
            WHERE s.is_local = TRUE
            ORDER BY d.relative_path
            """
        ).fetchall()
        assert len(locals_rows) == 2
        assert locals_rows[0][0] == "src/helper.ts"
        assert locals_rows[0][2] == "name"
        assert locals_rows[1][0] == "src/widget.ts"
        assert locals_rows[1][2] == "who"

        # Verify external symbol stored with docs/signature
        ext = con.execute(
            "SELECT is_external, documentation, signature_text FROM symbols WHERE display_name = 'log'"
        ).fetchone()
        assert ext == (True, "Prints to stdout.", "function log(...data: any[]): void")

        # Verify diagnostic extracted
        diag = con.execute("SELECT severity, code, message, tags FROM diagnostics").fetchone()
        assert diag == ("Warning", "TS6133", "unusedHelper is never used", ["Unnecessary"])

        # Verify views exist and work
        assert con.execute("SELECT COUNT(*) FROM definitions").fetchone()[0] > 0
        assert con.execute("SELECT COUNT(*) FROM symbol_references").fetchone()[0] > 0
    finally:
        con.close()


def test_unpack_skip_local_and_no_text(tmp_path: Path) -> None:
    scip_path = build_sample_project(tmp_path, embed_text=True)
    db_path = tmp_path / "slim.duckdb"
    unpack_scip_to_duckdb(scip_path, db_path, skip_local=True, store_text=False)

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM symbols WHERE is_local = TRUE").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM documents WHERE text IS NOT NULL").fetchone()[0] == 0
    finally:
        con.close()
