#!/usr/bin/env python3
"""Grader of synth tasks, stdlib only: shipped in every task as tests/grader.py and embedded in the synth agent's
check.sh. It cuts the agent's tree into patches, reads test reports, settles the gates and grades a submission."""
from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

# paths that hold tests: the same rule as ingest.chain.collect.mine.classify_path
TEST_DIRS = {'test', 'tests', 'testing', 'spec', '__tests__', 'benchmark', 'benchmarks', 'bench', 'asv_bench'}
TEST_NAME_PATTERNS = ('test_*.py', '*_test.py', '*_test.go', '*_test.rs', '*_test.js', '*_test.ts', '*.spec.js', '*.spec.ts',
                      '*_spec.rb', '*.test.js', '*.test.ts', '*.test.jsx', '*.test.tsx', '*.spec.jsx', '*.spec.tsx')
APP_DIR = Path(os.environ.get('GRADER_APP', '/testbed'))
TESTS_DIR = Path(os.environ.get('GRADER_TESTS', '/tests'))
SOURCE_SUFFIXES = {'.py', '.pyx', '.pxd', '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.mts', '.cts', '.go', '.rs', '.rb', '.php', '.java', '.kt', '.scala',
                   '.c', '.cc', '.cpp', '.cxx', '.h', '.hpp', '.hh', '.cs', '.swift', '.m', '.mm', '.sh', '.bash', '.lua', '.pl', '.r', '.jl', '.ex', '.exs',
                   '.erl', '.hs', '.ml', '.clj', '.dart', '.vue', '.svelte'}
LOGS_DIR = Path(os.environ.get('GRADER_LOGS', '/logs'))
MASK_CAP = 5_000_000   # bytes of mask.patch
# names of restored B files that are run as tests
RUN_NAME_PATTERNS = TEST_NAME_PATTERNS + ('test_*.rb', '*_test.rb', '*test.java', '*tests.java', 'test*.java', '*test.kt', '*tests.kt', 'test*.kt',
                                          '*test.scala', '*spec.scala', '*test.cs', '*tests.cs', '*test.php', '*_test.exs', '*.test.mjs', '*.test.cjs',
                                          '*.spec.mjs', '*.spec.cjs', '*_test.cc', '*_test.cpp', '*_unittest.cc', '*_unittest.cpp', '*.t', 'tests.py',
                                          'test.py', '*tests.swift', '*test.swift', '*_test.dart', '*_spec.lua', '*_spec.js', '*-test.js', '*-spec.js',
                                          '*-test.ts', '*-spec.ts')
RUN_HELPER_DIRS = {'fixtures', '__fixtures__', 'fixture', '__mocks__', 'mocks', 'helpers', '__helpers__', 'support', '__snapshots__', 'testdata', 'data'}   # below __tests__
TEST_MARKERS = re.compile(r'^[-+ ]\s*(?:(?:async\s+)?def test|class Test|func (?:\([^)]*\)\s*)?Test|(?:override\s+)?func test|#\[(?:[\w:]+::)?test\]'
                          r'|@Test\b|@ParameterizedTest\b|\[(?:Test|Fact|Theory|TestMethod|TestCase)\b|TEST(?:_F|_P|_CASE)?\s*\('
                          r'|(?:it|test|describe|context|specify)\s*\(|(?:public\s+)?function test|(?:it|test|describe)\s+["\'])', re.M)
# test-runner configuration a solver must leave alone: the verifier puts it back before it grades
RUNNER_CONFIGS = {'conftest.py', 'pytest.ini', 'tox.ini', 'jest.config.js', 'jest.config.cjs', 'jest.config.mjs', 'jest.config.ts', 'jest.config.json',
                  'vitest.config.js', 'vitest.config.mjs', 'vitest.config.ts', 'vitest.config.mts', 'vitest.workspace.ts', '.mocharc.js', '.mocharc.cjs',
                  '.mocharc.json', '.mocharc.yml', '.mocharc.yaml', 'karma.conf.js', 'phpunit.xml', 'phpunit.xml.dist', '.rspec'}
DOCKER_CALL = re.compile(r'(?:^|[;&|(`{]|\$\(|\b(?:if|then|else|elif|do|while|until|time|exec|xargs|nohup|env)\s)\s*(?:\w+=\S*\s+)*(?:sudo\s+)?'
                         r'docker(?:-compose)?\s+(?:-\S+\s+)*(?:run|exec|build|buildx|compose|create|start|stop|restart|kill|rm|rmi|ps|pull|push|'
                         r'images|image|container|cp|logs|inspect|network|volume|commit|tag|load|save|login|system|info|version|up|down|attach|wait|top|stats|port|'
                         r'export|import|history|diff|events|pause|unpause|rename|update)\b')


def calls_docker(script: str) -> bool:
    """Whether a script runs the docker CLI; comment lines and mentions (`pytest -m "not docker"`) do not count."""
    return any(DOCKER_CALL.search(line) for line in script.splitlines() if not line.lstrip().startswith('#'))


def is_test_path(path: str) -> bool:
    parts = PurePosixPath(path)
    dirs = {part.lower() for part in parts.parts[:-1]}
    return bool(dirs & TEST_DIRS) or any(fnmatch(parts.name.lower(), p) for p in TEST_NAME_PATTERNS)


def git(cwd: Path, *args: str, check: bool = True) -> bytes:
    return subprocess.run(['git', '-C', str(cwd), *args], check=check, capture_output=True, timeout=1800).stdout


# ---------------- the agent's tree -> patches ----------------

def clean_patterns(clean: str) -> list[str]:
    """clean.txt's absolute lines, normalised as synth_clean.py normalises them."""
    lines = (line.strip() for line in clean.splitlines())
    return ['/' + posixpath.normpath(line).lstrip('/') for line in lines if line.startswith('/')]


def clean_regex(pattern: str) -> str:
    """A clean.txt pattern as a regex, as in synth_clean.py: `*` matches any characters but `/`, a `**` component any
    number of components (none too); everything else is literal."""
    out = ''
    for part in (part for part in pattern.split('/') if part):
        out += '(?:/[^/]+)*' if part == '**' else '/' + '[^/]*'.join(re.escape(piece) for piece in part.split('*'))
    return out


def cleaned(path: str, patterns: list[str]) -> bool:
    """Whether clean.txt deletes repository path `path`: a line matches /testbed/<path> or a directory above it."""
    return any(re.fullmatch(clean_regex(p) + '(?:/.*)?', '/testbed/' + path) for p in patterns)


