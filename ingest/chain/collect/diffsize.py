"""Size of a transition's diff over the files in scope: `diff_loc` counts every line of their git diff text,
`lines_of_changes` their added and deleted lines, `diff_files` the files."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Callable

from ingest.utils.gitmirror import git_env

_HEADER = re.compile(r'diff --git a/.* b/(.*)$')


def diff_size(mirror: Path, a: str, b: str, in_scope: Callable[[str], bool]) -> dict[str, int]:
    size = {'diff_loc': 0, 'lines_of_changes': 0, 'diff_files': 0}
    proc = subprocess.Popen(['git', '-C', str(mirror), 'diff', '--no-ext-diff', '--no-textconv', '--no-color', a, b, '--'],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors='replace', env=git_env())
    counted = False
    for line in proc.stdout:
        header = _HEADER.match(line) if line.startswith('diff --git ') else None
        if header:
            counted = in_scope(header.group(1).rstrip('\n'))
            size['diff_files'] += counted
        if counted:
            size['diff_loc'] += 1
            size['lines_of_changes'] += line[:1] in '+-' and not line.startswith(('+++', '---'))
    if proc.wait():
        raise RuntimeError(f'git diff {a}..{b} failed in {mirror}')
    return size
