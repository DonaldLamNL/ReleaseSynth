#!/usr/bin/env python3
"""Deletes what clean.txt lists, after setup.sh and before the mask (stdlib only, Python 3.6+).
clean.txt: one absolute path per line, `*` and `**` allowed, `#` comments; repository files as /testbed/...
The whole list is refused when a line is relative, names the repository, its .git or a system directory, names a
repository path that B lacks or that is not written as /testbed/<real path>, or holds a test file.
usage: clean.py <clean.txt> <report.json> [--p2p FILE] [--restored FILE] [--exclude-out FILE]
--exclude-out receives the deleted repository paths as ignore patterns (the task image's .git/info/exclude)."""
import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import sys

TESTBED = os.environ.get('CLEAN_TESTBED', '/testbed')   # another path only in tests
SYSTEM = {'/', '/bin', '/boot', '/dev', '/etc', '/home', '/lib', '/lib32', '/lib64', '/media', '/mnt', '/opt', '/proc', '/root',
          '/run', '/sbin', '/srv', '/sys', '/tmp', '/usr', '/usr/bin', '/usr/lib', '/usr/lib64', '/usr/local', '/usr/local/bin',
          '/usr/local/lib', '/usr/share', '/usr/include', '/var', '/var/lib', '/workspace', '/harness', '/out'}
# The repository paths that hold tests: the same rule as grader.is_test_path.
TEST_DIRS = {'test', 'tests', 'testing', 'spec', '__tests__', 'benchmark', 'benchmarks', 'bench', 'asv_bench'}
TEST_NAME_PATTERNS = ('test_*.py', '*_test.py', '*_test.go', '*_test.rs', '*_test.js', '*_test.ts', '*.spec.js', '*.spec.ts',
                      '*_spec.rb', '*.test.js', '*.test.ts', '*.test.jsx', '*.test.tsx', '*.spec.jsx', '*.spec.tsx')


def is_test_path(rel):
    parts = rel.split('/')
    return bool({p.lower() for p in parts[:-1]} & TEST_DIRS) or any(fnmatch.fnmatch(parts[-1].lower(), p) for p in TEST_NAME_PATTERNS)


def entries(path):
    out = []
    with open(path, encoding='utf-8', errors='replace') as handle:
        for line in handle:
            line = line.strip()
            if line and not line.startswith('#'):
                out.append(line)
    return out


def listed(path):
    if not path or not os.path.isfile(path):
        return set()
    return set(entries(path))


def repo_rel(path, real):
    """The repository-relative path of `path`, '' for the repository itself, None outside it."""
    for root in (TESTBED, real):
        if path == root:
            return ''
        if path.startswith(root + '/'):
            return path[len(root) + 1:]
    return None


def written_rel(path):
    """The repository-relative path of `path` when it is written /testbed/..., else None."""
    return '' if path == TESTBED else path[len(TESTBED) + 1:] if path.startswith(TESTBED + '/') else None


def normal(entry):
    """An absolute clean.txt line normalised (`//`, `/./`, `..`, a trailing `/`), as grader.clean_patterns does."""
    return '/' + os.path.normpath(entry).lstrip('/')


def clean_regex(pattern):
    """A clean.txt pattern as a regex, as in grader.py: `*` matches any characters but `/`, a `**` component any number
    of components (none too); everything else is literal."""
    out = ''
    for part in (part for part in pattern.split('/') if part):
        out += '(?:/[^/]+)*' if part == '**' else '/' + '[^/]*'.join(re.escape(piece) for piece in part.split('*'))
    return out


def expand(pattern):
    """The existing paths that `clean_regex(pattern)` matches, found component by component (through symlinked
    directories too; a `**` never descends into one of its own ancestors). A wildcard never reaches the repository's
    .git."""
    found = set()
    git_dir = os.path.join(TESTBED, '.git')

    def key(path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino) if stat.S_ISDIR(st.st_mode) else None

    def walk(base, parts, seen):
        if not parts:
            found.add(base)
            return
        head, rest = parts[0], parts[1:]
        if '*' not in head:
            path = os.path.join(base, head)
            if os.path.isdir(path) if rest else os.path.lexists(path):
                walk(path, rest, seen)
            return
        try:
            names = sorted(os.listdir(base))
        except OSError:
            return
        if head == '**':
            walk(base, rest, seen)
            seen = seen | {key(base)}
            for name in names:
                path = os.path.join(base, name)
                if path == git_dir:
                    continue
                inner = key(path)
                if inner is not None and inner not in seen:
                    walk(path, parts, seen)
                elif not rest:
                    found.add(path)
            return
        piece = re.compile('[^/]*'.join(re.escape(text) for text in head.split('*')))
        for name in names:
            path = os.path.join(base, name)
            if path != git_dir and piece.fullmatch(name) and (not rest or os.path.isdir(path)):
                walk(path, rest, seen)

    walk('/', [part for part in pattern.split('/') if part], frozenset())
    regex = re.compile(clean_regex(pattern))
    return sorted(path for path in found if regex.fullmatch(path))   # never more than grader.cleaned excludes


