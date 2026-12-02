"""Line counts from `git diff --numstat -M A B`: per file, and per change over the files matched to it."""

from __future__ import annotations

import subprocess
from collections import Counter
from pathlib import Path

from ingest.chain.collect.mine import classify_path
from ingest.utils.gitmirror import git_env


def parse_numstat(raw: bytes) -> dict[str, list[int | None]]:
    """`git diff --numstat -z -M` output -> {path at B: [added, deleted]}; a binary file is [None, None]."""
    fields, files, i = raw.decode('utf-8', 'surrogateescape').split('\0'), {}, 0
    while i < len(fields) and fields[i]:
        added, deleted, path = fields[i].split('\t', 2)
        if path == '':   # a rename: the old and the new path follow as fields of their own
            path, i = fields[i + 2], i + 3
        else:
            i += 1
        files[path] = [None if added == '-' else int(added), None if deleted == '-' else int(deleted)]
    return files


def file_lines(mirror: Path, a: str, b: str) -> dict[str, list[int | None]]:
    """{path at B: [added, deleted]} for every file the A..B diff touches."""
    raw = subprocess.run(['git', '-C', str(mirror), 'diff', '--numstat', '-z', '-M', a, b, '--'], capture_output=True, timeout=3600,
                         env=git_env(), check=True).stdout
    return parse_numstat(raw)


def change_lines(assignments: list[dict], lines: dict[str, list[int | None]]) -> list[dict]:
    """The assignments, each with its `lines`: `files`, `added`, `deleted` over its matched files; `code_*` the same
    over its source files (no tests); `shared_files` also assigned to another change; `binary_files` without line
    counts; `code_added_split`, a file's added code lines divided by the number of changes it is assigned to."""
    owners = Counter(path for item in assignments for path in set(item['files']))
    out = []
    for item in assignments:
        size = dict.fromkeys(('files', 'added', 'deleted', 'code_files', 'code_added', 'code_deleted', 'shared_files', 'binary_files'), 0)
        split = 0.0
        for path in item['files']:
            added, deleted = lines.get(path, [None, None])
            size['files'] += 1
            size['shared_files'] += owners[path] > 1
            if added is None:
                size['binary_files'] += 1
                continue
            size['added'] += added
            size['deleted'] += deleted
            if classify_path(path) == 'code':
                size['code_files'] += 1
                size['code_added'] += added
                size['code_deleted'] += deleted
                split += added / owners[path]
        out.append({**item, 'lines': {**size, 'code_added_split': round(split)}})
    return out
