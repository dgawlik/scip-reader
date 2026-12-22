"""Streaming protobuf reader for SCIP (.scip / .scip.gz) index files.

Per scip.proto, an Index payload can be very large; top-level fields are:
  - field 1: Metadata (wire type 2)
  - field 2: repeated Document (wire type 2)
  - field 3: repeated SymbolInformation external_symbols (wire type 2)

This reader streams top-level Index fields sequentially without materializing
the entire Index protobuf object in memory, while delegating each sub-message
to the compiled scip_pb2 protobuf parser.
"""

from __future__ import annotations

import gzip
import io
import os
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO, Literal
from urllib.parse import unquote, urlparse

from scip_reader.proto import scip_pb2

IndexEvent = (
    tuple[Literal["metadata"], scip_pb2.Metadata]
    | tuple[Literal["document"], scip_pb2.Document]
    | tuple[Literal["external_symbol"], scip_pb2.SymbolInformation]
)

_GZIP_MAGIC = b"\x1f\x8b"


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    """Read exactly `size` bytes from stream or raise EOFError."""
    if size == 0:
        return b""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError(f"Unexpected EOF while reading SCIP protobuf ({remaining} bytes short)")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks) if len(chunks) > 1 else chunks[0]


def _read_varint(stream: BinaryIO) -> int | None:
    """Read an unsigned base-128 varint from stream. Returns None on clean EOF at boundary."""
    result = 0
    shift = 0
    while True:
        b = stream.read(1)
        if not b:
            if shift == 0:
                return None
            raise EOFError("Unexpected EOF inside protobuf varint")
        byte = b[0]
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result
        shift += 7
        if shift > 70:
            raise ValueError("Malformed protobuf varint (>10 bytes)")


def _skip_field(stream: BinaryIO, wire_type: int) -> None:
    """Skip an unknown protobuf field according to its wire type."""
    if wire_type == 0:  # varint
        if _read_varint(stream) is None:
            raise EOFError("Unexpected EOF skipping varint field")
    elif wire_type == 1:  # 64-bit
        _read_exact(stream, 8)
    elif wire_type == 2:  # length-delimited
        length = _read_varint(stream)
        if length is None:
            raise EOFError("Unexpected EOF skipping length-delimited field")
        _read_exact(stream, length)
    elif wire_type == 5:  # 32-bit
        _read_exact(stream, 4)
    else:
        raise ValueError(f"Unsupported protobuf wire type {wire_type} in SCIP Index")


def open_scip_stream(path: str | os.PathLike[str]) -> BinaryIO:
    """Open a .scip file (plain or gzipped) as a buffered binary stream."""
    file_path = Path(path)
    raw = file_path.open("rb")
    magic = raw.read(2)
    raw.seek(0)
    if magic == _GZIP_MAGIC:
        return gzip.GzipFile(fileobj=raw, mode="rb")  # type: ignore[return-value]
    return raw


def iter_scip_index(path: str | os.PathLike[str]) -> Iterator[IndexEvent]:
    """Stream top-level messages (metadata, document, external_symbol) from a SCIP index file."""
    with open_scip_stream(path) as stream:
        yield from iter_scip_stream(stream)


def iter_scip_stream(stream: BinaryIO) -> Iterator[IndexEvent]:
    """Stream top-level SCIP Index messages from an arbitrary binary stream."""
    buffered = stream if isinstance(stream, io.BufferedIOBase) else io.BufferedReader(stream)  # type: ignore[arg-type]
    while True:
        tag = _read_varint(buffered)
        if tag is None:
            break
        field_number = tag >> 3
        wire_type = tag & 0x7

        if wire_type == 2 and field_number in (1, 2, 3):
            length = _read_varint(buffered)
            if length is None:
                raise EOFError("Unexpected EOF reading message length")
            payload = _read_exact(buffered, length)
            if field_number == 1:
                msg = scip_pb2.Metadata()
                msg.ParseFromString(payload)
                yield ("metadata", msg)
            elif field_number == 2:
                msg = scip_pb2.Document()
                msg.ParseFromString(payload)
                yield ("document", msg)
            else:
                msg = scip_pb2.SymbolInformation()
                msg.ParseFromString(payload)
                yield ("external_symbol", msg)
        else:
            _skip_field(buffered, wire_type)


def extract_occurrence_range(occ: scip_pb2.Occurrence) -> tuple[int, int, int, int]:
    """Extract (start_line, start_col, end_line, end_col) honoring typed_range over deprecated range."""
    which = occ.WhichOneof("typed_range")
    if which == "single_line_range":
        r = occ.single_line_range
        return (r.line, r.start_character, r.line, r.end_character)
    if which == "multi_line_range":
        r = occ.multi_line_range
        return (r.start_line, r.start_character, r.end_line, r.end_character)
    vals = occ.range
    if len(vals) == 3:
        return (vals[0], vals[1], vals[0], vals[2])
    if len(vals) >= 4:
        return (vals[0], vals[1], vals[2], vals[3])
    return (0, 0, 0, 0)


def extract_enclosing_range(
    occ: scip_pb2.Occurrence,
) -> tuple[int, int, int, int] | None:
    """Extract optional enclosing range honoring typed_enclosing_range over deprecated enclosing_range."""
    which = occ.WhichOneof("typed_enclosing_range")
    if which == "single_line_enclosing_range":
        r = occ.single_line_enclosing_range
        return (r.line, r.start_character, r.line, r.end_character)
    if which == "multi_line_enclosing_range":
        r = occ.multi_line_enclosing_range
        return (r.start_line, r.start_character, r.end_line, r.end_character)
    vals = occ.enclosing_range
    if len(vals) == 3:
        return (vals[0], vals[1], vals[0], vals[2])
    if len(vals) >= 4:
        return (vals[0], vals[1], vals[2], vals[3])
    return None


def decode_project_root_uri(project_root: str) -> str:
    """Decode a SCIP Metadata.project_root file:// URI into a clean cross-platform path."""
    if not project_root:
        return ""
    if not project_root.startswith("file://"):
        return project_root
    parsed = urlparse(project_root)
    path = unquote(parsed.path)
    # Windows file URI: file:///C:/Users/... -> parsed.path == '/C:/Users/...'
    if len(path) >= 3 and path[0] == "/" and path[2] == ":" and path[1].isalpha():
        path = path[1:]
    elif parsed.netloc:
        # UNC path file://server/share/...
        path = f"//{parsed.netloc}{path}"
    return path


def normalize_relative_path(rel_path: str) -> str:
    """Normalize a SCIP document relative path to POSIX forward slashes without leading './' or '/'."""
    normalized = rel_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")