def split_patches(codebase: Path, tests: list[str], clean: str = '') -> tuple[dict[str, bytes], list[str]]:
    """Cut the agent's tree into mask.patch (edits and deletions of B's files), test.patch (the listed new files) and
    solution.patch (the mask reverted, test paths left out); paths clean.txt lists stay out of the mask and the
    solution. Returns (patches, errors)."""
    errors = []
    if not tests:
        errors.append('status.json lists no test file')
    if 'test.sh' not in tests:
        errors.append('status.json must list test.sh, the runner at the repository root')
    for path in tests:
        if not (codebase / path).is_file():
            errors.append(f'listed test file is missing from codebase/: {path}')
        elif subprocess.run(['git', '-C', str(codebase), 'cat-file', '-e', f'HEAD:{path}'], capture_output=True).returncode == 0:
            errors.append(f'listed test file already exists in B, hidden tests must be new files: {path}')
    if errors:
        return {}, errors
    git(codebase, 'add', '-A')
    git(codebase, 'add', '-f', '--', *tests)   # a listed test may sit under a path the repository ignores
    try:
        changed = git(codebase, 'diff', '--cached', '--no-renames', '--name-only', '-z', 'HEAD').decode('utf-8', 'replace').split('\0')
        added = set(git(codebase, 'diff', '--cached', '--no-renames', '--name-only', '--diff-filter=A', '-z', 'HEAD').decode('utf-8', 'replace').split('\0'))
        listed, patterns = set(tests), clean_patterns(clean)
        mask_paths = [p for p in changed if p and p not in listed and not cleaned(p, patterns)]
        unlisted = [p for p in mask_paths if p in added and is_test_path(p)]
        if unlisted:   # it would sit in the solver's tree ungraded, showing expected results
            errors.append(f'new test file(s) not listed in status.json "tests": {", ".join(unlisted[:5])}; list each as a hidden test or remove it')
        solution_paths = [p for p in mask_paths if not is_test_path(p)]
        deleted = set(git(codebase, 'diff', '--cached', '--no-renames', '--name-only', '--diff-filter=D', '-z', 'HEAD').decode('utf-8', 'replace').split('\0'))
        ignored = ignored_paths(codebase, [p for p in solution_paths if p in deleted])
        if ignored:   # a solver's `git add -A` skips ignored files: its re-created file would miss the commit
            errors.append(f'mask.patch deletes {len(ignored)} file(s) that the ignore rules of the masked tree match: {", ".join(ignored[:5])}; '
                          'a solver\'s commit (git add -A) would leave them out. Keep them, or make the mask stop ignoring them')
        patches = {
            'mask.patch': git(codebase, 'diff', '--cached', '--no-renames', '--binary', 'HEAD', '--', *mask_paths) if mask_paths else b'',
            'test.patch': git(codebase, 'diff', '--cached', '--no-renames', '--binary', 'HEAD', '--', *tests),
            'solution.patch': git(codebase, 'diff', '--cached', '--no-renames', '--binary', '-R', 'HEAD', '--', *solution_paths) if solution_paths else b'',
        }
    finally:
        git(codebase, 'reset', '-q')
    if not patches['mask.patch']:
        errors.append('mask.patch is empty: no existing file of B was changed')
    elif len(patches['mask.patch']) > MASK_CAP:
        errors.append(f'mask.patch is {len(patches["mask.patch"])} bytes; the cap is {MASK_CAP}')
    return patches, errors


def ignored_paths(codebase: Path, paths: list[str]) -> list[str]:
    """The paths the working tree's ignore rules match, tracked or not."""
    if not paths:
        return []
    run = subprocess.run(['git', '-C', str(codebase), 'check-ignore', '--no-index', '-z', '--stdin'], input='\0'.join(paths).encode() + b'\0',
                         capture_output=True)
    return sorted(p for p in run.stdout.decode('utf-8', 'replace').split('\0') if p) if run.returncode == 0 else []


def file_blocks(text: str) -> list[str]:
    """A unified diff's per-file blocks, each starting at `diff --git`; text before the first block is dropped."""
    blocks, current = [], []
    for line in text.splitlines(keepends=True):
        if line.startswith('diff --git '):
            if current:
                blocks.append(''.join(current))
            current = [line]
        elif current:
            current.append(line)
    if current:
        blocks.append(''.join(current))
    return blocks


def _unquote(text: str) -> str:
    """A path as git prints it: "..." with C escapes (octal bytes for non-ASCII) when it needs quoting, else as is."""
    if len(text) >= 2 and text[0] == text[-1] == '"':
        raw = text[1:-1].encode('latin-1', 'backslashreplace').decode('unicode_escape')
        return raw.encode('latin-1', 'replace').decode('utf-8', 'replace')
    return text


def block_path(block: str) -> str | None:
    """The (new) path of a file block's `diff --git` header. Without renames both sides name one path, so the header is
    split in its middle, which handles quoted paths and paths holding ' b/'; `git diff -R` prints `b/... a/...`."""
    first = block.split('\n', 1)[0]
    if not first.startswith('diff --git '):
        return None
    rest = first[len('diff --git '):]
    if len(rest) % 2:
        n = len(rest) // 2
        old, new = _unquote(rest[:n]), _unquote(rest[n + 1:])
        if rest[n] == ' ' and {old[:2], new[:2]} == {'a/', 'b/'} and old[2:] == new[2:]:
            return new[2:]
    m = re.match(r'^"?([ab])/(.*?)"? "?([ab])/(.*?)"?$', rest)   # a rename: the two sides differ
    return _unquote(f'"{m.group(4)}"') if m and m.group(1) != m.group(3) else None


def reverse_block(block: str) -> str:
    """The per-file diff that undoes `block`, as forward text (what `git apply -R` would apply). Raises ValueError for
    a rename or a binary hunk without data."""
    lines = block.splitlines(keepends=True)
    if not lines or not lines[0].startswith('diff --git '):
        raise ValueError('not a file block')
    out: list[str] = [lines[0]]
    i, path = 1, block_path(block)
    minus = plus = None
    while i < len(lines) and not lines[i].startswith(('@@ ', 'GIT binary patch', 'Binary files ')):
        line = lines[i]
        if line.startswith('deleted file mode '):
            out.append(line.replace('deleted file mode', 'new file mode', 1))
        elif line.startswith('new file mode '):
            out.append(line.replace('new file mode', 'deleted file mode', 1))
        elif line.startswith('old mode '):
            new_mode = lines[i + 1] if i + 1 < len(lines) and lines[i + 1].startswith('new mode ') else None
            if new_mode is None:
                raise ValueError('old mode without new mode')
            out.append(new_mode.replace('new mode', 'old mode', 1))
            out.append(line.replace('old mode', 'new mode', 1))
            i += 1
        elif line.startswith('index '):
            m = re.match(r'^index ([0-9a-f]+)\.\.([0-9a-f]+)(.*)$', line.rstrip('\n'))
            if not m:
                raise ValueError(f'unreadable index line: {line.strip()}')
            out.append(f'index {m.group(2)}..{m.group(1)}{m.group(3)}\n')
        elif line.startswith('--- '):
            minus = line
        elif line.startswith('+++ '):
            plus = line
        elif line.startswith(('similarity index', 'rename from', 'rename to', 'copy from', 'copy to')):
            raise ValueError('renames cannot be reversed here')
        else:
            out.append(line)
        i += 1
    if minus is not None or plus is not None:
        old_side = minus.rstrip('\n')[4:] if minus else None
        new_side = plus.rstrip('\n')[4:] if plus else None
        out.append('--- ' + ('/dev/null' if new_side == '/dev/null' else f'a/{path}') + '\n')
        out.append('+++ ' + ('/dev/null' if old_side == '/dev/null' else f'b/{path}') + '\n')
    if i < len(lines) and lines[i].startswith('Binary files '):
        raise ValueError('binary hunk without data')
    if i < len(lines) and lines[i].startswith('GIT binary patch'):
        out.append(lines[i])
        rest = lines[i + 1:]
        sections, current = [], []
        for line in rest:
            if line.strip() == '' and current:
                sections.append(current)
                current = []
            elif line.strip() != '':
                current.append(line)
        if current:
            sections.append(current)
        if len(sections) != 2:
            raise ValueError(f'binary hunk with {len(sections)} section(s), two expected')
        out += sections[1] + ['\n'] + sections[0] + ['\n']
        return ''.join(out)
    while i < len(lines):
        line = lines[i]
        if line.startswith('@@ '):
            m = re.match(r'^@@ -(\d+(?:,\d+)?) \+(\d+(?:,\d+)?) @@(.*)$', line.rstrip('\n'))
            if not m:
                raise ValueError(f'unreadable hunk header: {line.strip()}')
            out.append(f'@@ -{m.group(2)} +{m.group(1)} @@{m.group(3)}\n')
        elif line.startswith('+'):
            out.append('-' + line[1:])
        elif line.startswith('-'):
            out.append('+' + line[1:])
        else:
            out.append(line)   # context, or a `\ No newline at end of file` marker
        i += 1
    return ''.join(out)


