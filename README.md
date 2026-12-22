# scip-reader

Cross-platform Python CLI tool that streams [SCIP](https://github.com/scip-code/scip/blob/main/docs/scip.md) protobuf index files (`.scip` / `.scip.gz`), dumps them into structured [DuckDB](https://duckdb.org/) tables, and provides fast code-intelligence queries inspired by [scip-cli](https://github.com/flesler/scip-cli).

## Highlights

- **Zero external binaries**: Decodes SCIP protobuf directly in Python (streaming top-level `Index` fields so large indexes stay memory-efficient) and writes directly to DuckDB.
- **Full SCIP fidelity**: Supports both legacy `range`/`enclosing_range` and typed `SingleLineRange`/`MultiLineRange`, `SymbolInformation`, `Signature` occurrences, `Relationship`, `Diagnostic`, per-document `local` symbol scoping, and embedded `Document.text`.
- **Familiar `scip-cli` workflow**: `refs`, `code`, `search`, `symbols`, `rdeps`, `deps`, `members`, `query`, and `analyze` with pipe-friendly output (`--paths-only`, `--names-only`, `--format tsv|csv|json|jsonl|table`).
- **Cross-platform**: Works on Windows, macOS, and Linux; installable with `pip` or `uv`.

## Installation

### With `uv`

```bash
# Install as a global CLI tool from this repository
uv tool install .

# Or install into a project environment
uv pip install .

# Development editable install
uv sync --all-extras
```

### With `pip`

```bash
pip install .

# Development editable install
pip install -e ".[dev]"
```

## Quick Start

### 1. Unpack a SCIP index into DuckDB

```bash
# Writes ./index.duckdb by default
scip-reader unpack path/to/index.scip

# Custom output path (supports gzipped .scip.gz too)
scip-reader unpack index.scip.gz -o repo.duckdb
```

### 2. Query the unpacked DuckDB index

`scip-reader` auto-discovers `index.duckdb` / `scip.duckdb` in the current or parent directories (or pass `--db <path>` / set `SCIP_READER_DB`).

```bash
# Index overview & table counts (--schema prints all columns)
scip-reader info
scip-reader info --schema

# Find references to a symbol
scip-reader refs greet
scip-reader refs greet --paths-only
scip-reader refs Runner.run --include-impls

# Read definition source code (uses embedded text or disk files; falls back to SCIP signature/docs)
scip-reader code greet
scip-reader code Widget.run --doc --full

# Search symbols by pattern (multiple patterns OR'd)
scip-reader search Widget Handler
scip-reader search "^parse" --regex --kind function --names-only

# List symbols defined in a file (bare filename works when unique)
scip-reader symbols helper.ts
scip-reader symbols helper.ts --freq

# Reverse and outbound file/symbol dependencies
scip-reader rdeps src/helper.ts
scip-reader rdeps src/helper.ts --transitive --counts
scip-reader deps src/widget.ts --paths-only
scip-reader deps Widget.run

# List class / struct / interface members
scip-reader members Widget
scip-reader members Widget --names-only

# SQL health dashboards (project, directory, file, or symbol scope)
scip-reader analyze --list-checks
scip-reader analyze --limit 40 --per-check-limit 5
scip-reader analyze --priority high
scip-reader analyze --check cycles,dead_exports,dead_files
scip-reader analyze src/widget.ts
scip-reader analyze greet

# Raw SQL against DuckDB (read-only by default)
scip-reader query "SHOW TABLES"
scip-reader query "SELECT kind, COUNT(*) AS n FROM symbols GROUP BY 1 ORDER BY 2 DESC" --format table
scip-reader query "SELECT * FROM file_deps ORDER BY ref_count DESC LIMIT 10" --format json
```

## DuckDB Schema

`scip-reader unpack` creates the following tables and views:

| Object | Kind | Description |
| --- | --- | --- |
| `metadata` | Table | Indexer tool name/version/args, `project_root`, decoded `project_root_path`, encoding, unpack timestamp |
| `documents` | Table | `doc_id`, `relative_path`, `filename`, `language`, `position_encoding`, optional `text` |
| `symbols` | Table | Parsed SCIP symbols (`scheme`, `package_*`, `display_name`, `short_name`, `qualified_name`, `parent_symbol`, `kind`, `documentation`, `signature_*`, definition spans) |
| `occurrences` | Table | All occurrences with normalized 0-based `start_line`/`start_col`/`end_line`/`end_col`, optional `enclosing_*`, decoded `SymbolRole` booleans (`is_definition`, `is_import`, `is_read_access`, `is_write_access`, `is_test`, ...), `syntax_kind` |
| `relationships` | Table | SCIP `Relationship` edges (`is_reference`, `is_implementation`, `is_type_definition`, `is_definition`) |
| `diagnostics` | Table | Compiler/linter diagnostics attached to occurrences (`severity`, `code`, `message`, `source`, `tags`) |
| `signature_occurrences` | Table | Hyperlink occurrences inside `SymbolInformation.signature_documentation` |
| `file_deps` | Table | Materialized cross-file dependency graph (`from_doc_id`, `to_doc_id`, `from_path`, `to_path`, `ref_count`, `import_count`) |
| `definitions` | View | Joined view of definition occurrences with document and symbol metadata |
| `symbol_references` | View | Joined view of non-definition occurrences with document and symbol metadata |

## Environment Variables

- `SCIP_READER_DB`: Default path to the `.duckdb` database file.
- `SCIP_READER_MAX_DEF_LINES`: Default max lines shown per definition in `code` (default: `80`).
- `SCIP_READER_DEBUG=1`: Log executed SQL statements to stderr.

## Development

```bash
uv sync --all-extras
uv run pytest
uv run ruff check src tests
```

To regenerate `src/scip_reader/proto/scip_pb2.py` from `proto/scip.proto`:

```bash
uv run --with grpcio-tools python -m grpc_tools.protoc -I proto --python_out=src/scip_reader/proto proto/scip.proto
```

## License

MIT
