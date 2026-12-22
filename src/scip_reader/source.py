"""Source code loader and snippet extraction from embedded SCIP text or disk."""

from __future__ import annotations

import os
from pathlib import Path

from scip_reader.db import DebugConnection


class SourceResolver:
    """Resolve source file lines from DuckDB `documents.text` or local filesystem."""

    def __init__(
        self,
        db: DebugConnection,
        db_path: Path,
        explicit_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self.db = db
        self._cache: dict[int, list[str] | None] = {}
        self.roots: list[Path] = []

        if explicit_root:
            self.roots.append(Path(explicit_root).expanduser().resolve())
        else:
            row = db.fetchone("SELECT project_root_path FROM metadata LIMIT 1")
            if row and row[0]:
                meta_root = Path(row[0])
                if meta_root.is_dir():
                    self.roots.append(meta_root)
            self.roots.append(db_path.parent)
            cwd = Path.cwd().resolve()
            if cwd != db_path.parent:
                self.roots.append(cwd)

    def get_lines(self, doc_id: int, relative_path: str) -> list[str] | None:
        """Return 0-indexed list of source lines for a document, or None if unavailable."""
        if doc_id in self._cache:
            return self._cache[doc_id]

        # 1. Check embedded text in DuckDB documents table.
        row = self.db.fetchone("SELECT text FROM documents WHERE doc_id = ?", [doc_id])
        if row and row[0]:
            lines = row[0].splitlines()
            self._cache[doc_id] = lines
            return lines

        # 2. Fall back to filesystem lookup across candidate roots.
        rel = Path(*relative_path.split("/"))
        for root in self.roots:
            candidate = root / rel
            if candidate.is_file():
                try:
                    content = candidate.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                lines = content.splitlines()
                self._cache[doc_id] = lines
                return lines

        self._cache[doc_id] = None
        return None

    def get_line(self, doc_id: int, relative_path: str, line_0based: int) -> str | None:
        """Return a single line (0-based index) or None."""
        lines = self.get_lines(doc_id, relative_path)
        if lines is None or line_0based < 0 or line_0based >= len(lines):
            return None
        return lines[line_0based]

    def get_definition_snippet(
        self,
        doc_id: int,
        relative_path: str,
        start_line: int,
        end_line: int | None,
        *,
        has_enclosing: bool,
        max_lines: int = 80,
        max_chars: int = 32_000,
    ) -> tuple[list[tuple[int, str]], bool] | None:
        """Extract a definition body as 1-based (line_no, text) tuples plus truncation flag."""
        lines = self.get_lines(doc_id, relative_path)
        if lines is None or not lines:
            return None

        start = max(0, min(start_line, len(lines) - 1))
        if has_enclosing and end_line is not None and end_line >= start:
            end = min(end_line, len(lines) - 1)
        else:
            end = _infer_block_end(lines, start, max_scan=max(max_lines, 120) if max_lines > 0 else 400)

        truncated = False
        if max_lines > 0 and (end - start + 1) > max_lines:
            end = start + max_lines - 1
            truncated = True

        result: list[tuple[int, str]] = []
        total_chars = 0
        for idx in range(start, end + 1):
            text = lines[idx]
            if max_chars > 0 and total_chars + len(text) > max_chars and result:
                truncated = True
                break
            result.append((idx + 1, text))
            total_chars += len(text) + 1

        return result, truncated


def _infer_block_end(lines: list[str], start: int, *, max_scan: int = 120) -> int:
    """Heuristically find the end line of a definition when enclosing_range is absent."""
    n = len(lines)
    limit = min(n - 1, start + max_scan - 1)
    first_line = lines[start]

    # Check if brace-delimited block starts on or near the definition line.
    brace_depth = 0
    saw_open_brace = False
    for idx in range(start, limit + 1):
        line = lines[idx]
        for ch in line:
            if ch == "{":
                brace_depth += 1
                saw_open_brace = True
            elif ch == "}":
                brace_depth -= 1
        if saw_open_brace and brace_depth <= 0:
            return idx
        # Stop scanning for an opening brace if we hit another top-level line quickly
        if not saw_open_brace and idx >= start + 4:
            break

    # Indentation-based block (Python, YAML, etc.)
    stripped_first = first_line.lstrip()
    if stripped_first.rstrip().endswith(":") or stripped_first.startswith(("def ", "async def ", "class ")):
        base_indent = len(first_line) - len(stripped_first)
        last_body = start
        for idx in range(start + 1, limit + 1):
            line = lines[idx]
            if not line.strip():
                continue
            indent = len(line) - len(line.lstrip())
            if indent <= base_indent:
                break
            last_body = idx
        return last_body

    return start