def restore_tests_patch(mask_patch: str) -> tuple[str, list[str], dict[str, str]]:
    """From mask.patch: the forward patch that puts the test paths the mask edited or deleted back to their B content,
    the paths it restores, and {path: reason} for those it cannot restore. Test paths the mask adds are left alone."""
    restored, skipped, blocks = [], {}, []
    for block in file_blocks(mask_patch):
        path = block_path(block)
        if path is None or not is_test_path(path):
            continue
        header = block.split('@@ ', 1)[0]
        if re.search(r'^new file mode ', header, re.M):
            continue
        try:
            blocks.append(reverse_block(block))
            restored.append(path)
        except ValueError as error:
            skipped[path] = str(error)
    return ''.join(blocks), restored, skipped


def patch_paths(text: str) -> list[str]:
    """The file paths a unified diff touches, in order of appearance."""
    seen: dict[str, None] = {}
    for line in text.splitlines():
        path = block_path(line) if line.startswith('diff --git ') else None
        if path:
            seen.setdefault(path, None)
    return list(seen)


# ---------------- reports ----------------

def _status(raw: str) -> str:
    raw = (raw or '').lower()
    if 'pass' in raw or raw in ('ok', 'success'):
        return 'passed'
    if 'fail' in raw or 'error' in raw or raw == 'broken':
        return 'failed'
    return 'skipped'


def report_format(path: Path) -> str | None:
    try:
        head = path.read_bytes()[:64].lstrip()
    except OSError:
        return None
    return 'junit' if head.startswith(b'<') else 'ctrf' if head[:1] in (b'{', b'[') else None


RANK = {'passed': 0, 'skipped': 1, 'failed': 2}   # an id reported more than once keeps its worst status


def worst(statuses: dict[str, str], node: str, status: str) -> None:
    if node not in statuses or RANK[status] > RANK[statuses[node]]:
        statuses[node] = status


def parse_report(path: Path) -> dict[str, str] | None:
    """{test id: passed|failed|skipped} from a JUnit XML or CTRF JSON file (error counts as failed; an id listed twice
    keeps its worst status); None when the file is missing or unreadable."""
    fmt = report_format(path)
    out: dict[str, str] = {}
    try:
        if fmt == 'junit':
            root = ET.parse(path).getroot()
            for case in root.iter('testcase'):
                name, cls = case.get('name') or '', case.get('classname') or ''
                node = f'{cls}::{name}' if cls else name
                if case.find('failure') is not None or case.find('error') is not None:
                    worst(out, node, 'failed')
                elif case.find('skipped') is not None:
                    worst(out, node, 'skipped')
                else:
                    worst(out, node, 'passed')
            return out
        if fmt == 'ctrf':
            data = json.loads(path.read_text(encoding='utf-8', errors='replace'))
            tests = (data.get('results') or {}).get('tests') if isinstance(data, dict) else None
            if tests is None:
                return None
            for t in tests:
                if isinstance(t, dict):
                    worst(out, f'{t.get("suite")}::{t.get("name")}' if t.get('suite') else str(t.get('name')), _status(str(t.get('status'))))
            return out
    except (ET.ParseError, ValueError, OSError):
        return None
    return None


# ---------------- acceptance ----------------

def _tail(path: Path, n: int = 400) -> str:
    try:
        return ' '.join(path.read_bytes()[-n:].decode('utf-8', 'replace').split())
    except OSError:
        return ''


def read_steps(out: Path) -> dict[str, tuple[str, str]]:
    """steps.txt as {step: (status, note)}; a later line of a step overrides an earlier one."""
    steps: dict[str, tuple[str, str]] = {}
    for line in (out / 'steps.txt').read_text(encoding='utf-8', errors='replace').splitlines() if (out / 'steps.txt').is_file() else []:
        parts = line.split(' ', 2)
        if len(parts) >= 2:
            steps[parts[0]] = (parts[1], parts[2] if len(parts) > 2 else '')
    return steps


def instruction_leaks(mask_patch: str, instruction: str) -> list[str]:
    """Removed lines of the mask (LEAK_MIN characters or more, whitespace collapsed) the instruction quotes verbatim."""
    text = ' '.join(instruction.split())
    found = set()
    for line in mask_patch.splitlines():
        if line.startswith('-') and not line.startswith('---'):
            body = ' '.join(line[1:].split())
            if len(body) >= LEAK_MIN and body in text:
                found.add(body)
    return sorted(found)


def _read_text(path: Path) -> str:
    return path.read_text(encoding='utf-8', errors='replace') if path.is_file() else ''


def restored_outcomes(out: Path, f2p_b: set[str], p2p_b: set[str]) -> dict[str, dict]:
    """Per restored test file the gate ran (r2b.N masked, r3b.N with the solution): how many of its ids are graded
    fail-to-pass, pass-to-pass, failed or skipped with the solution, and the outcome (`graded`, or why no id is)."""
    outcomes: dict[str, dict] = {}
    for slot, path in _restored_runs(out):
        masked, solved = parse_report(out / slot), parse_report(out / slot.replace('r2b', 'r3b', 1))
        ids = set(solved or {}) | set(masked or {})
        entry = {'f2p': len(ids & f2p_b), 'p2p': len(ids & p2p_b), 'dropped': sum(1 for s in (solved or {}).values() if s == 'failed'),
                 'skipped': sum(1 for s in (solved or {}).values() if s == 'skipped')}
        if entry['f2p'] or entry['p2p']:
            entry['outcome'] = 'graded'
        elif solved is None:
            entry['outcome'] = 'no report with the solution'
        elif not solved:
            entry['outcome'] = 'no test with the solution'
        elif entry['dropped'] == len(solved):
            entry['outcome'] = 'fails with the solution'
        elif entry['skipped'] == len(solved):
            entry['outcome'] = 'skipped with the solution'
        else:
            entry['outcome'] = 'not graded'
        outcomes[path] = entry
    return outcomes


def coverage_errors(coverage, f2p: set[str], graded: set[str]) -> list[str]:
    """status.json "coverage": every behaviour that cites tests cites at least one fail-to-pass id, and every cited id
    is graded; a behaviour without tests needs the reason it is left untested."""
    if not isinstance(coverage, list) or not coverage:
        return ['status.json "coverage" lists no behaviour']
    errors = []
    for entry in coverage:
        if not isinstance(entry, dict):
            errors.append('every "coverage" entry is {"behaviour", "tests", "reason"}')
            continue
        name = ' '.join(str(entry.get('behaviour') or '?').split())[:80]
        tests = [t for t in entry.get('tests') or [] if isinstance(t, str) and t]
        if not tests:
            if not str(entry.get('reason') or '').strip():
                errors.append(f'behaviour "{name}" cites no test and gives no reason')
            continue
        unknown = [t for t in tests if t not in graded]
        if unknown:
            errors.append(f'behaviour "{name}" cites id(s) that are not graded: {", ".join(unknown[:3])}')
        elif not any(t in f2p for t in tests):
            errors.append(f'behaviour "{name}" cites no fail-to-pass id: its tests pass without the feature')
    return errors


