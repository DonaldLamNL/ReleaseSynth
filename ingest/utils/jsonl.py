"""JSONL read/write primitives of the storage layer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

# `ensure_ascii=False` leaves these line separators raw, and `str.splitlines()` would split a record on them
_LINE_SEPARATOR_ESCAPES = {
    0x0085: '\\u0085',  # NEL
    0x2028: '\\u2028',  # LINE SEPARATOR
    0x2029: '\\u2029',  # PARAGRAPH SEPARATOR
}


def dumps_line(record: dict[str, Any]) -> str:
    """One JSONL record + newline, with no other line break a reader could split on."""
    return json.dumps(record, ensure_ascii=False).translate(_LINE_SEPARATOR_ESCAPES) + '\n'


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        return
    with path.open(encoding='utf-8') as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)
