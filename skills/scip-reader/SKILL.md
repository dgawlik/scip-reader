---
name: scip-reader
description: Use when navigating, analyzing, or querying a codebase that has a SCIP protobuf index (.scip / .scip.gz) or an unpacked DuckDB index (index.duckdb / scip.duckdb). Provides fast, type-aware symbol definitions, references, call/import dependency graphs, class members, dead-code/cycle health dashboards, and arbitrary DuckDB SQL queries without wasting tokens on grep or full-file reads.
---

# scip-reader

`scip-reader` unpacks language-agnostic [SCIP](https://github.com/scip-code/scip) protobuf indexes (`.scip` / `.scip.gz`) directly into [DuckDB](https://duckdb.org/) and exposes fast, token-efficient code-intelligence commands modeled after `scip-cli`.

Prefer `scip-reader` over `grep`/`rg` or reading whole files whenever an index is available: it resolves exact compiler/indexer symbols, avoids string-collision noise, and returns one compact record per line on stdout.

---

## Agent Operating Principles

1. **Check for an existing DuckDB index first**, or unpack a `.scip` file if one is present in the workspace:
   - Auto-discovery searches CWD and parent directories for `index.duckdb` or `scip.duckdb`.
   - Override with `-d <path>` / `--db <path>` (accepted **before or after** any subcommand) or `SCIP_READER_DB=<path>`.
   - If you only have a `.scip` or `.scip.gz` file, run `scip-reader unpack <file.scip>` once to create `./index.duckdb`.
2. **Start narrow, then drill down** to minimize context tokens:
   - Orientation: `info` → `search` / `symbols` → `members` → `code` / `refs` → `deps` / `rdeps` → `analyze` / `query`.
   - Use `--paths-only`, `--names-only`, `--limit`, and `--path <dir>` to keep output small and pipeable.
3. **Separate stdout vs. stderr**:
   - `stdout` contains only structured records (safe to pipe).
   - `stderr` contains ambiguity warnings, "not found" notices, errors, and `--debug` SQL logs.
   - Exit codes: `0` = success/results found, `1` = no results / file or DuckDB error, `2` = invalid arguments/check name.
4. **Remember index freshness & coverage**:
   - The DuckDB file is a snapshot of the `.scip` file at unpack time. If source files changed substantially, regenerate the `.scip` file with the language indexer and re-run `scip-reader unpack` (atomic overwrite).
   - Local variables and unindexed non-code assets (CSS, GraphQL, YAML, config strings) may not appear in SCIP; fall back to `rg`/text search for literals, comments, or dynamic reflection.

---

## Quick Decision Table

| Question / Goal | Command | Output Format |
| --- | --- | --- |
| Unpack `.scip` / `.scip.gz` to DuckDB | `scip-reader unpack index.scip [-o out.duckdb]` | Summary stats |
| Inspect index metadata, counts, schema | `scip-reader info [--schema]` | Metadata, counts, columns |
| Find where a symbol is used | `scip-reader refs <sym>` | `path:line  <source line>` |
| Read a symbol's definition body | `scip-reader code <sym>` | `// path:start-end` + numbered snippet |
| Find symbols matching pattern(s) | `scip-reader search <pat> [pat2 ...]` | `path:line kind short_name` |
| List all symbols defined in a file | `scip-reader symbols <file>` | `start-end kind short_name` |
| List class / struct / interface members | `scip-reader members <type>` | `start-end kind display_name` |
| Who imports/depends on this file? | `scip-reader rdeps <file> [--transitive]` | Bare file paths (1 per line) |
| What does a file or symbol depend on? | `scip-reader deps <file-or-sym>` | `target:line  kind short_name` |
| Repo / dir / file / symbol health audit | `scip-reader analyze [target]` | Priority-grouped findings (`[high]`/`[medium]`/`[low]`) |
| Custom analytics / ad-hoc SQL | `scip-reader query "<SQL>" [--format ...]` | `tsv` (default), `csv`, `json`, `jsonl`, `table` |

---

## Global Options & Environment Variables

These flags work **before or after** any query subcommand (`info`, `refs`, `code`, `search`, `symbols`, `rdeps`, `deps`, `members`, `query`, `analyze`):

- `-d, --db PATH` — Explicit DuckDB database path.
- `--root DIR` — Override project root directory for reading source files from disk (used by `code` and `refs` when `documents.text` is not embedded or the `.scip` came from another machine/path).
- `--debug` — Print executed SQL statements and bound parameters to stderr.

Environment variables:
- `SCIP_READER_DB` — Default DuckDB path when `--db` is omitted.
- `SCIP_READER_MAX_DEF_LINES` — Default max lines printed per definition by `code` (default `80`).
- `SCIP_READER_DEBUG=1` — Enable SQL query logging to stderr.

---

## Command Reference

### `unpack` — Load a SCIP index into DuckDB

```bash
scip-reader unpack <scip_file> [-o DB_PATH] [--skip-local] [--no-text] [-q]
```

- Streams top-level SCIP `Index` fields (`Metadata`, `Document`, `external_symbols`) so large indexes unpack with bounded memory.
- Auto-detects gzipped `.scip.gz` files via magic bytes.
- Writes atomically via a temp sibling file before replacing the target DB (default: `./index.duckdb`).
- `--skip-local`: Omit `local <id>` symbols and local-only occurrences for a smaller database.
- `--no-text`: Skip storing embedded `Document.text` payloads.

### `info` — Inspect Index & Schema

```bash
scip-reader info [--schema]
```

Use at the start of a session to see the indexer (`scip-typescript`, `scip-python`, `scip-go`, `rust-analyzer`, etc.), `project_root`, languages, row counts, and (with `--schema`) exact DuckDB columns before writing custom SQL.

### `refs` — Find Symbol References

```bash
scip-reader refs <symbol> [symbol2 ...] \
  [--path PREFIX] [--kind KIND] [--limit 10] \
  [--paths-only] [--include-defs] [--include-impls] [--no-snippet]
```

- Default `--limit 10` (`--limit 0` for unlimited).
- Supports bare names (`greet`), dotted names (`Widget.run`, `pkg.Widget.run`), or raw SCIP symbol strings.
- `--include-impls`: Follows SCIP `relationships` (`is_reference = TRUE` or `is_implementation = TRUE`) — essential for finding callers of an interface method and its concrete implementations together.
- `--include-defs`: Include definition sites tagged with `[def]`.
- `--paths-only`: Output deduplicated file paths (ideal for blast-radius pipelines).
- Multiple symbols print `# <symbol>` headers between groups.

### `code` — Read Definition Bodies

```bash
scip-reader code <symbol> [symbol2 ...] \
  [--path PREFIX] [--kind KIND] [--limit 10] \
  [--max-lines 80 | --full] [--doc]
```

- Default cap is **80 lines** (and 32,000 chars) per definition; pass `--full` or `--max-lines 0` when you need the entire body.
- Uses SCIP `enclosing_range` when present; otherwise infers brace `{...}` or indentation blocks from source.
- Source resolution order: `documents.text` (embedded in `.scip`) → `--root` → `metadata.project_root_path` → DB directory → CWD.
- If source files are not on disk (or the symbol is external), falls back to printing SCIP `signature_text` and `documentation`.
- `--doc`: Print SCIP docstrings above the code snippet.

### `search` — Find Symbols by Pattern

```bash
scip-reader search <pattern> [pattern2 ...] \
  [--path PREFIX] [--kind KIND] [--limit 10] \
  [--include-external] [--include-local] \
  [--names-only] [--paths-only] [--regex]
```

- Multiple patterns are **OR'd**.
- Default is case-insensitive substring match on `display_name` and `short_name`; pass `--regex` for DuckDB regular expression matching.
- Excludes local and external symbols by default; opt in with `--include-local` / `--include-external`.

### `symbols` — List Definitions in a File

```bash
scip-reader symbols <file> [--kind KIND] [--freq] [--include-local] [--limit 0]
```

- `<file>` accepts exact relative paths (`src/helper.ts`), path suffixes (`core/helper.ts`), or bare filenames (`helper.ts`). If ambiguous, uses the first match and warns on stderr.
- Output: `start-end kind short_name` (1-based lines).
- `--freq`: Sorts by reference count descending (ties alphabetical) and appends `(<count>)` — great for quickly identifying a file's primary API vs. helpers.

### `members` — List Class / Type / Module Members

```bash
scip-reader members <symbol> [--path PREFIX] [--kind KIND] [--limit 0] [--names-only]
```

- Prefers type-like symbols (`class`, `interface`, `struct`, `trait`, `enum`, `type`, `protocol`, `module`, `namespace`) when ambiguous.
- Matches direct children via `parent_symbol` (automatically hides method `parameter` and `type_parameter` children unless `--kind parameter` is requested).
- Output: `start-end kind display_name` (or bare `display_name` with `--names-only`, designed to compose as `code <Parent>.<member>`).

### `rdeps` — Reverse File Dependencies (Who Depends on This File?)

```bash
scip-reader rdeps <file> [--limit 0] [--counts] [--transitive]
```

- Direct mode queries materialized `file_deps` (`from_path` where `to_doc_id = target`).
- `--transitive`: Runs a DuckDB `WITH RECURSIVE` CTE (up to depth 32, cycle-safe) for full downstream blast radius.
- `--counts`: Prefixes `ref_count\tpath` in direct mode, or `min_depth\tpath` in `--transitive` mode.

### `deps` — Outbound Dependencies (File or Symbol)

```bash
scip-reader deps <target> [--path PREFIX] [--limit 50] \
  [--paths-only] [--include-external] [--file | --symbol]
```

- Auto-detects `<target>`: resolves as a file first; if no document matches, resolves as a symbol. Use `--file` or `--symbol` to disambiguate.
- **File mode**: Lists non-local symbols defined in other files (and external packages with `--include-external`) referenced by that file.
- **Symbol mode**: Lists non-local symbols referenced inside the symbol's definition line span (`def_enclosing_start_line..def_enclosing_end_line`).

### `analyze` — Health Dashboards

```bash
scip-reader analyze [target] \
  [--list-checks] [--check NAME] [--priority high,medium,low] \
  [--limit 20] [--per-check-limit 0] [--include-tests]
```

- `--list-checks` prints all check names without needing a database.
- Target auto-detection:
  - *(omitted)* → **Project** dashboards
  - `<file>` → **File** dashboards (`dead_exports`, `stale_types`, `same_file_only`, `change_surface`, `unused_imports`, `test_only_consumers`, `single_use_imports`, `one_line_exports`)
  - `<dir>` → **Directory**-scoped project dashboards
  - `<symbol>` → **Symbol** pressure report (total/external ref counts, top consumer files, outbound dependencies)
- `--limit` is a **global** finding-row budget across all sections (default `20`, `0` = unlimited). Pair with `--per-check-limit 5` (e.g. `scip-reader analyze --limit 40 --per-check-limit 5`) for balanced briefings.
- `--priority` accepts `high`, `medium`, `low` (or `1`, `2`, `3`, comma-separated or repeatable).
- `--check` accepts comma-separated or repeatable check names (ANDed with `--priority`).
- Project and directory scopes automatically exclude test files (`tests/`, `test/`, `__tests__/`, `*.test.*`, `*.spec.*`, `*_test.*`, `test_*`, `conftest.py`) unless `--include-tests` is passed.

Available checks:

| Priority | Check Name | Scope | What It Finds |
| --- | --- | --- | --- |
| `[high]` | `cycles` | project | Circular file dependency SCCs (Tarjan over `file_deps`) |
| `[high]` | `dead_exports` | both | Non-private symbols with zero cross-file references |
| `[high]` | `dead_files` | project | Files with zero inbound `file_deps` edges |
| `[high]` | `stale_types` | both | Classes/interfaces/structs/traits/enums/types with zero external refs |
| `[medium]` | `same_file_only` | both | Non-private symbols referenced only inside their defining file |
| `[medium]` | `change_surface` | file | Exported symbols in the file ranked by distinct external consumer files |
| `[medium]` | `unused_imports` | file | Symbols with `is_import = TRUE` and no non-import occurrence in the file |
| `[low]` | `single_importer_files` | project | Files imported by exactly 1 file (tagged `[test-only]` if importer is a test) |
| `[low]` | `test_only_consumers` | both | Production symbols whose external references all come from test files |
| `[low]` | `single_use_imports` | file | Imported symbols in the file with only 1 non-import reference repo-wide |
| `[low]` | `coupling` | project | Files ranked by `fan_in + fan_out` |
| `[low]` | `bottlenecks` | project | Symbols referenced by the most distinct external files |
| `[low]` | `hotspots` | project | Files with the highest occurrence & definition counts |
| `[low]` | `one_line_exports` | both | Exported functions/methods with enclosing span `<= 3` lines |

### `query` — Direct DuckDB SQL

```bash
scip-reader query "<SQL>" [--format tsv|csv|json|jsonl|table] [--write] [--no-header]
```

- Opens DuckDB **read-only by default**. Pass `--write` only if you intentionally want DDL/DML mutations.
- Pass `-` as the SQL argument to read a multi-line query from stdin.
- Default format is `tsv` (pipe-friendly). Use `--format json` / `jsonl` for structured consumption or `--format table` for human-readable inspection.

---

## Kind Filter Reference (`--kind`)

All normalized kinds in DuckDB are lowercase `snake_case`. Common `--kind` filters automatically expand to language-appropriate aliases:

- `class` → `class`, `singleton_class`, `contract`
- `type` → `type`, `type_alias`, `class`, `interface`, `struct`, `trait`, `enum`, `protocol`, `union`, `type_class`, `associated_type`
- `interface` → `interface`, `protocol`, `trait`, `type_class`
- `function` → `function`, `constructor`
- `method` → `method`, `abstract_method`, `static_method`, `singleton_method`, `protocol_method`, `pure_virtual_method`, `trait_method`, `type_class_method`, `method_specification`, `method_alias`, `constructor`, `getter`, `setter`
- `property` → `property`, `static_property`, `field`, `static_field`, `static_data_member`, `accessor`, `getter`, `setter`
- `field` → `field`, `static_field`, `static_data_member`, `property`, `static_property`
- `variable` → `variable`, `static_variable`, `value`, `constant`

Any exact SCIP kind (e.g. `struct`, `trait`, `enum`, `macro`, `module`, `namespace`, `parameter`) also works directly.

---

## High-Value Agent Workflows & Pipelines

### 1. Understand an unfamiliar symbol before editing
```bash
scip-reader code Widget.run --doc
scip-reader deps Widget.run
scip-reader refs Widget.run --include-impls --limit 20
```

### 2. Inspect a large class/interface without dumping 500 lines
```bash
scip-reader members Widget
scip-reader code Widget.run Widget.init
```

### 3. Assess blast radius before refactoring a file
```bash
scip-reader rdeps src/helper.ts --transitive --counts
scip-reader analyze src/helper.ts --limit 30
```

### 4. Rapid codebase health triage
```bash
# Balanced overview across all priority tiers
scip-reader analyze --limit 40 --per-check-limit 5

# High-signal cleanup pass (cycles, dead exports, dead files, stale types)
scip-reader analyze --priority high --limit 30

# Slop / indirection audit
scip-reader analyze --check dead_exports,dead_files,single_importer_files,one_line_exports --limit 40
```

### 5. Composable Unix / PowerShell pipelines
```bash
# What do importers of helper.ts export?
scip-reader rdeps src/helper.ts | xargs -I{} scip-reader symbols {}

# Find all classes matching "Handler" and list their members
scip-reader search Handler --kind class --names-only | xargs -I{} scip-reader members {}

# Inspect definitions of every member on Widget
scip-reader members Widget --names-only | xargs -I{} scip-reader code Widget.{}

# Files referencing a symbol -> symbols in those files
scip-reader refs greet --paths-only | xargs -I{} scip-reader symbols {}
```

On Windows PowerShell:
```powershell
scip-reader members Widget --names-only | ForEach-Object { scip-reader code "Widget.$_" }
scip-reader rdeps src/helper.ts | ForEach-Object { scip-reader symbols $_ }
```

---

## DuckDB Schema Reference (for `scip-reader query`)

> **Important:** Line and column numbers stored in DuckDB tables (`start_line`, `start_col`, `end_line`, `end_col`, `def_start_line`, etc.) are **0-based** per the SCIP spec. Add `+ 1` when displaying editor line numbers.

### Tables

- **`metadata`**: `protocol_version`, `protocol_version_id`, `tool_name`, `tool_version`, `tool_arguments VARCHAR[]`, `project_root`, `project_root_path`, `text_document_encoding`, `source_scip_path`, `unpacked_at`
- **`documents`**: `doc_id` (PK), `relative_path` (UNIQUE, POSIX `/`), `filename`, `language`, `position_encoding`, `text` (nullable)
- **`symbols`**: `symbol_id` (PK), `symbol` (raw SCIP string), `doc_scope_id` (non-null for `is_local`), `is_local`, `is_external`, `scheme`, `package_manager`, `package_name`, `package_version`, `descriptors`, `display_name`, `short_name`, `qualified_name`, `parent_symbol`, `kind`, `kind_raw`, `descriptor_suffix`, `documentation`, `signature_language`, `signature_text`, `enclosing_symbol`, `def_doc_id`, `def_start_line`, `def_start_col`, `def_end_line`, `def_end_col`, `def_enclosing_start_line`, `def_enclosing_start_col`, `def_enclosing_end_line`, `def_enclosing_end_col`
- **`occurrences`**: `occ_id` (PK), `doc_id`, `symbol_id`, `symbol`, `start_line`, `start_col`, `end_line`, `end_col`, `enclosing_start_line`, `enclosing_start_col`, `enclosing_end_line`, `enclosing_end_col`, `symbol_roles`, `is_definition`, `is_import`, `is_write_access`, `is_read_access`, `is_generated`, `is_test`, `is_forward_definition`, `syntax_kind`, `override_documentation`
- **`relationships`**: `symbol_id`, `symbol`, `target_symbol`, `is_reference`, `is_implementation`, `is_type_definition`, `is_definition`
- **`diagnostics`**: `doc_id`, `occ_id`, `start_line`, `start_col`, `end_line`, `end_col`, `severity`, `code`, `message`, `source`, `tags VARCHAR[]`
- **`signature_occurrences`**: `symbol_id`, `target_symbol`, `start_line`, `start_col`, `end_line`, `end_col`, `symbol_roles`, `syntax_kind`
- **`file_deps`**: `from_doc_id`, `to_doc_id`, `from_path`, `to_path`, `ref_count`, `import_count`

### Views

- **`definitions`**: Joined view of `occurrences WHERE is_definition = TRUE` with `documents` and `symbols`.
- **`symbol_references`**: Joined view of `occurrences WHERE is_definition = FALSE` with `documents` and `symbols`.

### DuckDB SQL Cookbook

```bash
# Find all implementations of an interface/trait
scip-reader query "
SELECT d.relative_path, s.def_start_line + 1 AS line, s.short_name, r.target_symbol
FROM relationships r
JOIN symbols s ON r.symbol_id = s.symbol_id
LEFT JOIN documents d ON s.def_doc_id = d.doc_id
WHERE r.is_implementation = TRUE
ORDER BY 1, 2
" --format table

# List all compiler diagnostics captured in the SCIP index
scip-reader query "
SELECT d.relative_path, diag.start_line + 1 AS line, diag.severity, diag.code, diag.message
FROM diagnostics diag
JOIN documents d ON diag.doc_id = d.doc_id
ORDER BY d.relative_path, line
" --format table

# Find all write accesses (mutations) to fields/variables
scip-reader query "
SELECT relative_path, start_line + 1 AS line, kind, short_name
FROM symbol_references
WHERE is_write_access = TRUE
ORDER BY relative_path, line
LIMIT 30
" --format table

# Top external packages depended on across the repo
scip-reader query "
SELECT s.package_manager, s.package_name, COUNT(*) AS refs
FROM occurrences o
JOIN symbols s ON o.symbol_id = s.symbol_id
WHERE s.is_external = TRUE AND s.package_name <> ''
GROUP BY 1, 2
ORDER BY refs DESC
LIMIT 20
" --format table

# Largest functions/methods by enclosing line span
scip-reader query "
SELECT d.relative_path, s.short_name,
       (s.def_enclosing_end_line - s.def_enclosing_start_line + 1) AS lines
FROM symbols s
JOIN documents d ON s.def_doc_id = d.doc_id
WHERE s.is_local = FALSE
  AND s.kind IN ('function', 'method')
  AND s.def_enclosing_end_line IS NOT NULL
ORDER BY lines DESC
LIMIT 20
" --format table
```

---

## Gotchas & Troubleshooting

- **Ambiguous symbol names**: Bare names like `run` or `init` match multiple classes. Qualify with dotted notation (`Widget.run`, `pkg.Widget.run`) or narrow with `--path packages/api` and `--kind method`.
- **`code` prints `(source file unavailable)`**: The `.scip` file did not embed `Document.text`, and `metadata.project_root_path` does not exist locally (e.g., index built in CI or another machine). Pass `--root /path/to/checkout`.
- **`dead_exports` / `dead_files` false positives**: Means zero cross-file references **in the SCIP index** — CLI entrypoints, dynamically loaded plugins, framework routes, or reflection targets may still be live. Always verify with `rg` before deleting code.
- **Database not found**: Ensure you ran `scip-reader unpack <file.scip>`, or pass `--db <path>` / export `SCIP_READER_DB`.
- **SQL write error on `query`**: `query` opens DuckDB read-only by default. Pass `--write` if you intentionally want to modify the database (usually prefer re-running `unpack` instead).