def settle(workspace: Path, out: Path, min_tests: int) -> tuple[dict[str, str], list[str], dict]:
    """The verdicts of gates G1-G5 for one replay, from steps.txt and the run reports in `out`: (gates, errors, ids).
    Runs: r1 and r4 are B's surviving tests on the masked tree and with the solution, r2 and r3 the hidden tests,
    r2b.N and r3b.N each restored test file. Fail-to-pass ids pass with the solution and never on the masked tree;
    pass-to-pass ids pass in both; ids that fail or are skipped with the solution are not graded."""
    steps = read_steps(out)
    gates: dict[str, str] = {}
    errors: list[str] = []
    ids: dict = {'p2p': [], 'f2p': [], 'hidden': [], 'format': None, 'p2p_dropped': 0, 'p2p_new': 0, 'f2p_b': [], 'p2p_b': [], 'b_dropped': 0,
                 'b_unrun': [], 'b_files_run': 0, 'restored_files': {}, 'restored_graded': [], 'p2p_files': [],
                 'rebuild': steps.get('G2.build', ('SKIP', ''))[0].lower()}
    unreached = ('FAIL', steps['TIMEOUT'][1] if 'TIMEOUT' in steps else 'the replay did not reach this step')

    def fail(gate: str, reason: str):
        gates[gate] = 'fail'
        errors.append(f'{gate}: {reason}')
        return gates, errors, ids

    # G1 environment
    status, reason = steps.get('G1.setup', unreached)
    if status != 'PASS':
        return fail('G1', reason)
    status, reason = steps.get('G1.clean', ('SKIP', ''))
    if status == 'FAIL':
        return fail('G1', reason)
    gates['G1'] = 'pass'
    # G2 mask
    for step in ('G2.mask', 'G2.build', 'G2.tests'):
        status, reason = steps.get(step, ('SKIP', '') if step == 'G2.build' else unreached)
        if status == 'FAIL' or (step != 'G2.build' and status != 'PASS'):
            return fail('G2', reason)
    r1 = steps.get('r1', unreached)
    base = {} if r1[0] == 'SKIP' else parse_report(out / 'r1')
    if r1[0] not in ('SKIP', 'EXIT'):
        return fail('G2', r1[1])
    if base is None:
        return fail('G2', f'test.sh base wrote no readable report to $TEST_REPORT (exit {r1[1]}); {_tail(out / "r1.log")}')
    if r1[0] == 'EXIT' and not base:
        return fail('G2', f'test.sh base ran no test (exit {r1[1]}); {_tail(out / "r1.log")}')
    if r1[0] == 'EXIT' and r1[1] != '0':
        return fail('G2', f'test.sh base exited {r1[1]} on the masked tree; {_tail(out / "r1.log")}')
    broken = sorted(n for n, s in base.items() if s == 'failed')
    if broken:
        return fail('G2', f'existing tests fail on the masked tree (a test of the feature left unmasked, or a broken mask): {", ".join(broken[:5])}')
    ids['p2p_files'] = [line for line in _read_text(out / 'p2p_run.txt').splitlines() if line]
    gates['G2'] = 'pass'
    # G3 leak: the environment, then the instruction
    verdict, reason, ids['env_scan'] = leak_verdict(workspace, out, steps.get('G3.scan', ('SKIP', 'the replay did not reach the leak scan')))
    if verdict == 'fail':
        return fail('G3', reason)
    quoted = instruction_leaks(_read_text(workspace / 'mask.patch'), _read_text(workspace / 'instruction.md'))
    if quoted:
        return fail('G3', f'instruction.md quotes {len(quoted)} removed code line(s), e.g. {quoted[0][:80]!r}')
    gates['G3'] = verdict
    # G4 the masked tree
    status, reason = steps.get('G4.restore', ('SKIP', ''))
    if status == 'FAIL':
        return fail('G4', reason)
    r2 = steps.get('r2', unreached)
    if r2[0] != 'EXIT':
        return fail('G4', r2[1])
    masked = parse_report(out / 'r2')
    if masked is None:
        return fail('G4', f'test.sh new wrote no readable report on the masked tree (exit {r2[1]}); {_tail(out / "r2.log")}')
    if not masked and r2[1] == '0':
        return fail('G4', f'test.sh new ran no test on the masked tree and exited 0; {_tail(out / "r2.log")}')
    masked_b, solved_b, runs = _restored_reports(out, 'r2b'), _restored_reports(out, 'r3b'), _restored_runs(out)
    solved = parse_report(out / 'r3') or {}
    after = parse_report(out / 'r4') or {}
    of_b = set(base) | set(after) | set(masked_b) | set(solved_b)
    shared = sorted(set(solved) & of_b)   # r3, not r2: failed masked builds put ids like Go's pkg::TestMain in r2b too
    if shared:   # `test.sh new` must report only hidden ids
        return fail('G4', f'test.sh new reports {len(shared)} id(s) that B\'s tests have: {", ".join(shared[:5])}; it must run only the hidden tests, '
                          'and their ids and names must be new')
    gates['G4'] = 'pass'
    # G5 the solution
    for step in ('G5.solution', 'G5.build'):
        status, reason = steps.get(step, ('SKIP', ''))
        if status == 'FAIL':
            return fail('G5', reason)
    if 'TIMEOUT' in steps:   # killed before the end: unfinished runs would look like ids not to grade
        return fail('G5', steps['TIMEOUT'][1])
    r3 = steps.get('r3', unreached)
    if r3[0] != 'EXIT':
        return fail('G5', r3[1])
    if parse_report(out / 'r3') is None:
        return fail('G5', f'test.sh new wrote no readable report with the reference solution (exit {r3[1]}); {_tail(out / "r3.log")}')
    if not solved:
        return fail('G5', f'test.sh new ran no test with the reference solution (exit {r3[1]}); {_tail(out / "r3.log")}')
    still = sorted(n for n, s in solved.items() if s == 'failed')
    if still:
        return fail('G5', f'hidden tests fail with the reference solution: {", ".join(still[:5])}')
    if r3[1] != '0':
        return fail('G5', f'test.sh new exited {r3[1]} with the reference solution although no test failed; {_tail(out / "r3.log")}')
    passed_masked = {n for report in (base, masked) for n, s in report.items() if s == 'passed'} | _restored_passed(out, 'r2b')
    passed = {n for n, s in solved.items() if s == 'passed'}
    hidden_f2p = sorted(n for n in passed if n not in passed_masked)
    guards = sorted(n for n in passed if masked.get(n) == 'passed')
    kept = sorted(n for n, s in base.items() if s == 'passed' and after.get(n) == 'passed')
    passed_b = {n for n, s in solved_b.items() if s == 'passed'}
    ids['f2p_b'] = sorted(n for n in passed_b if n not in passed_masked and n not in passed)
    ids['p2p_b'] = sorted(n for n in passed_b if masked_b.get(n) == 'passed' and n not in passed and n not in base)
    ids['b_dropped'] = sum(1 for s in solved_b.values() if s == 'failed')
    ids['b_files_run'] = len(runs)
    ids['restored_files'] = restored_outcomes(out, set(ids['f2p_b']), set(ids['p2p_b']))
    ids['restored_graded'] = [path for path, entry in ids['restored_files'].items() if entry['outcome'] == 'graded']
    ids['b_unrun'] = [path for path, entry in ids['restored_files'].items() if entry['outcome'].startswith('no ')]
    ids['f2p'] = sorted(set(hidden_f2p) | set(ids['f2p_b']))
    ids['p2p'] = kept + guards + ids['p2p_b']
    ids['hidden'] = sorted(set(hidden_f2p) | set(guards))
    ids['p2p_dropped'] = sum(1 for s in base.values() if s == 'passed') - len(kept)
    ids['p2p_new'] = len(guards)
    ids['format'] = report_format(out / 'r3')
    if len(ids['f2p']) < min_tests:
        return fail('G5', f'{len(ids["f2p"])} fail-to-pass test id(s), hidden and restored together; this task needs at least {min_tests}')
    try:
        coverage = json.loads(_read_text(workspace / 'status.json') or '{}').get('coverage')
    except (ValueError, AttributeError):
        coverage = None
    problems = coverage_errors(coverage, set(ids['f2p']), set(ids['f2p']) | set(ids['p2p']))
    if problems:
        return fail('G5', '; '.join(problems[:3]) + ('; ...' if len(problems) > 3 else ''))
    r4 = steps.get('r4', unreached)   # when r1 ran B's surviving tests, r4 must rerun them with the solution
    if r1[0] == 'EXIT' and r4[0] != 'EXIT':
        return fail('G5', r4[1])
    if r1[0] == 'EXIT' and parse_report(out / 'r4') is None:
        return fail('G5', f'test.sh base wrote no readable report with the reference solution (exit {r4[1]}); {_tail(out / "r4.log")}')
    gates['G5'] = 'pass'
    return gates, errors, ids


