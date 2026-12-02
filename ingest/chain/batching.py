"""Group complete file diffs by directory hierarchy and a line budget."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
import re

DEFAULT_MAX_LINES = 5_000


@dataclass(frozen=True)
class FileDiff:
    path: str
    content: bytes
    lines: int


@dataclass
class _Directory:
    files: list[FileDiff] = field(default_factory=list)
    children: dict[str, _Directory] = field(default_factory=dict)


def _git_path(raw: bytes) -> str:
    """Decode Git's quoted paths, including octal UTF-8 bytes."""
    if raw.startswith(b'"'):
        if not raw.endswith(b'"'):
            raise ValueError('unterminated quoted Git path')
        escapes = {ord(k): v for k, v in zip('abtnvfr\\"', b'\a\b\t\n\v\f\r\\"')}

        def unescape(match):
            value = match.group(1)
            if value[:1] in b'01234567':
                return bytes([int(value, 8)])
            if value[0] not in escapes:
                raise ValueError('invalid escape in Git path')
            return bytes([escapes[value[0]]])
        raw = re.sub(rb'\\([0-7]{1,3}|.)', unescape, raw[1:-1])
    return raw.decode('utf-8', errors='surrogateescape')


def _file_path(block: bytes) -> str:
    header = block.split(b'\n', 1)[0][len(b'diff --git '):]
    old = new = None
    for line in block.split(b'\n')[1:]:
        if line.startswith((b'@@', b'GIT binary patch', b'Binary files ')):
            break
        if line.startswith((b'rename to ', b'copy to ')):
            return _git_path(line.split(b' to ', 1)[1])
        if line.startswith(b'--- '):
            old = _git_path(line[4:].split(b'\t', 1)[0])
        elif line.startswith(b'+++ '):
            new = _git_path(line[4:].split(b'\t', 1)[0])
    path = new if new and new != '/dev/null' else old
    if path:
        return path[2:] if path.startswith(('a/', 'b/')) else path
    # Binary and mode-only changes have no ---/+++ lines; their paths agree.
    for boundary in re.finditer(rb' (?="?b/)', header):
        left, right = header[:boundary.start()], header[boundary.end():]
        try:
            old, new = _git_path(left), _git_path(right)
        except ValueError:
            continue
        if old.removeprefix('a/') == new.removeprefix('b/'):
            return new.removeprefix('b/')
    raise ValueError('cannot determine path from Git diff header')


def parse_diff(content: bytes) -> list[FileDiff]:
    """Keep every file block byte-for-byte, including binary and rename-only diffs."""
    if not content:
        return []
    starts = [match.start() for match in re.finditer(rb'^diff --git ', content, re.MULTILINE)]
    if not starts or starts[0] != 0:
        raise ValueError('expected plain git diff output beginning with diff --git')
    files = []
    seen = set()
    for start, end in zip(starts, starts[1:] + [len(content)]):
        block = content[start:end]
        path = _file_path(block)
        parts = PurePosixPath(path)
        if not path or parts.is_absolute() or '..' in parts.parts or path == '.':
            raise ValueError(f'invalid repository path: {path!r}')
        lines = block.count(b'\n') + int(not block.endswith(b'\n'))
        if path in seen:
            # A type change (file <-> symlink, `T` in --raw) is one deletion block followed by one creation block.
            previous = files[-1]
            if previous.path != path or b'\ndeleted file mode ' not in previous.content or b'\nnew file mode ' not in block:
                raise ValueError(f'duplicate file diff: {path!r}; use an endpoint diff')
            files[-1] = FileDiff(path, previous.content + block, previous.lines + lines)
            continue
        seen.add(path)
        files.append(FileDiff(path, block, lines))
    return files


def batch_files(files: list[FileDiff], max_lines: int = DEFAULT_MAX_LINES) -> list[list[FileDiff]]:
    """Merge child groups bottom-up; split only between complete file diffs."""
    if max_lines < 1:
        raise ValueError('max_lines must be positive')
    root = _Directory()
    for item in files:
        node = root
        for part in PurePosixPath(item.path).parts[:-1]:
            node = node.children.setdefault(part, _Directory())
        node.files.append(item)

    def visit(node):
        groups = [[item] for item in node.files]
        for child in node.children.values():
            groups.extend(visit(child))
        groups.sort(key=lambda group: tuple(PurePosixPath(group[0].path).parts))
        batches, current, size = [], [], 0
        for group in groups:
            lines = sum(item.lines for item in group)
            standalone = lines > max_lines or any(not item.content.endswith(b'\n') for item in group)
            if current and (size + lines > max_lines or standalone):
                batches.append(current)
                current, size = [], 0
            if standalone:
                batches.append(group)
            else:
                current.extend(group)
                size += lines
        if current:
            batches.append(current)
        return batches

    return visit(root)
