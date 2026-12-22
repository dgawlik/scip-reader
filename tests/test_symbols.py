"""Unit tests for SCIP symbol string parser and kind normalization."""

from __future__ import annotations

from scip_reader.proto import scip_pb2
from scip_reader.symbols import expand_kind_filter, normalize_kind, parse_symbol


def test_parse_typescript_method_with_escaped_filename() -> None:
    raw = "scip-typescript npm my-pkg 1.0.0 src/`helper.ts`/Widget#run()."
    p = parse_symbol(raw)
    assert not p.is_local
    assert p.scheme == "scip-typescript"
    assert p.package_manager == "npm"
    assert p.package_name == "my-pkg"
    assert p.package_version == "1.0.0"
    assert [d.name for d in p.descriptors] == ["src", "helper.ts", "Widget", "run"]
    assert [d.suffix for d in p.descriptors] == ["Namespace", "Namespace", "Type", "Method"]
    assert p.display_name == "run"
    assert p.short_name == "Widget.run"
    assert p.qualified_name == "src.helper.ts.Widget.run"
    assert p.parent_symbol == "scip-typescript npm my-pkg 1.0.0 src/`helper.ts`/Widget#"
    assert normalize_kind(0, p) == "method"


def test_parse_method_with_disambiguator_and_parameter() -> None:
    raw = "scip-java maven org.example 2.0 com/example/MyClass#overloaded(+1).(arg0)"
    p = parse_symbol(raw)
    assert [d.suffix for d in p.descriptors] == [
        "Namespace",
        "Namespace",
        "Type",
        "Method",
        "Parameter",
    ]
    assert p.descriptors[3].name == "overloaded"
    assert p.descriptors[3].disambiguator == "+1"
    assert p.display_name == "arg0"
    assert p.short_name == "MyClass.overloaded.arg0"
    assert p.parent_symbol == "scip-java maven org.example 2.0 com/example/MyClass#overloaded(+1)."
    assert normalize_kind(0, p) == "parameter"


def test_parse_type_parameter_and_macro_and_meta() -> None:
    p_tp = parse_symbol("rust-analyzer cargo crate 0.1.0 mod/Box#[T]")
    assert p_tp.descriptors[-1].name == "T"
    assert p_tp.descriptors[-1].suffix == "TypeParameter"
    assert normalize_kind(0, p_tp) == "type_parameter"

    p_macro = parse_symbol("rust-analyzer cargo crate 0.1.0 mod/println!")
    assert p_macro.display_name == "println"
    assert p_macro.last_suffix == "Macro"
    assert normalize_kind(0, p_macro) == "macro"

    p_meta = parse_symbol("scip-python python . . pkg/module:attr")
    assert p_meta.package_name == ""
    assert p_meta.package_version == ""
    assert p_meta.descriptors[1].suffix == "Meta"


def test_parse_escaped_spaces_and_backticks() -> None:
    raw = "my  scheme npm my  pkg 1.0.0 `weird``name`/greet()."
    p = parse_symbol(raw)
    assert p.scheme == "my scheme"
    assert p.package_name == "my pkg"
    assert p.descriptors[0].name == "weird`name"
    assert p.display_name == "greet"
    assert p.short_name == "greet"
    assert normalize_kind(0, p) == "function"


def test_parse_local_symbol() -> None:
    p = parse_symbol("local 42")
    assert p.is_local
    assert p.scheme == "local"
    assert p.display_name == "42"
    assert p.parent_symbol is None
    assert normalize_kind(0, p) == "local"


def test_normalize_explicit_kind_and_aliases() -> None:
    p = parse_symbol("scip-python python app 0.1.0 app/MyClass#")
    assert normalize_kind(scip_pb2.SymbolInformation.Class, p) == "class"
    assert normalize_kind(scip_pb2.SymbolInformation.StaticMethod, p) == "static_method"
    assert "static_method" in expand_kind_filter("method")
    assert "interface" in expand_kind_filter("type")