# ---------------- G3: the change's code elsewhere in the environment ----------------
# A file is a finding by the characters of the change's code it holds in stretches of consecutive lines. Lines that A
# already had, or that the mask adds back, weigh nothing and only extend a stretch.

LEAK_MIN = 40        # characters of the change's code a one-line stretch needs to count
LEAK_RUN = 1000      # characters of one masked file's code in one stretch: a finding
LEAK_SHARE = 0.3     # so is this share of a masked file's code across stretches ...
LEAK_SHARE_MIN = 100 # ... when it is at least this many characters
LEAK_WHOLE = 64      # bytes: smaller files are not checked for identical copies
LEAK_WHOLE_CODE = 100  # characters of the change's code a masked file needs for its identical copy to be a finding
# vendored, generated or bundled files are compared as whole files only: their lines also live in the packages they
# came from
_NOT_OWN = re.compile(r'(^|/)(third[_-]?party|3rd[_-]?party|vendor|vendored|_vendor|external|externals|external[_-]deps|extern|deps|'
                      r'subprojects|node_modules|bower_components|dist|build|out|generated|__generated__)(/|$)'
                      r'|(_pb2(_grpc)?\.py|\.pb\.(go|cc|h)|_pb\.(js|ts)|_rc\.py|\.min\.js|\.bundle\.js)$', re.I)
# test data the mask touches is not the solution: no answers
_TEST_DATA = re.compile(r'(^|/)(testdata|test_data|test-data|fixtures|__fixtures__|__snapshots__)(/|$)', re.I)
# style sheets repeat one another: judged by identical copies and long stretches, not by share
STYLE_SUFFIXES = ('.css', '.scss', '.sass', '.less', '.styl')


def code_chars(line: str) -> int:
    """The characters of a whitespace-collapsed line that count toward a finding: all but the spaces."""
    return len(line) - line.count(' ')


def mask_blocks(mask_patch: str) -> list[tuple[str, list[str], set[str]]]:
    """(path, removed lines in order, added lines) per file of a patch; whitespace collapsed, blank lines left out."""
    blocks: list[tuple[str, list[str], set[str]]] = []
    hunk = False
    for line in mask_patch.splitlines():
        if line.startswith('diff --git '):
            blocks.append((block_path(line) or '', [], set()))
            hunk = False
        elif line.startswith('@@'):
            hunk = True
        elif hunk and blocks and line[:1] in ('-', '+'):
            text = ' '.join(line[1:].split())
            if text and line[0] == '-':
                blocks[-1][1].append(text)
            elif text:
                blocks[-1][2].add(text)
    return blocks


def bundles(blocks: list[tuple[str, list[str], set[str]]]) -> set[str]:
    """Masked files built from smaller masked files (a committed bundle such as chai.js): at least three of their long
    removed lines, and at least half of the smaller files' long removed lines, come from those files."""
    files = sorted(((path, {l for l in removed if len(l) >= LEAK_MIN} - added) for path, removed, added in blocks),
                   key=lambda item: (len(item[1]), item[0]))
    sources: set[str] = set()
    found: set[str] = set()
    for path, lines in files:   # smallest first: the source files come before the bundle built from them
        shared = len(lines & sources)
        if shared >= 3 and shared * 2 >= len(sources):
            found.add(path)
        else:
            sources |= lines
    return found


