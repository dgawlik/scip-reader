"""Unpack a SCIP protobuf index file into a DuckDB database."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

from scip_reader.db import POST_LOAD_SQL, SCHEMA_SQL
from scip_reader.proto import scip_pb2
from scip_reader.reader import (
    decode_project_root_uri,
    extract_enclosing_range,
    extract_occurrence_range,
    iter_scip_index,
    normalize_relative_path,
)
from scip_reader.symbols import kind_enum_to_raw, normalize_kind, parse_symbol

_PROTOCOL_VERSION_NAMES = {
    v.number: v.name for v in scip_pb2.ProtocolVersion.DESCRIPTOR.values
}
_TEXT_ENCODING_NAMES = {
    v.number: v.name for v in scip_pb2.TextEncoding.DESCRIPTOR.values
}
_POSITION_ENCODING_NAMES = {
    v.number: v.name for v in scip_pb2.PositionEncoding.DESCRIPTOR.values
}
_SYNTAX_KIND_NAMES = {
    v.number: v.name for v in scip_pb2.SyntaxKind.DESCRIPTOR.values
}
_SEVERITY_NAMES = {
    v.number: v.name for v in scip_pb2.Severity.DESCRIPTOR.values
}
_DIAG_TAG_NAMES = {
    v.number: v.name for v in scip_pb2.DiagnosticTag.DESCRIPTOR.values
}

# SymbolRole bitflags from scip.proto
ROLE_DEFINITION = 0x1
ROLE_IMPORT = 0x2
ROLE_WRITE_ACCESS = 0x4
ROLE_READ_ACCESS = 0x8
ROLE_GENERATED = 0x10
ROLE_TEST = 0x20
ROLE_FORWARD_DEFINITION = 0x40

_FLUSH_BATCH_SIZE = 50_000


@dataclass(slots=True)
class UnpackStats:
    """Summary metrics from unpacking a SCIP file to DuckDB."""

    scip_path: Path
    db_path: Path
    documents: int
    symbols: int
    occurrences: int
    relationships: int
    diagnostics: int
    signature_occurrences: int
    file_deps: int
    elapsed_seconds: float
    db_size_bytes: int


@dataclass(slots=True)
class _SymbolAccumulator:
    """Mutable in-memory accumulator for a unique symbol during unpacking."""

    symbol_id: int
    symbol: str
    doc_scope_id: int | None
    is_local: bool
    is_external: bool
    scheme: str
    package_manager: str
    package_name: str
    package_version: str
    descriptors: str
    display_name: str
    short_name: str
    qualified_name: str
    parent_symbol: str | None
    kind: str
    kind_raw: str
    descriptor_suffix: str
    documentation: str | None = None
    signature_language: str | None = None
    signature_text: str | None = None
    enclosing_symbol: str | None = None
    def_doc_id: int | None = None
    def_start_line: int | None = None
    def_start_col: int | None = None
    def_end_line: int | None = None
    def_end_col: int | None = None
    def_enclosing_start_line: int | None = None
    def_enclosing_start_col: int | None = None
    def_enclosing_end_line: int | None = None
    def_enclosing_end_col: int | None = None
    def_is_forward: bool = False


class _ColumnBatch:
    """Columnar batch buffer for fast DuckDB unnest() bulk insertion."""

    def __init__(self, table: str, column_types: tuple[str, ...]) -> None:
        self.table = table
        self.column_types = column_types
        self.cols: list[list[Any]] = [[] for _ in column_types]
        self.total_inserted = 0
        select_expr = ", ".join(f"unnest(?::{col_type}[])" for col_type in column_types)
        self._insert_sql = f"INSERT INTO {table} SELECT {select_expr}"

    def append(self, row: tuple[Any, ...]) -> None:
        for col, val in zip(self.cols, row, strict=True):
            col.append(val)

    def __len__(self) -> int:
        return len(self.cols[0]) if self.cols else 0

    def flush(self, conn: duckdb.DuckDBPyConnection) -> None:
        n = len(self)
        if n == 0:
            return
        conn.execute(self._insert_sql, self.cols)
        self.total_inserted += n
        for col in self.cols:
            col.clear()


def _get_or_create_symbol(
    registry: dict[tuple[int | None, str], _SymbolAccumulator],
    raw_symbol: str,
    doc_id: int | None,
    *,
    is_external: bool,
) -> _SymbolAccumulator:
    parsed = parse_symbol(raw_symbol)
    scope_id = doc_id if parsed.is_local else None
    key = (scope_id, raw_symbol)
    acc = registry.get(key)
    if acc is not None:
        if not is_external:
            acc.is_external = False
        return acc

    sym_id = len(registry) + 1
    acc = _SymbolAccumulator(
        symbol_id=sym_id,
        symbol=raw_symbol,
        doc_scope_id=scope_id,
        is_local=parsed.is_local,
        is_external=is_external,
        scheme=parsed.scheme,
        package_manager=parsed.package_manager,
        package_name=parsed.package_name,
        package_version=parsed.package_version,
        descriptors=parsed.descriptors_raw,
        display_name=parsed.display_name,
        short_name=parsed.short_name,
        qualified_name=parsed.qualified_name,
        parent_symbol=parsed.parent_symbol,
        kind=normalize_kind(0, parsed),
        kind_raw="UnspecifiedKind",
        descriptor_suffix=parsed.last_suffix,
    )
    registry[key] = acc
    return acc


def _apply_symbol_info(
    registry: dict[tuple[int | None, str], _SymbolAccumulator],
    sym_info: scip_pb2.SymbolInformation,
    doc_id: int | None,
    *,
    is_external: bool,
    rel_batch: _ColumnBatch,
    sig_occ_batch: _ColumnBatch,
    skip_local: bool,
) -> None:
    raw = sym_info.symbol
    if not raw:
        return
    if skip_local and raw.startswith("local "):
        return

    acc = _get_or_create_symbol(registry, raw, doc_id, is_external=is_external)
    parsed = parse_symbol(raw)

    if sym_info.kind != 0:
        acc.kind_raw = kind_enum_to_raw(sym_info.kind)
        acc.kind = normalize_kind(sym_info.kind, parsed)

    if sym_info.display_name:
        acc.display_name = sym_info.display_name
        if acc.is_local:
            acc.short_name = sym_info.display_name

    if sym_info.documentation:
        joined = "\n\n".join(doc.strip() for doc in sym_info.documentation if doc.strip())
        if joined:
            acc.documentation = joined

    if sym_info.enclosing_symbol:
        acc.enclosing_symbol = sym_info.enclosing_symbol
        if not acc.parent_symbol:
            acc.parent_symbol = sym_info.enclosing_symbol

    if sym_info.HasField("signature_documentation"):
        sig = sym_info.signature_documentation
        if sig.language:
            acc.signature_language = sig.language
        if sig.text:
            acc.signature_text = sig.text
        for socc in sig.occurrences:
            s_line, s_col, e_line, e_col = extract_occurrence_range(socc)
            sig_occ_batch.append(
                (
                    acc.symbol_id,
                    socc.symbol or None,
                    s_line,
                    s_col,
                    e_line,
                    e_col,
                    socc.symbol_roles,
                    _SYNTAX_KIND_NAMES.get(socc.syntax_kind, "UnspecifiedSyntaxKind"),
                )
            )

    for rel in sym_info.relationships:
        if not rel.symbol:
            continue
        rel_batch.append(
            (
                acc.symbol_id,
                raw,
                rel.symbol,
                bool(rel.is_reference),
                bool(rel.is_implementation),
                bool(rel.is_type_definition),
                bool(rel.is_definition),
            )
        )


def unpack_scip_to_duckdb(
    scip_path: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    skip_local: bool = False,
    store_text: bool = True,
) -> UnpackStats:
    """Stream a SCIP protobuf file and dump all structured tables into a DuckDB database."""
    t0 = time.perf_counter()
    src_path = Path(scip_path).expanduser().resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"SCIP index file not found: {src_path}")

    out_path = Path(db_path).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Atomic write via temp sibling file so existing DB is never left half-written.
    tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    tmp_wal = Path(f"{tmp_path}.wal")
    for stale in (tmp_path, tmp_wal):
        if stale.exists():
            stale.unlink()

    conn = duckdb.connect(str(tmp_path))
    try:
        conn.execute(SCHEMA_SQL)

        doc_batch = _ColumnBatch(
            "documents",
            ("INTEGER", "VARCHAR", "VARCHAR", "VARCHAR", "VARCHAR", "VARCHAR"),
        )
        occ_batch = _ColumnBatch(
            "occurrences",
            (
                "BIGINT",
                "INTEGER",
                "INTEGER",
                "VARCHAR",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "BOOLEAN",
                "BOOLEAN",
                "BOOLEAN",
                "BOOLEAN",
                "BOOLEAN",
                "BOOLEAN",
                "BOOLEAN",
                "VARCHAR",
                "VARCHAR",
            ),
        )
        rel_batch = _ColumnBatch(
            "relationships",
            ("INTEGER", "VARCHAR", "VARCHAR", "BOOLEAN", "BOOLEAN", "BOOLEAN", "BOOLEAN"),
        )
        diag_batch = _ColumnBatch(
            "diagnostics",
            (
                "INTEGER",
                "BIGINT",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR[]",
            ),
        )
        sig_occ_batch = _ColumnBatch(
            "signature_occurrences",
            (
                "INTEGER",
                "VARCHAR",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "VARCHAR",
            ),
        )

        metadata_written = False
        unpacked_at = datetime.now(timezone.utc).replace(tzinfo=None)
        doc_path_to_id: dict[str, int] = {}
        symbols_registry: dict[tuple[int | None, str], _SymbolAccumulator] = {}
        next_occ_id = 1

        for event_kind, message in iter_scip_index(src_path):
            if event_kind == "metadata":
                meta: scip_pb2.Metadata = message
                tool_name = meta.tool_info.name if meta.HasField("tool_info") else ""
                tool_version = meta.tool_info.version if meta.HasField("tool_info") else ""
                tool_args = (
                    list(meta.tool_info.arguments) if meta.HasField("tool_info") else []
                )
                project_root = meta.project_root
                project_root_path = decode_project_root_uri(project_root)
                conn.execute(
                    """
                    INSERT INTO metadata VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        _PROTOCOL_VERSION_NAMES.get(meta.version, "UnspecifiedProtocolVersion"),
                        int(meta.version),
                        tool_name,
                        tool_version,
                        tool_args,
                        project_root,
                        project_root_path,
                        _TEXT_ENCODING_NAMES.get(
                            meta.text_document_encoding, "UnspecifiedTextEncoding"
                        ),
                        str(src_path),
                        unpacked_at,
                    ],
                )
                metadata_written = True

            elif event_kind == "document":
                doc: scip_pb2.Document = message
                rel_path = normalize_relative_path(doc.relative_path)
                if not rel_path:
                    continue

                doc_id = doc_path_to_id.get(rel_path)
                if doc_id is None:
                    doc_id = len(doc_path_to_id) + 1
                    doc_path_to_id[rel_path] = doc_id
                    filename = rel_path.rsplit("/", 1)[-1]
                    doc_text = doc.text if (store_text and doc.text) else None
                    doc_batch.append(
                        (
                            doc_id,
                            rel_path,
                            filename,
                            doc.language or "",
                            _POSITION_ENCODING_NAMES.get(
                                doc.position_encoding, "UnspecifiedPositionEncoding"
                            ),
                            doc_text,
                        )
                    )
                    if len(doc_batch) >= 5_000:
                        doc_batch.flush(conn)

                # Process document-level SymbolInformation entries
                for sym_info in doc.symbols:
                    _apply_symbol_info(
                        symbols_registry,
                        sym_info,
                        doc_id,
                        is_external=False,
                        rel_batch=rel_batch,
                        sig_occ_batch=sig_occ_batch,
                        skip_local=skip_local,
                    )

                # Process occurrences
                for occ in doc.occurrences:
                    raw_sym = occ.symbol
                    if skip_local and raw_sym.startswith("local "):
                        continue

                    roles = int(occ.symbol_roles)
                    is_def = bool(roles & ROLE_DEFINITION)
                    is_imp = bool(roles & ROLE_IMPORT)
                    is_write = bool(roles & ROLE_WRITE_ACCESS)
                    is_read = bool(roles & ROLE_READ_ACCESS)
                    is_gen = bool(roles & ROLE_GENERATED)
                    is_test = bool(roles & ROLE_TEST)
                    is_fwd = bool(roles & ROLE_FORWARD_DEFINITION)

                    s_line, s_col, e_line, e_col = extract_occurrence_range(occ)
                    enc = extract_enclosing_range(occ)
                    enc_sl, enc_sc, enc_el, enc_ec = enc if enc is not None else (None, None, None, None)

                    sym_id: int | None = None
                    if raw_sym:
                        acc = _get_or_create_symbol(
                            symbols_registry,
                            raw_sym,
                            doc_id,
                            is_external=not is_def,
                        )
                        sym_id = acc.symbol_id
                        if is_def:
                            acc.is_external = False
                            should_set_def = (
                                acc.def_doc_id is None
                                or (acc.def_is_forward and not is_fwd)
                            )
                            if should_set_def:
                                acc.def_doc_id = doc_id
                                acc.def_start_line = s_line
                                acc.def_start_col = s_col
                                acc.def_end_line = e_line
                                acc.def_end_col = e_col
                                acc.def_enclosing_start_line = enc_sl
                                acc.def_enclosing_start_col = enc_sc
                                acc.def_enclosing_end_line = enc_el
                                acc.def_enclosing_end_col = enc_ec
                                acc.def_is_forward = is_fwd

                    override_doc = (
                        "\n\n".join(d.strip() for d in occ.override_documentation if d.strip())
                        if occ.override_documentation
                        else None
                    )

                    occ_id = next_occ_id
                    next_occ_id += 1
                    occ_batch.append(
                        (
                            occ_id,
                            doc_id,
                            sym_id,
                            raw_sym or None,
                            s_line,
                            s_col,
                            e_line,
                            e_col,
                            enc_sl,
                            enc_sc,
                            enc_el,
                            enc_ec,
                            roles,
                            is_def,
                            is_imp,
                            is_write,
                            is_read,
                            is_gen,
                            is_test,
                            is_fwd,
                            _SYNTAX_KIND_NAMES.get(occ.syntax_kind, "UnspecifiedSyntaxKind"),
                            override_doc,
                        )
                    )

                    for diag in occ.diagnostics:
                        tags = [
                            _DIAG_TAG_NAMES.get(int(t), "UnspecifiedDiagnosticTag")
                            for t in diag.tags
                        ]
                        diag_batch.append(
                            (
                                doc_id,
                                occ_id,
                                s_line,
                                s_col,
                                e_line,
                                e_col,
                                _SEVERITY_NAMES.get(diag.severity, "UnspecifiedSeverity"),
                                diag.code or None,
                                diag.message or "",
                                diag.source or None,
                                tags,
                            )
                        )

                    if len(occ_batch) >= _FLUSH_BATCH_SIZE:
                        occ_batch.flush(conn)
                    if len(rel_batch) >= _FLUSH_BATCH_SIZE:
                        rel_batch.flush(conn)
                    if len(diag_batch) >= _FLUSH_BATCH_SIZE:
                        diag_batch.flush(conn)
                    if len(sig_occ_batch) >= _FLUSH_BATCH_SIZE:
                        sig_occ_batch.flush(conn)

            elif event_kind == "external_symbol":
                _apply_symbol_info(
                    symbols_registry,
                    message,
                    doc_id=None,
                    is_external=True,
                    rel_batch=rel_batch,
                    sig_occ_batch=sig_occ_batch,
                    skip_local=skip_local,
                )

        if not metadata_written:
            conn.execute(
                """
                INSERT INTO metadata VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    "UnspecifiedProtocolVersion",
                    0,
                    "",
                    "",
                    [],
                    "",
                    "",
                    "UnspecifiedTextEncoding",
                    str(src_path),
                    unpacked_at,
                ],
            )

        # Flush remaining batches
        doc_batch.flush(conn)
        occ_batch.flush(conn)
        rel_batch.flush(conn)
        diag_batch.flush(conn)
        sig_occ_batch.flush(conn)

        # Bulk-insert all accumulated symbols in batches
        sym_batch = _ColumnBatch(
            "symbols",
            (
                "INTEGER",
                "VARCHAR",
                "INTEGER",
                "BOOLEAN",
                "BOOLEAN",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "VARCHAR",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
                "INTEGER",
            ),
        )
        for acc in symbols_registry.values():
            sym_batch.append(
                (
                    acc.symbol_id,
                    acc.symbol,
                    acc.doc_scope_id,
                    acc.is_local,
                    acc.is_external,
                    acc.scheme,
                    acc.package_manager,
                    acc.package_name,
                    acc.package_version,
                    acc.descriptors,
                    acc.display_name,
                    acc.short_name,
                    acc.qualified_name,
                    acc.parent_symbol,
                    acc.kind,
                    acc.kind_raw,
                    acc.descriptor_suffix,
                    acc.documentation,
                    acc.signature_language,
                    acc.signature_text,
                    acc.enclosing_symbol,
                    acc.def_doc_id,
                    acc.def_start_line,
                    acc.def_start_col,
                    acc.def_end_line,
                    acc.def_end_col,
                    acc.def_enclosing_start_line,
                    acc.def_enclosing_start_col,
                    acc.def_enclosing_end_line,
                    acc.def_enclosing_end_col,
                )
            )
            if len(sym_batch) >= _FLUSH_BATCH_SIZE:
                sym_batch.flush(conn)
        sym_batch.flush(conn)

        # Build derived file_deps table, views, and secondary indexes
        conn.execute(POST_LOAD_SQL)

        file_deps_count = conn.execute("SELECT COUNT(*) FROM file_deps").fetchone()[0]
        conn.execute("CHECKPOINT")
    except Exception:
        conn.close()
        for stale in (tmp_path, tmp_wal):
            if stale.exists():
                stale.unlink()
        raise
    else:
        conn.close()

    # Atomically swap temp DB into destination path (cleaning any old WAL).
    out_wal = Path(f"{out_path}.wal")
    if out_wal.exists():
        out_wal.unlink()
    os.replace(tmp_path, out_path)
    if tmp_wal.exists():
        tmp_wal.unlink()

    elapsed = time.perf_counter() - t0
    return UnpackStats(
        scip_path=src_path,
        db_path=out_path,
        documents=doc_batch.total_inserted,
        symbols=sym_batch.total_inserted,
        occurrences=occ_batch.total_inserted,
        relationships=rel_batch.total_inserted,
        diagnostics=diag_batch.total_inserted,
        signature_occurrences=sig_occ_batch.total_inserted,
        file_deps=int(file_deps_count),
        elapsed_seconds=elapsed,
        db_size_bytes=out_path.stat().st_size,
    )
