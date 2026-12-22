"""Shared synthetic SCIP protobuf fixture builder for tests."""

from __future__ import annotations

import gzip
from pathlib import Path

from scip_reader.proto import scip_pb2
from scip_reader.unpacker import (
    ROLE_DEFINITION,
    ROLE_IMPORT,
    ROLE_READ_ACCESS,
    ROLE_TEST,
)


def build_sample_project(root: Path, *, gzipped: bool = False, embed_text: bool = False) -> Path:
    """Create a realistic multi-file project + SCIP index covering all SCIP features."""
    src_dir = root / "src"
    tests_dir = root / "tests"
    src_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)

    helper_code = "\n".join(
        [
            "export function greet(name: string): string {",
            "  return _format(name);",
            "}",
            "",
            "function _format(s: string): string {",
            "  return `Hello, ${s}!`;",
            "}",
            "",
            "export function unusedHelper(): number {",
            "  return 42;",
            "}",
            "",
            "export function oneLineShim(x: string): string { return greet(x); }",
            "",
            "export function internalOnly(): string {",
            "  return 'local';",
            "}",
            "const _k = internalOnly();",
        ]
    )

    widget_code = "\n".join(
        [
            "import { greet } from './helper';",
            "import { unusedHelper } from './helper';",
            "",
            "export interface Runner {",
            "  run(who: string): string;",
            "}",
            "",
            "export class Widget implements Runner {",
            "  label: string = 'default';",
            "  run(who: string): string {",
            "    return greet(who);",
            "  }",
            "}",
            "",
            "export class StaleConfig {",
            "  timeout: number = 10;",
            "}",
        ]
    )

    cycle_a_code = "\n".join(
        [
            "import { bFunc } from './cycle_b';",
            "export function aFunc(): number { return bFunc() + 1; }",
        ]
    )
    cycle_b_code = "\n".join(
        [
            "import { aFunc } from './cycle_a';",
            "export function bFunc(): number { return aFunc() - 1; }",
        ]
    )

    app_code = "\n".join(
        [
            "import { Widget } from './widget';",
            "export function main(): string {",
            "  const w = new Widget();",
            "  return w.run('world');",
            "}",
        ]
    )

    test_code = "\n".join(
        [
            "import { greet } from '../src/helper';",
            "export function testGreet(): void {",
            "  greet('tester');",
            "}",
        ]
    )

    (src_dir / "helper.ts").write_text(helper_code, encoding="utf-8")
    (src_dir / "widget.ts").write_text(widget_code, encoding="utf-8")
    (src_dir / "cycle_a.ts").write_text(cycle_a_code, encoding="utf-8")
    (src_dir / "cycle_b.ts").write_text(cycle_b_code, encoding="utf-8")
    (src_dir / "app.ts").write_text(app_code, encoding="utf-8")
    (tests_dir / "helper.test.ts").write_text(test_code, encoding="utf-8")

    # Symbol IDs
    s_greet = "scip-typescript npm demo 1.0.0 src/`helper.ts`/greet()."
    s_format = "scip-typescript npm demo 1.0.0 src/`helper.ts`/_format()."
    s_unused = "scip-typescript npm demo 1.0.0 src/`helper.ts`/unusedHelper()."
    s_shim = "scip-typescript npm demo 1.0.0 src/`helper.ts`/oneLineShim()."
    s_internal = "scip-typescript npm demo 1.0.0 src/`helper.ts`/internalOnly()."
    s_runner = "scip-typescript npm demo 1.0.0 src/`widget.ts`/Runner#"
    s_runner_run = "scip-typescript npm demo 1.0.0 src/`widget.ts`/Runner#run()."
    s_widget = "scip-typescript npm demo 1.0.0 src/`widget.ts`/Widget#"
    s_widget_label = "scip-typescript npm demo 1.0.0 src/`widget.ts`/Widget#label."
    s_widget_run = "scip-typescript npm demo 1.0.0 src/`widget.ts`/Widget#run()."
    s_stale = "scip-typescript npm demo 1.0.0 src/`widget.ts`/StaleConfig#"
    s_a = "scip-typescript npm demo 1.0.0 src/`cycle_a.ts`/aFunc()."
    s_b = "scip-typescript npm demo 1.0.0 src/`cycle_b.ts`/bFunc()."
    s_main = "scip-typescript npm demo 1.0.0 src/`app.ts`/main()."
    s_test_greet = "scip-typescript npm demo 1.0.0 tests/`helper.test.ts`/testGreet()."
    s_ext_log = "scip-typescript npm @types/node 20.0.0 console/log()."

    index = scip_pb2.Index()
    index.metadata.version = scip_pb2.UnspecifiedProtocolVersion
    index.metadata.tool_info.name = "scip-typescript"
    index.metadata.tool_info.version = "0.4.0"
    index.metadata.tool_info.arguments.extend(["index", "--infer-tsconfig"])
    index.metadata.project_root = root.resolve().as_uri()
    index.metadata.text_document_encoding = scip_pb2.UTF8

    # Document 1: src/helper.ts (uses BOTH deprecated range and new typed_range!)
    d_helper = index.documents.add(
        relative_path="src/helper.ts",
        language="TypeScript",
        position_encoding=scip_pb2.UTF16CodeUnitOffsetFromLineStart,
        text=helper_code if embed_text else "",
    )
    # greet definition (using typed_range + typed_enclosing_range)
    o = d_helper.occurrences.add(
        symbol=s_greet,
        symbol_roles=ROLE_DEFINITION,
        syntax_kind=scip_pb2.IdentifierFunctionDefinition,
    )
    o.single_line_range.CopyFrom(scip_pb2.SingleLineRange(line=0, start_character=16, end_character=21))
    o.multi_line_enclosing_range.CopyFrom(
        scip_pb2.MultiLineRange(start_line=0, start_character=0, end_line=2, end_character=1)
    )
    # _format call inside greet
    d_helper.occurrences.add(
        range=[1, 9, 16],
        symbol=s_format,
        symbol_roles=ROLE_READ_ACCESS,
        syntax_kind=scip_pb2.IdentifierFunction,
    )
    # _format definition (using deprecated range + enclosing_range)
    d_helper.occurrences.add(
        range=[4, 9, 16],
        enclosing_range=[4, 0, 6, 1],
        symbol=s_format,
        symbol_roles=ROLE_DEFINITION,
        syntax_kind=scip_pb2.IdentifierFunctionDefinition,
    )
    # local 0 in helper.ts
    d_helper.occurrences.add(
        range=[0, 22, 26],
        symbol="local 0",
        symbol_roles=ROLE_DEFINITION,
    )
    # unusedHelper definition + diagnostic
    o_unused = d_helper.occurrences.add(
        range=[8, 16, 28],
        enclosing_range=[8, 0, 10, 1],
        symbol=s_unused,
        symbol_roles=ROLE_DEFINITION,
    )
    o_unused.diagnostics.add(
        severity=scip_pb2.Warning,
        code="TS6133",
        message="unusedHelper is never used",
        source="typescript",
        tags=[scip_pb2.Unnecessary],
    )
    # oneLineShim definition (1-line enclosing range)
    d_helper.occurrences.add(
        range=[12, 16, 27],
        enclosing_range=[12, 0, 12, 68],
        symbol=s_shim,
        symbol_roles=ROLE_DEFINITION,
    )
    d_helper.occurrences.add(
        range=[12, 56, 61],
        symbol=s_greet,
        symbol_roles=ROLE_READ_ACCESS,
    )
    # internalOnly definition + same-file ref only
    d_helper.occurrences.add(
        range=[14, 16, 28],
        enclosing_range=[14, 0, 16, 1],
        symbol=s_internal,
        symbol_roles=ROLE_DEFINITION,
    )
    d_helper.occurrences.add(
        range=[17, 11, 23],
        symbol=s_internal,
        symbol_roles=ROLE_READ_ACCESS,
    )

    sym_greet = d_helper.symbols.add(
        symbol=s_greet,
        kind=scip_pb2.SymbolInformation.Function,
        display_name="greet",
        documentation=["Greets a user by name."],
    )
    sym_greet.signature_documentation.language = "typescript"
    sym_greet.signature_documentation.text = "function greet(name: string): string"
    sym_greet.signature_documentation.occurrences.add(
        range=[0, 9, 14],
        symbol=s_greet,
        symbol_roles=ROLE_DEFINITION,
    )
    d_helper.symbols.add(symbol=s_format, kind=scip_pb2.SymbolInformation.Function)
    d_helper.symbols.add(symbol=s_unused, kind=scip_pb2.SymbolInformation.Function)
    d_helper.symbols.add(symbol=s_shim, kind=scip_pb2.SymbolInformation.Function)
    d_helper.symbols.add(symbol=s_internal, kind=scip_pb2.SymbolInformation.Function)
    d_helper.symbols.add(
        symbol="local 0",
        kind=scip_pb2.SymbolInformation.Parameter,
        display_name="name",
        enclosing_symbol=s_greet,
    )

    # Document 2: src/widget.ts
    d_widget = index.documents.add(
        relative_path="src/widget.ts",
        language="TypeScript",
        text=widget_code if embed_text else "",
    )
    # Imports: greet (used) and unusedHelper (unused import!)
    d_widget.occurrences.add(range=[0, 9, 14], symbol=s_greet, symbol_roles=ROLE_IMPORT)
    d_widget.occurrences.add(range=[1, 9, 21], symbol=s_unused, symbol_roles=ROLE_IMPORT)
    # Runner interface + run method
    d_widget.occurrences.add(
        range=[3, 17, 23], enclosing_range=[3, 0, 5, 1], symbol=s_runner, symbol_roles=ROLE_DEFINITION
    )
    d_widget.occurrences.add(
        range=[4, 2, 5], enclosing_range=[4, 2, 4, 27], symbol=s_runner_run, symbol_roles=ROLE_DEFINITION
    )
    # Widget class + label field + run method
    d_widget.occurrences.add(
        range=[7, 13, 19], enclosing_range=[7, 0, 12, 1], symbol=s_widget, symbol_roles=ROLE_DEFINITION
    )
    d_widget.occurrences.add(range=[7, 31, 37], symbol=s_runner, symbol_roles=ROLE_READ_ACCESS)
    d_widget.occurrences.add(
        range=[8, 2, 7], enclosing_range=[8, 2, 8, 28], symbol=s_widget_label, symbol_roles=ROLE_DEFINITION
    )
    d_widget.occurrences.add(
        range=[9, 2, 5], enclosing_range=[9, 2, 11, 3], symbol=s_widget_run, symbol_roles=ROLE_DEFINITION
    )
    d_widget.occurrences.add(range=[10, 11, 16], symbol=s_greet, symbol_roles=ROLE_READ_ACCESS)
    # local 0 in widget.ts (same raw name as helper.ts — tests per-doc scoping!)
    d_widget.occurrences.add(range=[9, 6, 9], symbol="local 0", symbol_roles=ROLE_DEFINITION)
    # StaleConfig class
    d_widget.occurrences.add(
        range=[14, 13, 24], enclosing_range=[14, 0, 16, 1], symbol=s_stale, symbol_roles=ROLE_DEFINITION
    )

    d_widget.symbols.add(symbol=s_runner, kind=scip_pb2.SymbolInformation.Interface)
    d_widget.symbols.add(symbol=s_runner_run, kind=scip_pb2.SymbolInformation.Method)
    sym_w = d_widget.symbols.add(symbol=s_widget, kind=scip_pb2.SymbolInformation.Class)
    sym_w.relationships.add(symbol=s_runner, is_implementation=True)
    d_widget.symbols.add(symbol=s_widget_label, kind=scip_pb2.SymbolInformation.Field)
    sym_wrun = d_widget.symbols.add(symbol=s_widget_run, kind=scip_pb2.SymbolInformation.Method)
    sym_wrun.relationships.add(symbol=s_runner_run, is_implementation=True, is_reference=True)
    d_widget.symbols.add(symbol=s_stale, kind=scip_pb2.SymbolInformation.Class)
    d_widget.symbols.add(
        symbol="local 0",
        kind=scip_pb2.SymbolInformation.Parameter,
        display_name="who",
        enclosing_symbol=s_widget_run,
    )

    # Document 3 & 4: cycle_a.ts <-> cycle_b.ts
    d_a = index.documents.add(relative_path="src/cycle_a.ts", language="TypeScript")
    d_a.occurrences.add(range=[0, 9, 14], symbol=s_b, symbol_roles=ROLE_IMPORT)
    d_a.occurrences.add(range=[1, 16, 21], enclosing_range=[1, 0, 1, 56], symbol=s_a, symbol_roles=ROLE_DEFINITION)
    d_a.occurrences.add(range=[1, 41, 46], symbol=s_b, symbol_roles=ROLE_READ_ACCESS)
    d_a.symbols.add(symbol=s_a, kind=scip_pb2.SymbolInformation.Function)

    d_b = index.documents.add(relative_path="src/cycle_b.ts", language="TypeScript")
    d_b.occurrences.add(range=[0, 9, 14], symbol=s_a, symbol_roles=ROLE_IMPORT)
    d_b.occurrences.add(range=[1, 16, 21], enclosing_range=[1, 0, 1, 56], symbol=s_b, symbol_roles=ROLE_DEFINITION)
    d_b.occurrences.add(range=[1, 41, 46], symbol=s_a, symbol_roles=ROLE_READ_ACCESS)
    d_b.symbols.add(symbol=s_b, kind=scip_pb2.SymbolInformation.Function)

    # Document 5: src/app.ts
    d_app = index.documents.add(relative_path="src/app.ts", language="TypeScript")
    d_app.occurrences.add(range=[0, 9, 15], symbol=s_widget, symbol_roles=ROLE_IMPORT)
    d_app.occurrences.add(
        range=[1, 16, 20], enclosing_range=[1, 0, 4, 1], symbol=s_main, symbol_roles=ROLE_DEFINITION
    )
    d_app.occurrences.add(range=[2, 16, 22], symbol=s_widget, symbol_roles=ROLE_READ_ACCESS)
    d_app.occurrences.add(range=[3, 11, 14], symbol=s_widget_run, symbol_roles=ROLE_READ_ACCESS)
    d_app.occurrences.add(range=[3, 2, 5], symbol=s_ext_log, symbol_roles=ROLE_READ_ACCESS)
    d_app.symbols.add(symbol=s_main, kind=scip_pb2.SymbolInformation.Function)

    # Document 6: tests/helper.test.ts
    d_test = index.documents.add(relative_path="tests/helper.test.ts", language="TypeScript")
    d_test.occurrences.add(range=[0, 9, 14], symbol=s_greet, symbol_roles=ROLE_IMPORT | ROLE_TEST)
    d_test.occurrences.add(
        range=[1, 16, 25], enclosing_range=[1, 0, 3, 1], symbol=s_test_greet, symbol_roles=ROLE_DEFINITION | ROLE_TEST
    )
    d_test.occurrences.add(range=[2, 2, 7], symbol=s_greet, symbol_roles=ROLE_READ_ACCESS | ROLE_TEST)
    d_test.symbols.add(symbol=s_test_greet, kind=scip_pb2.SymbolInformation.Function)

    # External symbol
    ext = index.external_symbols.add(
        symbol=s_ext_log,
        kind=scip_pb2.SymbolInformation.Function,
        display_name="log",
        documentation=["Prints to stdout."],
    )
    ext.signature_documentation.language = "typescript"
    ext.signature_documentation.text = "function log(...data: any[]): void"

    payload = index.SerializeToString()
    scip_path = root / ("index.scip.gz" if gzipped else "index.scip")
    if gzipped:
        with gzip.open(scip_path, "wb") as fh:
            fh.write(payload)
    else:
        scip_path.write_bytes(payload)
    return scip_path