def answer_files(mask_patch: str, git_dir: Path | None = None, from_sha: str = '', to_ref: str = '') -> dict:
    """G3's answers per masked file (tests and test data left out): the removed lines with their weights (`code_chars`;
    0 for a line A had anywhere or the mask adds back) and, with `to_ref`, sha256 and size of B's file for the
    whole-file check, the only check for `_NOT_OWN` files and bundles. `git_dir` holds A's and B's commits."""
    import hashlib
    import tarfile
    blocks = [block for block in mask_blocks(mask_patch) if block[0] and not is_test_path(block[0]) and not _TEST_DATA.search(block[0])]
    own = [block for block in blocks if not _NOT_OWN.search(block[0])]
    whole_only = bundles(own) | {block[0] for block in blocks if _NOT_OWN.search(block[0])}
    wanted = {line for path, removed, _ in blocks if path not in whole_only for line in removed}
    in_a: set[str] = set()
    if wanted and git_dir and from_sha:
        env = {**os.environ, 'GIT_LFS_SKIP_SMUDGE': '1'}
        proc = subprocess.Popen(['git', '-C', str(git_dir), '-c', 'filter.lfs.process=', '-c', 'filter.lfs.smudge=cat', '-c', 'filter.lfs.required=false',
                                 'archive', '--format=tar', from_sha], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        with tarfile.open(fileobj=proc.stdout, mode='r|') as tar:
            for member in tar:
                if member.isfile() and member.size <= 64 * 1024 * 1024:
                    data = tar.extractfile(member).read()
                    if b'\0' in data[:8192]:
                        continue
                    for raw in data.decode('utf-8', 'replace').splitlines():
                        text = ' '.join(raw.split())
                        if text in wanted:
                            in_a.add(text)
        if proc.wait():
            raise RuntimeError(f'git archive {from_sha} failed in {git_dir}')
    files = []
    for path, removed, added in blocks:
        lines = [] if path in whole_only else removed
        entry: dict = {'path': path, 'lines': lines, 'weights': [0 if l in in_a or l in added else code_chars(l) for l in lines]}
        if path in whole_only:   # its code still counts: an identical copy of it is a finding
            entry['code'] = sum(code_chars(l) for l in removed if l not in added)
        if git_dir and to_ref:
            blob = subprocess.run(['git', '-C', str(git_dir), 'cat-file', 'blob', f'{to_ref}:{path}'], capture_output=True)
            if blob.returncode == 0 and len(blob.stdout) >= LEAK_WHOLE:
                entry.update(sha256=hashlib.sha256(blob.stdout).hexdigest(), size=len(blob.stdout))
        if entry['lines'] or entry.get('sha256'):
            files.append(entry)
    return {'files': files, 'lines': sum(len(f['lines']) for f in files), 'chars': sum(sum(f['weights']) for f in files),
            'identical': sum(1 for f in files if f.get('sha256'))}


def _same_repo(url: str, repo: str) -> bool:
    """Whether a git remote URL names `repo` (owner/name): https, ssh or scp form, with or without .git."""
    url = url.strip().lower().rstrip('/')
    url = url[:-4] if url.endswith('.git') else url
    return bool(repo) and re.split(r'[:/]', url)[-2:] == repo.lower().split('/')[-2:]


BROAD_PATHS = {'/', '/testbed', '/usr', '/usr/lib', '/usr/local', '/usr/local/lib', '/usr/share', '/opt', '/opt/venv', '/opt/conda', '/root', '/home',
               '/tmp', '/var', '/srv', '/app', '/workspace'}


def broad_path(path: str) -> bool:
    """An env_leaks path too wide to answer a finding: the root, a top-level or system directory, a package tree."""
    p = '/' + path.strip().strip('/')
    return p.count('/') <= 1 or p in BROAD_PATHS or p.rsplit('/', 1)[-1] in ('site-packages', 'dist-packages', 'node_modules')


def _explained(path: str, kept: list[str]) -> bool:
    return any(path == k or path.startswith(k.rstrip('/') + '/') or path.startswith(k + '!') for k in kept)


def leak_verdict(workspace: Path, out: Path, step: tuple[str, str]) -> tuple[str, str | None, dict]:
    """G3's (verdict, error, record) from answers.json and the gate's leaks.json. A finding is an identical copy of a
    masked file, a file holding enough of one's code (LEAK_RUN, LEAK_SHARE), or another clone of the project. Each
    needs an answer: gone, or (identical copies excepted) a status.json "env_leaks" entry with a reason. 'skip'
    without answers; 'fail' when the scan cannot look."""
    status, note = step
    if not (out / 'answers.json').is_file():
        return 'skip', None, {'skipped': note or 'no answers'}
    try:
        answers = json.loads((out / 'answers.json').read_text(encoding='utf-8'))
    except ValueError:
        answers = {'error': 'answers.json is not JSON'}
    files = answers.get('files') or []
    totals = [f['code'] if 'code' in f else sum(f.get('weights') or []) for f in files]   # a whole-file-only answer counts its own code
    record: dict = {'files': len(files), 'lines': answers.get('lines', 0), 'chars': answers.get('chars', 0), 'identical_checked': answers.get('identical', 0)}
    if answers.get('error'):
        return 'fail', f'G3 could not list the code your mask removes: {answers["error"]}', {**record, 'error': answers['error']}
    if not any(totals) and not any(f.get('sha256') for f in files):
        return 'fail', ('G3 has nothing to look for: every line your mask removes is in a test, already in A, or added back by the mask. '
                        'The mask has to remove the code the change added.'), record
    if status != 'DONE' or not (out / 'leaks.json').is_file():
        return 'fail', f'G3\'s scan did not run: {note or "no leaks.json"}', record
    scan = json.loads((out / 'leaks.json').read_text(encoding='utf-8'))
    try:
        listed = json.loads((workspace / 'status.json').read_text(encoding='utf-8')).get('env_leaks') or []
    except (OSError, ValueError, AttributeError):
        listed = []
    answered = [str(e.get('path')) for e in listed if isinstance(e, dict) and e.get('path') and str(e.get('reason') or '').strip()]
    kept = [k for k in answered if not broad_path(k)]   # an answer names a finding's own path, never a whole tree
    too_broad = [k for k in answered if broad_path(k)]
    copies = []
    for path, hit in scan.get('hits', {}).items():
        exact = sorted(int(i) for i in hit.get('exact') or [] if int(i) < len(files))
        runs = {int(i): v for i, v in (hit.get('runs') or {}).items() if int(i) < len(files)}
        exact = [i for i in exact if totals[i] >= LEAK_WHOLE_CODE]   # hardly any of the change's code: no finding
        style = lambda i: files[i]['path'].lower().endswith(STYLE_SUFFIXES) or path.split('!')[-1].lower().endswith(STYLE_SUFFIXES)
        strong = [i for i, (run, chars) in runs.items()
                  if run >= LEAK_RUN or (not style(i) and chars >= LEAK_SHARE_MIN and chars >= LEAK_SHARE * totals[i])]
        if not exact and not strong:
            continue
        i = exact[0] if exact else max(strong, key=lambda k: (runs[k][1], runs[k][0], -k))
        run, chars = runs.get(i, (0, 0))
        copies.append({'path': path, 'from': files[i]['path'], 'identical': bool(exact), 'run': run, 'chars': chars, 'of': totals[i],
                       'kept': _explained(path, kept)})
    copies.sort(key=lambda c: (not c['identical'], -c['chars'], c['path']))
    repo = (out / 'repo.txt').read_text(encoding='utf-8').strip() if (out / 'repo.txt').is_file() else ''
    clones = [r['path'] for r in scan.get('repos') or [] if any(_same_repo(u, repo) for u in r.get('urls') or [])]
    record.update({'complete': scan.get('complete'), 'seconds': scan.get('seconds'), 'files_read': (scan.get('stats') or {}).get('files_read'),
                   'clones': [{'path': p, 'kept': _explained(p, kept)} for p in clones], 'copies': copies[:50], 'copies_total': len(copies)})
    if scan.get('error'):
        return 'fail', f'G3\'s scan failed: {scan["error"]}', record
    open_identical = [c for c in copies if c['identical']]
    open_copies = [c for c in copies if not c['identical'] and not c['kept']]
    open_clones = [p for p in clones if not _explained(p, kept)]
    if not open_identical and not open_copies and not open_clones:
        if not scan.get('complete'):
            return 'fail', 'G3\'s scan hit its time cap before it read the whole environment; nothing it read is a copy, but the rest is unread.', record
        return 'pass', None, record
    found_text = []
    if open_identical:
        found_text.append(f'{len(open_identical)} byte-identical copy(ies) of files your mask changes: '
                          + '; '.join(f'{c["path"]} (= {c["from"]})' for c in open_identical[:5]) + ('; ...' if len(open_identical) > 5 else '')
                          + '. Each one must go: list it in clean.txt, or change it in the mask when it is a file of the repository; env_leaks does not excuse an identical copy')
    if open_copies:
        found_text.append(f'{len(open_copies)} file(s) holding the code your mask removes: '
                          + '; '.join(f'{c["path"]} ({c["chars"]} of the {c["of"]} code characters of {c["from"]}, {c["run"]} in one stretch)' for c in open_copies[:5])
                          + ('; ...' if len(open_copies) > 5 else ''))
    if open_clones:
        found_text.append(f'{len(open_clones)} other git repository(ies) whose remote is {repo}: ' + ', '.join(open_clones[:5]))
    if too_broad:
        found_text.append(f'env_leaks path(s) {", ".join(too_broad[:3])} are too wide to answer anything: name each finding\'s own path')
    return 'fail', ('G3 found, elsewhere in the environment, ' + '. '.join(found_text) + '. These are findings, not verdicts: judge each one '
                    'and answer it. A copy of the change\'s code a solver could use (the project\'s own package or cache at a version newer than A, '
                    'another checkout or clone holding B, build output the repository commits) is a leak: add it to clean.txt (absolute path; files '
                    'of the repository as /testbed/...), or change the mask when it is a source or doc file of the repository. Anything else (a '
                    'library the project ported the code from, a dependency a bundle includes, a clone pinned at an old version) is not: list it '
                    'in status.json "env_leaks" as {"path": ..., "reason": ...}.'), record


def _restored_runs(out: Path) -> list[tuple[str, str]]:
    """(slot, path) of the gate's r2b runs, one per restored test file (restored_runs.txt)."""
    path = out / 'restored_runs.txt'
    runs = []
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines() if path.is_file() else []:
        slot, _, file = line.partition(' ')
        if slot.startswith('r2b') and file:
            runs.append((slot, file))
    return runs


def _restored_reports(out: Path, prefix: str) -> dict[str, str]:
    """The union of the reports of `prefix` and `prefix.N`; an id several files report keeps its worst status."""
    merged: dict[str, str] = {}
    for report in sorted(out.glob(f'{prefix}*')):
        if report.suffix == '.log' or not report.is_file():
            continue
        for node, status in (parse_report(report) or {}).items():
            worst(merged, node, status)
    return merged


def _restored_passed(out: Path, prefix: str) -> set[str]:
    """Ids that passed in any report of `prefix` / `prefix.N`: one pass on the masked tree rules out fail-to-pass."""
    passed: set[str] = set()
    for report in sorted(out.glob(f'{prefix}*')):
        if report.suffix != '.log' and report.is_file():
            passed |= {node for node, status in (parse_report(report) or {}).items() if status == 'passed'}
    return passed


# ---------------- the verifier, inside the task image ----------------

def task_config(*, p2p_files, restored_graded, f2p, p2p, hidden, f2p_b, p2p_b, restored, solution_patch: str, report_format) -> dict:
    """tests/config.json, the verifier's input: the files `test.sh base` runs (B's surviving tests and the graded
    restored test files), the graded ids, and the reference solution's paths."""
    return {'base_commit': 'HEAD', 'p2p_files': list(dict.fromkeys([*p2p_files, *restored_graded])), 'p2p_node_ids': list(p2p),
            'f2p_node_ids': list(f2p), 'hidden_node_ids': list(hidden), 'restored_files': list(restored),
            'f2p_b_node_ids': list(f2p_b), 'p2p_b_node_ids': list(p2p_b), 'solution_paths': patch_paths(solution_patch or ''),
            'grade': {'format': report_format}}


def _config() -> dict:
    return json.loads((TESTS_DIR / 'config.json').read_text(encoding='utf-8'))


def _reward(reward: int, detail: dict) -> None:
    (LOGS_DIR / 'verifier').mkdir(parents=True, exist_ok=True)
    (LOGS_DIR / 'verifier' / 'reward.json').write_text(json.dumps({'reward': reward, **detail}, indent=1), encoding='utf-8')
    (LOGS_DIR / 'verifier' / 'reward.txt').write_text(f'{reward}\n', encoding='utf-8')


def _reset(path: str) -> None:
    """A path back to the task image: its committed content, or gone when the image has none."""
    if subprocess.run(['git', '-C', str(APP_DIR), 'checkout', '-q', 'HEAD', '--', path], capture_output=True).returncode and (APP_DIR / path).exists():
        subprocess.run(['rm', '-rf', '--', path], cwd=APP_DIR)


def cmd_prepare() -> int:
    """Apply the solver's patch; reset to the task image the test and runner files it touched (the reference solution's
    own paths excepted), the files `test.sh base` runs and test.patch's paths; then apply test.patch."""
    config = _config()
    model = LOGS_DIR / 'artifacts' / 'model.patch'
    touched: list[str] = []
    if model.is_file() and model.stat().st_size:
        if subprocess.run(['git', '-C', str(APP_DIR), 'apply', '--whitespace=nowarn', str(model)]).returncode:
            print('[verifier] model.patch does not apply')
            _reward(0, {'error': 'model.patch does not apply'})
            return 1
        touched = patch_paths(model.read_text(encoding='utf-8', errors='replace'))
    own = set(config.get('solution_paths') or [])
    guarded = [p for p in touched if p not in own and (is_test_path(p) or PurePosixPath(p).name.lower() in RUNNER_CONFIGS)]
    if guarded:
        print(f'[verifier] the submission\'s changes to {len(guarded)} test or runner file(s) are put back: {", ".join(guarded[:5])}')
    test_patch = (TESTS_DIR / 'test.patch').read_text(encoding='utf-8', errors='replace')
    for path in dict.fromkeys(guarded + list(config.get('p2p_files') or []) + patch_paths(test_patch)):
        _reset(path)
    if subprocess.run(['git', '-C', str(APP_DIR), 'apply', '--whitespace=nowarn', str(TESTS_DIR / 'test.patch')]).returncode:
        print('[verifier] test.patch does not apply')
        _reward(0, {'error': 'test.patch does not apply'})
        return 1
    return 0


def cmd_p2p_files() -> int:
    for path in _config().get('p2p_files') or []:
        if (APP_DIR / path).exists():
            print(path)
    return 0


def cmd_reward0(reason: str) -> int:
    _reward(0, {'error': reason})
    return 0


def cmd_grade() -> int:
    """Reward 1 when every graded id passed: the hidden ids in the `new` report, B's in `base`. A package without
    `hidden_node_ids` looks each id up in `new`, then in `base`."""
    config = _config()
    base, new = parse_report(LOGS_DIR / 'verifier' / 'base') or {}, parse_report(LOGS_DIR / 'verifier' / 'new') or {}
    if 'hidden_node_ids' in config:
        hidden = set(config['hidden_node_ids'] or [])
        status = lambda n: (new if n in hidden else base).get(n, 'missing')
    else:
        either = {**base, **new}
        status = lambda n: either.get(n, 'missing')
    p2p = {n: status(n) for n in config.get('p2p_node_ids') or []}
    f2p = {n: status(n) for n in config.get('f2p_node_ids') or []}
    reward = int(all(s == 'passed' for s in p2p.values()) and all(s == 'passed' for s in f2p.values()))
    _reward(reward, {'f2p': f2p, 'p2p': p2p})
    print(f'[verifier] reward {reward}: f2p {sum(s == "passed" for s in f2p.values())}/{len(f2p)}, p2p {sum(s == "passed" for s in p2p.values())}/{len(p2p)}')
    return 0


# ---------------- command line ----------------

INPUTS = ('code.diff', 'test.diff', 'check.sh', 'reference/run_tests.sh', 'reference/rebuild.sh')   # copied at start, compared at delivery


def restore_lists(mask_patch: str, known_tests: set[str] | frozenset = frozenset()) -> tuple[list[str], list[str]]:
    """(the test paths the mask edited or deleted, which the gate restores; those it also runs, one file at a time: a
    test file by name, by the build's list `known_tests`, or by a test definition in the lines the mask touched)."""
    _, restored, _ = restore_tests_patch(mask_patch)
    blocks = {block_path(block): block for block in file_blocks(mask_patch)}
    run = [p for p in restored if p in known_tests or (PurePosixPath(p).suffix.lower() in SOURCE_SUFFIXES
                                                         and (named_test(p) or TEST_MARKERS.search(blocks.get(p, ''))))]
    return restored, run


def named_test(path: str) -> bool:
    """A test file by its name, or by sitting in a __tests__ directory outside the fixtures and helpers there."""
    parts = PurePosixPath(path)
    dirs = [part.lower() for part in parts.parts[:-1]]
    if any(fnmatch(parts.name.lower(), q) for q in RUN_NAME_PATTERNS):
        return True
    if '__tests__' not in dirs:
        return False
    below = dirs[len(dirs) - dirs[::-1].index('__tests__'):]
    return not set(below) & RUN_HELPER_DIRS


def write_restore_lists(mask_patch: str, directory: Path, known_tests: set[str] | frozenset = frozenset()) -> tuple[list[str], list[str]]:
    """restored.txt and restored_run.txt in `directory`, as the gate reads them."""
    restored, run = restore_lists(mask_patch, known_tests)
    (directory / 'restored.txt').write_text(''.join(p + '\n' for p in restored), encoding='utf-8')
    (directory / 'restored_run.txt').write_text(''.join(p + '\n' for p in run), encoding='utf-8')
    return restored, run


def known_tests(harness: Path | None) -> set[str]:
    """The test files the build ran at B (harness/build_tests.txt), passing or not."""
    path = harness / 'build_tests.txt' if harness else None
    return {line for line in _read_text(path).splitlines() if line} if path else set()


def delivery_errors(workspace: Path, harness: Path | None = None) -> list[str]:
    """What a delivery must hold besides `finished`: the new test files listed, an instruction, setup.sh and test.sh
    (neither calling docker), and the inputs unchanged when `harness` keeps copies."""
    try:
        status = json.loads(_read_text(workspace / 'status.json') or 'null')
    except ValueError as error:
        return [f'status.json is not valid JSON: {error}']
    if not isinstance(status, dict):
        return ['no status.json object']
    errors = []
    tests = status.get('tests')
    if not isinstance(tests, list) or not tests or not all(isinstance(t, str) and t and not t.startswith('/') and '..' not in t.split('/') for t in tests):
        errors.append('status.json must list the new test files (repository-relative paths) under "tests"')
    if len(_read_text(workspace / 'instruction.md').strip()) < 200:
        errors.append('instruction.md is missing or shorter than 200 characters')
    for name, path in (('setup.sh', workspace / 'setup.sh'), ('test.sh', workspace / 'codebase' / 'test.sh')):
        if not path.is_file():
            errors.append(f'{name} is missing')
        elif calls_docker(_read_text(path)):
            errors.append(f'{name} calls docker; it runs inside the container')
    for name in INPUTS if harness else ():
        kept = harness / 'inputs' / name
        if kept.is_file() and (not (workspace / name).is_file() or (workspace / name).read_bytes() != kept.read_bytes()):
            errors.append(f'{name} was modified; it is an input')
    return errors


def cmd_split(workspace: Path, harness: Path | None = None) -> int:
    status = json.loads((workspace / 'status.json').read_text(encoding='utf-8')) if (workspace / 'status.json').is_file() else {}
    clean = (workspace / 'clean.txt').read_text(encoding='utf-8', errors='replace') if (workspace / 'clean.txt').is_file() else ''
    patches, errors = split_patches(workspace / 'codebase', [str(p) for p in status.get('tests') or []], clean)
    for name, data in patches.items():
        (workspace / name).write_bytes(data)
    if patches:
        write_restore_lists(patches.get('mask.patch', b'').decode('utf-8', 'replace'), workspace, known_tests(harness))
    for error in errors:
        print(f'SPLIT FAIL {error}')
    return 1 if errors else 0


def cmd_delivery(workspace: Path, harness: Path | None = None) -> int:
    errors = delivery_errors(workspace, harness)
    for error in errors:
        print(f'DELIVERY FAIL {error}')
    return 1 if errors else 0


def cmd_settle(workspace: Path, out: Path, min_tests: int) -> int:
    gates, errors, ids = settle(workspace, out, min_tests)
    for gate, verdict in gates.items():
        print(f'{gate} {verdict.upper()}')
    for error in errors:
        print(error)
    hidden_f2p = [n for n in ids['f2p'] if n not in set(ids.get('f2p_b') or [])]
    if ids['f2p'] or not errors:
        print(f'fail-to-pass ids ({len(ids["f2p"])}): {len(hidden_f2p)} from your hidden tests, {len(ids.get("f2p_b") or [])} from the restored B tests; '
              f'{", ".join(ids["f2p"][:20])}{" ..." if len(ids["f2p"]) > 20 else ""}')
        print(f'pass-to-pass ids: {len(ids["p2p"])} ({ids["p2p_new"]} hidden tests that pass without the feature, {ids["p2p_dropped"]} existing ids '
              f'not graded because they fail with the reference solution); report format: {ids["format"]}')
    for path, entry in (ids.get('restored_files') or {}).items():
        print(f'restored B test file {path}: {entry["outcome"]} (fail-to-pass {entry["f2p"]}, pass-to-pass {entry["p2p"]}, '
              f'failed with the solution {entry["dropped"]}, skipped {entry["skipped"]})')
    print(json.dumps({'gates': gates, 'errors': errors, **ids}))
    return 1 if errors else 0


def cmd_config(workspace: Path, out: Path, min_tests: int, restored_list: Path) -> int:
    """tests/config.json for G6 from the replay's verdicts, as `task_config` writes it on export."""
    gates, errors, ids = settle(workspace, out, min_tests)
    if errors:
        print(json.dumps({'error': '; '.join(errors)}))
        return 1
    print(json.dumps(task_config(p2p_files=ids['p2p_files'], restored_graded=ids['restored_graded'], f2p=ids['f2p'], p2p=ids['p2p'], hidden=ids['hidden'],
                                 f2p_b=ids['f2p_b'], p2p_b=ids['p2p_b'], restored=[l for l in _read_text(restored_list).splitlines() if l],
                                 solution_patch=_read_text(workspace / 'solution.patch'), report_format=ids['format']), indent=1))
    return 0


def join_tests(hidden: bytes, existed: bytes) -> bytes:
    """test.patch as the task ships it: the hidden tests, then the patch that restores the B tests the mask touched."""
    return hidden + (b'\n' if hidden and existed and not hidden.endswith(b'\n') else b'') + existed


def cmd_join_tests(hidden: Path, existed: Path, target: Path) -> int:
    target.write_bytes(join_tests(hidden.read_bytes() if hidden.is_file() else b'', existed.read_bytes() if existed.is_file() else b''))
    return 0


def cmd_explain(reward_json: Path, log: Path) -> int:
    """Why the shipped verifier gave no reward 1: the graded ids that did not pass, or its error, and the log's tail."""
    try:
        detail = json.loads(_read_text(reward_json) or '{}')
    except ValueError:
        detail = {}
    bad = [f'{n} ({s})' for kind in ('f2p', 'p2p') for n, s in (detail.get(kind) or {}).items() if s != 'passed']
    if detail.get('error'):
        text = f'the shipped verifier failed: {detail["error"]}'
    elif bad:
        text = f'the shipped verifier fails {len(bad)} graded id(s) with the reference solution: {", ".join(bad[:5])}'
    else:
        text = 'the shipped verifier wrote no reward'
    print(f'{text}; {_tail(log)}')
    return 0


def cmd_answers(mask: Path, git_dir: Path, from_sha: str, to_ref: str) -> int:
    """G3's answers (`answer_files`) as JSON for gate.sh; when they cannot be listed, {"error": ...}, which fails G3."""
    try:
        answers = answer_files(mask.read_text(encoding='utf-8', errors='replace') if mask.is_file() else '', git_dir, from_sha, to_ref)
    except Exception as error:   # the replay still runs; G3 then fails with the reason
        answers = {'error': f'{type(error).__name__}: {error}'[:500]}
    print(json.dumps(answers))
    return 0


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else ''
    if command == 'split':
        return cmd_split(Path(argv[2]), Path(argv[3]) if len(argv) > 3 else None)
    if command == 'delivery':
        return cmd_delivery(Path(argv[2]), Path(argv[3]) if len(argv) > 3 else None)
    if command == 'answers':
        return cmd_answers(Path(argv[2]), Path(argv[3]), argv[4] if len(argv) > 4 else '', argv[5] if len(argv) > 5 else 'HEAD')
    if command == 'settle':
        return cmd_settle(Path(argv[2]), Path(argv[3]), int(argv[4]))
    if command == 'config':
        return cmd_config(Path(argv[2]), Path(argv[3]), int(argv[4]), Path(argv[5]))
    if command == 'join-tests':
        return cmd_join_tests(Path(argv[2]), Path(argv[3]), Path(argv[4]))
    if command == 'explain':
        return cmd_explain(Path(argv[2]), Path(argv[3]))
    if command == 'prepare':
        return cmd_prepare()
    if command == 'p2p-files':
        return cmd_p2p_files()
    if command == 'grade':
        return cmd_grade()
    if command == 'reward0':
        return cmd_reward0(' '.join(argv[2:]) or 'verifier error')
    print('usage: grader.py split <workspace> [<harness>] | delivery <workspace> [<harness>] | answers <mask.patch> <git dir> <A sha> [<B ref>] | '
          'settle <workspace> <out> <min_tests> | config <workspace> <out> <min_tests> <restored.txt> | prepare | p2p-files | grade', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
