"""End-to-end CLI tests for scip-reader commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scip_reader.cli import main
from tests.fixtures import build_sample_project


@pytest.fixture()
def unpacked_project(tmp_path: Path) -> tuple[Path, Path]:
    scip_path = build_sample_project(tmp_path, embed_text=False)
    db_path = tmp_path / "index.duckdb"
    rc = main(["unpack", str(scip_path), "-o", str(db_path)])
    assert rc == 0
    return tmp_path, db_path


def test_info_and_schema(unpacked_project: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    _, db_path = unpacked_project
    rc = main(["info", "--db", str(db_path), "--schema"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "scip-typescript 0.4.0" in out
    assert "documents" in out
    assert "file_deps" in out
    assert "signature_occurrences:" in out


def test_refs_and_relationships(unpacked_project: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    _, db_path = unpacked_project
    # Basic refs with source snippets
    rc = main(["--db", str(db_path), "refs", "greet"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "src/widget.ts:11" in out
    assert "return greet(who);" in out
    assert "tests/helper.test.ts:3" in out

    # --paths-only
    rc = main(["refs", "greet", "--db", str(db_path), "--paths-only"])
    assert rc == 0
    paths = capsys.readouterr().out.strip().splitlines()
    assert paths == ["src/helper.ts", "src/widget.ts", "tests/helper.test.ts"]

    # --include-impls follows Relationship(is_reference=True) from Widget#run -> Runner#run
    rc = main(["refs", "Runner.run", "--db", str(db_path), "--include-impls"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "src/app.ts:4" in out


def test_code_snippets_and_fallback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    scip_path = build_sample_project(tmp_path, embed_text=False)
    db_path = tmp_path / "index.duckdb"
    assert main(["unpack", str(scip_path), "-o", str(db_path)]) == 0
    capsys.readouterr()

    rc = main(["code", "greet", "--db", str(db_path), "--doc"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "// src/helper.ts:1-3 (function greet)" in out
    assert "Greets a user by name." in out
    assert "export function greet" in out

    # Dotted member lookup
    rc = main(["code", "Widget.run", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "// src/widget.ts:10-12 (method Widget.run)" in out
    assert "return greet(who);" in out

    # External symbol fallback shows signature & docs
    rc = main(["code", "log", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "function log(...data: any[]): void" in out
    assert "Prints to stdout." in out


def test_search_variants(unpacked_project: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    _, db_path = unpacked_project

    rc = main(["search", "Widget", "--db", str(db_path), "--kind", "class", "--names-only"])
    assert rc == 0
    assert capsys.readouterr().out.strip().splitlines() == ["Widget"]

    rc = main(["search", "greet", "Widget", "--db", str(db_path), "--paths-only"])
    assert rc == 0
    assert capsys.readouterr().out.strip().splitlines() == [
        "src/helper.ts",
        "src/widget.ts",
        "tests/helper.test.ts",
    ]

    rc = main(["search", "^oneLine", "--regex", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "src/helper.ts:13 function oneLineShim" in out


def test_symbols_rdeps_deps_members(
    unpacked_project: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, db_path = unpacked_project

    # symbols by bare filename
    rc = main(["symbols", "helper.ts", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "1-3 function greet" in out
    assert "9-11 function unusedHelper" in out

    # symbols --freq puts greet first (most referenced)
    rc = main(["symbols", "helper.ts", "--freq", "--db", str(db_path)])
    assert rc == 0
    first_line = capsys.readouterr().out.strip().splitlines()[0]
    assert "greet" in first_line

    # rdeps direct & transitive
    rc = main(["rdeps", "helper.ts", "--db", str(db_path)])
    assert rc == 0
    assert capsys.readouterr().out.strip().splitlines() == [
        "src/widget.ts",
        "tests/helper.test.ts",
    ]

    rc = main(["rdeps", "helper.ts", "--transitive", "--db", str(db_path)])
    assert rc == 0
    trans = capsys.readouterr().out.strip().splitlines()
    assert "src/app.ts" in trans  # app.ts -> widget.ts -> helper.ts

    # deps for file
    rc = main(["deps", "widget.ts", "--paths-only", "--db", str(db_path)])
    assert rc == 0
    assert capsys.readouterr().out.strip().splitlines() == ["src/helper.ts"]

    # deps for symbol
    rc = main(["deps", "Widget.run", "--db", str(db_path)])
    assert rc == 0
    assert "src/helper.ts:1  function greet" in capsys.readouterr().out

    # members
    rc = main(["members", "Widget", "--db", str(db_path), "--names-only"])
    assert rc == 0
    assert capsys.readouterr().out.strip().splitlines() == ["label", "run"]


def test_query_formats_and_readonly(
    unpacked_project: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, db_path = unpacked_project

    rc = main(
        [
            "query",
            "SELECT relative_path, language FROM documents ORDER BY relative_path LIMIT 2",
            "--format",
            "json",
            "--db",
            str(db_path),
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data == [
        {"relative_path": "src/app.ts", "language": "TypeScript"},
        {"relative_path": "src/cycle_a.ts", "language": "TypeScript"},
    ]

    rc = main(
        [
            "query",
            "SELECT COUNT(*) AS n FROM documents",
            "--format",
            "tsv",
            "--no-header",
            "--db",
            str(db_path),
        ]
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == "6"

    # Read-only by default rejects DDL/DML gracefully with exit code 1
    rc = main(["query", "DELETE FROM diagnostics", "--db", str(db_path)])
    assert rc == 1
    assert "DuckDB error:" in capsys.readouterr().err

    # --write allows DML
    rc = main(["query", "DELETE FROM diagnostics", "--write", "--db", str(db_path)])
    assert rc == 0
    capsys.readouterr()
    rc = main(["query", "SELECT COUNT(*) FROM diagnostics", "--no-header", "--db", str(db_path)])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "0"

    # csv, jsonl, and table formats
    for fmt in ("csv", "jsonl", "table"):
        rc = main(
            [
                "query",
                "SELECT relative_path FROM documents ORDER BY relative_path LIMIT 1",
                "--format",
                fmt,
                "--db",
                str(db_path),
            ]
        )
        assert rc == 0
        assert "src/app.ts" in capsys.readouterr().out


def test_analyze_dashboards(
    unpacked_project: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _, db_path = unpacked_project

    # --list-checks needs no DB
    rc = main(["analyze", "--list-checks"])
    assert rc == 0
    checks_out = capsys.readouterr().out
    assert "cycles" in checks_out
    assert "dead_exports" in checks_out

    # Project-wide analyze catches cycles, stale types, dead exports, one_line_exports, same_file_only
    rc = main(["analyze", "--limit", "50", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "src/cycle_a.ts <-> src/cycle_b.ts" in out
    assert "StaleConfig" in out
    assert "oneLineShim" in out
    assert "internalOnly" in out

    # File-scoped analyze catches unused_imports and change_surface
    rc = main(["analyze", "src/widget.ts", "--limit", "50", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "unused_imports" in out
    assert "unusedHelper" in out
    assert "change_surface" in out

    # Symbol-scoped analyze
    rc = main(["analyze", "greet", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Symbol: greet (function)" in out
    assert "src/widget.ts" in out


def test_db_auto_discovery_upward(
    unpacked_project: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, _ = unpacked_project
    monkeypatch.chdir(root / "src")
    rc = main(["search", "Widget", "--names-only"])
    assert rc == 0
    assert "Widget" in capsys.readouterr().out