def target(path):
    """Where deleting `path` acts: a symlink itself (only the link goes), else the place it resolves to."""
    if os.path.islink(path):
        return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    return os.path.realpath(path)


def tracked_under(rel):
    run = subprocess.run(['git', '-C', TESTBED, '--literal-pathspecs', 'ls-files', '-z', '--', rel or '.'], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL)   # `[` and `*` in a path name are literal here too
    return [p for p in run.stdout.decode('utf-8', 'replace').split('\0') if p]


def size_of(path):
    if os.path.islink(path) or os.path.isfile(path):
        return 1, os.lstat(path).st_size
    files = total = 0
    for top, _, names in os.walk(path):
        for name in names:
            try:
                total += os.lstat(os.path.join(top, name)).st_size
                files += 1
            except OSError:
                pass
    return files, total


def main(argv):
    args, opts = [], {}
    i = 1
    while i < len(argv):
        if argv[i].startswith('--'):
            opts[argv[i]] = argv[i + 1]
            i += 2
        else:
            args.append(argv[i])
            i += 1
    clean_txt, report_path = args[0], args[1]
    real = os.path.realpath(TESTBED)
    protected = listed(opts.get('--p2p')) | listed(opts.get('--restored'))
    errors, plan, report = [], [], []
    for entry in entries(clean_txt):
        if not entry.startswith('/'):
            errors.append('%s: not an absolute path (write files of the repository as /testbed/...)' % entry)
            continue
        entry = normal(entry)
        pattern = '*' in entry
        matches = expand(entry) if pattern else [entry] if os.path.lexists(entry) else []
        if not pattern and not matches:
            rel = written_rel(entry)
            if rel is None and repo_rel(entry, real) is not None:
                errors.append('%s: a path of the repository, write it as /testbed/%s' % (entry, repo_rel(entry, real)))
            elif rel is not None and not tracked_under(rel):
                errors.append('%s: B has no such path in the repository' % entry)
            elif rel is None:
                report.append({'entry': entry, 'skipped': 'not in the image'})
            continue   # a repository path tracked at B but already gone: nothing to delete
        if not matches:
            report.append({'entry': entry, 'skipped': 'not in the image'})
            continue
        for path in matches:
            path = os.path.normpath(path)
            resolved = target(path)
            rel, rel_real = written_rel(path), repo_rel(resolved, real)
            if any(p in SYSTEM or real.startswith(p + '/') or TESTBED.startswith(p + '/') for p in (path, resolved)) or rel == '' or rel_real == '':
                errors.append('%s: refused, it would delete the repository or a whole system directory' % path)
                continue
            if rel_real is not None and rel != rel_real:
                # patches go by /testbed/..., the test-file guard by the real path: only /testbed/<real path> passes
                errors.append('%s: refused, it is the repository\'s %s; write it as /testbed/%s' % (path, rel_real, rel_real))
                continue
            if rel is not None and (rel == '.git' or rel.startswith('.git/')):
                errors.append('%s: refused, the repository\'s git directory' % path)
                continue
            tracked = tracked_under(rel) if rel is not None else []
            tests = [p for p in tracked if is_test_path(p) or p in protected]
            if tests:
                errors.append('%s: refused, it holds test files of the repository (e.g. %s)' % (path, tests[0]))
                continue
            plan.append((entry, path, rel, tracked))
    if errors:
        with open(report_path, 'w', encoding='utf-8') as handle:
            json.dump({'errors': errors, 'entries': report}, handle, indent=1)
        print('clean.txt refused: ' + '; '.join(errors[:5]))
        return 1
    exclude, deleted_files, deleted_bytes = [], 0, 0
    for entry, path, rel, tracked in plan:
        if not os.path.lexists(path):   # inside a directory deleted by an earlier line
            continue
        files, size = size_of(path)
        is_dir = os.path.isdir(path) and not os.path.islink(path)
        if is_dir:
            shutil.rmtree(path)
        else:
            os.remove(path)
        deleted_files += files
        deleted_bytes += size
        report.append({'entry': entry, 'path': path, 'files': files, 'bytes': size, 'tracked': len(tracked)})
        if rel is not None:   # anchored at the repository root, special characters escaped
            exclude.append('/' + ''.join('\\' + c if c in '*?[]!#\\' else c for c in rel) + ('/' if is_dir else ''))
    with open(report_path, 'w', encoding='utf-8') as handle:
        json.dump({'errors': [], 'entries': report, 'files': deleted_files, 'bytes': deleted_bytes}, handle, indent=1)
    if opts.get('--exclude-out'):
        with open(opts['--exclude-out'], 'w', encoding='utf-8') as handle:
            handle.write(''.join(line + '\n' for line in exclude))
    print('deleted %d path(s), %d file(s), %d bytes; %d of the repository' % (
        sum(1 for r in report if 'path' in r), deleted_files, deleted_bytes, len(exclude)))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
