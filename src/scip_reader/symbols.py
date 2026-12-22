"""Spec-compliant SCIP symbol string parser and kind normalization.

Grammar reference (from scip.proto):
    <symbol>               ::= <scheme> ' ' <package> ' ' (<descriptor>)+ | 'local ' <local-id>
    <package>              ::= <manager> ' ' <package-name> ' ' <version>
    <descriptor>           ::= <namespace> | <type> | <term> | <method>
                             | <type-parameter> | <parameter> | <meta> | <macro>
    <namespace>            ::= <name> '/'
    <type>                 ::= <name> '#'
    <term>                 ::= <name> '.'
    <meta>                 ::= <name> ':'
    <macro>                ::= <name> '!'
    <method>               ::= <name> '(' (<method-disambiguator>)? ').'
    <type-parameter>       ::= '[' <name> ']'
    <parameter>            ::= '(' <name> ')'
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from scip_reader.proto import scip_pb2

_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

_SIMPLE_IDENT_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_+-$"
)

_KIND_ENUM_TO_NAME: dict[int, str] = {
    v.number: v.name for v in scip_pb2.SymbolInformation.Kind.DESCRIPTOR.values
}

_KIND_ALIASES: dict[str, tuple[str, ...]] = {
    "class": ("class", "singleton_class", "contract"),
    "type": (
        "type",
        "type_alias",
        "class",
        "interface",
        "struct",
        "trait",
        "enum",
        "protocol",
        "union",
        "type_class",
        "associated_type",
    ),
    "function": ("function", "constructor"),
    "method": (
        "method",
        "abstract_method",
        "static_method",
        "singleton_method",
        "protocol_method",
        "pure_virtual_method",
        "trait_method",
        "type_class_method",
        "method_specification",
        "method_alias",
        "constructor",
        "getter",
        "setter",
    ),
    "property": (
        "property",
        "static_property",
        "field",
        "static_field",
        "static_data_member",
        "accessor",
        "getter",
        "setter",
    ),
    "field": ("field", "static_field", "static_data_member", "property", "static_property"),
    "variable": ("variable", "static_variable", "value", "constant"),
    "interface": ("interface", "protocol", "trait", "type_class"),
}


@dataclass(frozen=True, slots=True)
class ParsedDescriptor:
    """Single descriptor segment of a SCIP symbol."""

    name: str
    suffix: str  # Namespace, Type, Term, Method, TypeParameter, Parameter, Meta, Macro, Local
    disambiguator: str = ""
    raw_start: int = 0
    raw_end: int = 0


@dataclass(frozen=True, slots=True)
class ParsedSymbol:
    """Parsed components of a SCIP symbol string."""

    raw: str
    is_local: bool
    scheme: str
    package_manager: str
    package_name: str
    package_version: str
    descriptors_raw: str
    descriptors: tuple[ParsedDescriptor, ...]
    display_name: str
    short_name: str
    qualified_name: str
    parent_symbol: str | None
    last_suffix: str


def _read_space_escaped_token(text: str, pos: int) -> tuple[str, int]:
    """Read a space-delimited token where literal spaces are escaped as double spaces."""
    n = len(text)
    out: list[str] = []
    while pos < n:
        ch = text[pos]
        if ch == " ":
            if pos + 1 < n and text[pos + 1] == " ":
                out.append(" ")
                pos += 2
                continue
            pos += 1
            break
        out.append(ch)
        pos += 1
    token = "".join(out)
    return ("" if token == "." else token), pos


def _read_identifier(text: str, pos: int) -> tuple[str, int]:
    """Read a <simple-identifier> or backtick-escaped <escaped-identifier>."""
    n = len(text)
    if pos >= n:
        return "", pos
    if text[pos] == "`":
        pos += 1
        out: list[str] = []
        while pos < n:
            ch = text[pos]
            if ch == "`":
                if pos + 1 < n and text[pos + 1] == "`":
                    out.append("`")
                    pos += 2
                    continue
                pos += 1
                break
            out.append(ch)
            pos += 1
        return "".join(out), pos
    start = pos
    while pos < n and text[pos] in _SIMPLE_IDENT_CHARS:
        pos += 1
    return text[start:pos], pos


def _parse_descriptors(text: str, start_pos: int) -> list[ParsedDescriptor]:
    """Parse one or more SCIP descriptors starting at start_pos."""
    n = len(text)
    pos = start_pos
    descriptors: list[ParsedDescriptor] = []

    while pos < n:
        raw_start = pos
        ch = text[pos]

        # Type parameter: '[' <name> ']'
        if ch == "[":
            pos += 1
            name, pos = _read_identifier(text, pos)
            if pos < n and text[pos] == "]":
                pos += 1
            descriptors.append(
                ParsedDescriptor(
                    name=name, suffix="TypeParameter", raw_start=raw_start, raw_end=pos
                )
            )
            continue

        # Parameter: '(' <name> ')'
        if ch == "(":
            pos += 1
            name, pos = _read_identifier(text, pos)
            if pos < n and text[pos] == ")":
                pos += 1
            descriptors.append(
                ParsedDescriptor(name=name, suffix="Parameter", raw_start=raw_start, raw_end=pos)
            )
            continue

        name, pos = _read_identifier(text, pos)
        if pos >= n:
            if name:
                descriptors.append(
                    ParsedDescriptor(name=name, suffix="Term", raw_start=raw_start, raw_end=pos)
                )
            break

        sigil = text[pos]
        if sigil == "/":
            pos += 1
            descriptors.append(
                ParsedDescriptor(name=name, suffix="Namespace", raw_start=raw_start, raw_end=pos)
            )
        elif sigil == "#":
            pos += 1
            descriptors.append(
                ParsedDescriptor(name=name, suffix="Type", raw_start=raw_start, raw_end=pos)
            )
        elif sigil == ".":
            pos += 1
            descriptors.append(
                ParsedDescriptor(name=name, suffix="Term", raw_start=raw_start, raw_end=pos)
            )
        elif sigil == ":":
            pos += 1
            descriptors.append(
                ParsedDescriptor(name=name, suffix="Meta", raw_start=raw_start, raw_end=pos)
            )
        elif sigil == "!":
            pos += 1
            descriptors.append(
                ParsedDescriptor(name=name, suffix="Macro", raw_start=raw_start, raw_end=pos)
            )
        elif sigil == "(":
            # Method: <name> '(' [<disambiguator>] ').'
            pos += 1
            disamb_start = pos
            while pos < n and text[pos] != ")":
                pos += 1
            disamb = text[disamb_start:pos]
            if pos < n and text[pos] == ")":
                pos += 1
            if pos < n and text[pos] == ".":
                pos += 1
            descriptors.append(
                ParsedDescriptor(
                    name=name,
                    suffix="Method",
                    disambiguator=disamb,
                    raw_start=raw_start,
                    raw_end=pos,
                )
            )
        else:
            # Unexpected character: consume rest gracefully to avoid infinite loop.
            pos += 1
            if name or sigil:
                descriptors.append(
                    ParsedDescriptor(
                        name=name or sigil,
                        suffix="UnspecifiedSuffix",
                        raw_start=raw_start,
                        raw_end=pos,
                    )
                )

    return descriptors


def parse_symbol(raw: str) -> ParsedSymbol:
    """Parse a raw SCIP symbol string into structured metadata."""
    if not raw:
        return ParsedSymbol(
            raw="",
            is_local=False,
            scheme="",
            package_manager="",
            package_name="",
            package_version="",
            descriptors_raw="",
            descriptors=(),
            display_name="",
            short_name="",
            qualified_name="",
            parent_symbol=None,
            last_suffix="UnspecifiedSuffix",
        )

    if raw.startswith("local "):
        local_id = raw[6:]
        desc = ParsedDescriptor(name=local_id, suffix="Local", raw_start=6, raw_end=len(raw))
        return ParsedSymbol(
            raw=raw,
            is_local=True,
            scheme="local",
            package_manager="",
            package_name="",
            package_version="",
            descriptors_raw=local_id,
            descriptors=(desc,),
            display_name=local_id,
            short_name=local_id,
            qualified_name=raw,
            parent_symbol=None,
            last_suffix="Local",
        )

    pos = 0
    scheme, pos = _read_space_escaped_token(raw, pos)
    manager, pos = _read_space_escaped_token(raw, pos)
    pkg_name, pos = _read_space_escaped_token(raw, pos)
    pkg_version, pos = _read_space_escaped_token(raw, pos)

    descriptors_raw = raw[pos:]
    descriptors = tuple(_parse_descriptors(raw, pos))

    if descriptors:
        display_name = descriptors[-1].name
        last_suffix = descriptors[-1].suffix
        qualified_name = ".".join(d.name for d in descriptors if d.name)
        non_ns = [d.name for d in descriptors if d.suffix != "Namespace" and d.name]
        short_name = ".".join(non_ns) if non_ns else display_name
        parent_symbol = raw[: descriptors[-1].raw_start] if len(descriptors) >= 2 else None
    else:
        display_name = descriptors_raw or raw
        last_suffix = "UnspecifiedSuffix"
        qualified_name = display_name
        short_name = display_name
        parent_symbol = None

    return ParsedSymbol(
        raw=raw,
        is_local=False,
        scheme=scheme,
        package_manager=manager,
        package_name=pkg_name,
        package_version=pkg_version,
        descriptors_raw=descriptors_raw,
        descriptors=descriptors,
        display_name=display_name,
        short_name=short_name,
        qualified_name=qualified_name,
        parent_symbol=parent_symbol,
        last_suffix=last_suffix,
    )


def kind_enum_to_raw(kind_value: int) -> str:
    """Return the exact SCIP Kind enum name for an integer value."""
    return _KIND_ENUM_TO_NAME.get(kind_value, "UnspecifiedKind")


def normalize_kind(kind_value: int, parsed: ParsedSymbol) -> str:
    """Normalize SCIP SymbolInformation.Kind to lowercase snake_case, inferring from descriptor if unspecified."""
    raw_name = _KIND_ENUM_TO_NAME.get(kind_value, "UnspecifiedKind")
    if kind_value != 0 and raw_name != "UnspecifiedKind":
        return _CAMEL_SPLIT_RE.sub("_", raw_name).lower()

    # Fallback inference from SCIP descriptor grammar when indexer left kind unspecified.
    suffix = parsed.last_suffix
    parent_suffix = parsed.descriptors[-2].suffix if len(parsed.descriptors) >= 2 else None

    if suffix == "Type":
        return "type"
    if suffix == "Method":
        return "method" if parent_suffix == "Type" else "function"
    if suffix == "Term":
        return "property" if parent_suffix == "Type" else "variable"
    if suffix == "Namespace":
        return "namespace"
    if suffix == "Parameter":
        return "parameter"
    if suffix == "TypeParameter":
        return "type_parameter"
    if suffix == "Macro":
        return "macro"
    if suffix == "Meta":
        return "meta"
    if suffix == "Local":
        return "local"
    return "unknown"


def expand_kind_filter(kind_query: str) -> tuple[str, ...]:
    """Expand a user-provided --kind filter into matching normalized kind strings."""
    cleaned = kind_query.strip().lower().replace("-", "_")
    if cleaned in _KIND_ALIASES:
        return _KIND_ALIASES[cleaned]
    return (cleaned,)
