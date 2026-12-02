#!/usr/bin/env python3
"""G3's scan, run in the gate's container (stdlib only, Python 3.6+): where does the file system hold the code the
mask removes? Walks everything but /proc, /sys, /dev, /run, the mounts and /testbed/.git, into zip, gzip and tar files
two levels deep. Writes, per file, the masked files it copies byte for byte and the stretches of removed lines it holds,
and every other git repository with its remotes; grader.leak_verdict settles the verdict.
usage: leakscan.py <answers.json> <leaks.json>"""
import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import time
import zipfile

LEAK_MIN = 40        # must equal grader.LEAK_MIN
LEAK_COMMON = 32     # a line the answers hold more often than this only continues a stretch, never starts one
LEAK_FRAGMENT = 20   # pieces of a code line (split at ; { } ( ) [ ] ,) this long are also looked for in minified lines
LEAK_BOILER = 10     # an answer line in more distinct environment files than this weighs nothing there (boilerplate)
MINIFIED = 4000      # a longer line is minified or generated: matched by its pieces only
REPORT_MIN = 20                     # a file is written out from this many matched characters (or any identical copy)
FILE_MAX = 64 * 1024 * 1024         # a larger file is counted and skipped
NESTED_MAX = 256 * 1024 * 1024      # a larger archive is counted and skipped
UNZIP_MAX = 512 * 1024 * 1024       # a gzip that inflates past this is counted and skipped
SKIP = ('/proc', '/sys', '/dev', '/run', '/workspace', '/harness', '/out', '/tmp/test-report')
STATS = ('files', 'files_read', 'bytes_read', 'binary', 'too_large', 'archives', 'archives_too_large', 'archives_unreadable', 'unreadable',
         'minified_lines', 'hashed')
PIECES = re.compile(r'[;{}()\[\],]')   # both sides are cut alike, so a piece never straddles a boundary


def norm(line):
    line = line.strip()
    return ' '.join(line.split()) if '  ' in line or '\t' in line else line


def nospace(text):
    return ''.join(text.split())


class Scan(object):
    def __init__(self, files, deadline):
        self.seq = [f.get('lines') or [] for f in files]
        self.wt = [f.get('weights') or [0] * len(s) for f, s in zip(files, self.seq)]
        self.known = set()
        starts = {}
        for fi, lines in enumerate(self.seq):
            for i, line in enumerate(lines):
                self.known.add(line)
                if self.wt[fi][i]:
                    starts.setdefault(line, []).append((fi, i))
        self.starts = dict((line, keys) for line, keys in starts.items() if len(keys) <= LEAK_COMMON)
        self.whole = {}   # size -> {sha256: [file index]}
        for fi, f in enumerate(files):
            if f.get('sha256') and f.get('size'):
                self.whole.setdefault(int(f['size']), {}).setdefault(f['sha256'], []).append(fi)
        self.pieces = {}  # a piece of a weighted line, whitespace removed -> [(file index, line index)]
        for fi, lines in enumerate(self.seq):
            for i, line in enumerate(lines):
                if self.wt[fi][i]:
                    for piece in PIECES.split(nospace(line)):
                        if len(piece) >= LEAK_FRAGMENT:
                            self.pieces.setdefault(piece, []).append((fi, i))
        self.deadline = deadline
        self.stats = dict.fromkeys(STATS, 0)
        self.found = {}   # path -> [exact file indices, {file index: (stretches [(first, last)], piece characters)}]
        self.contents = {}   # path -> a digest of its bytes: identical copies count once toward LEAK_BOILER
        self.hits = {}
        self.repos = []
        self.complete = True

    def match(self, text):
        """{file index: ([(first, last) line indices of each counted stretch], characters of minified-line pieces)}."""
        seq, wt, known, starts = self.seq, self.wt, self.known, self.starts
        found = {}    # file index -> [stretches, piece characters, pieces seen]
        active = {}   # (file index, line index of the stretch's last line) -> (first line index, weight so far)

        def close(key, value):
            fi, end = key
            first, weight = value
            if weight and (end > first or weight >= LEAK_MIN):
                found.setdefault(fi, [[], 0, set()])[0].append((first, end))

        for raw in text.splitlines():
            line = norm(raw)
            if not line:
                continue   # blank lines never break a stretch: the answers hold none
            if len(line) > MINIFIED:
                for key, value in active.items():
                    close(key, value)
                active = {}
                self.minified(line, found)
                continue
            if line not in known:
                if active:
                    for key, value in active.items():
                        close(key, value)
                    active = {}
                continue
            following = {}
            for key, value in active.items():
                fi, i = key
                if i + 1 < len(seq[fi]) and seq[fi][i + 1] == line:
                    following[(fi, i + 1)] = (value[0], value[1] + wt[fi][i + 1])
                else:
                    close(key, value)
            for key in starts.get(line, ()):
                if key not in following:
                    following[key] = (key[1], wt[key[0]][key[1]])
            active = following
        for key, value in active.items():
            close(key, value)
        return dict((fi, (entry[0], entry[1])) for fi, entry in found.items())

    def minified(self, line, found):
        """Pieces of the weighted lines found in a minified line count by their own length, each piece once per file."""
        self.stats['minified_lines'] += 1
        for piece in PIECES.split(nospace(line)):
            for fi, _ in self.pieces.get(piece, ()):
                entry = found.setdefault(fi, [[], 0, set()])
                if piece not in entry[2]:
                    entry[2].add(piece)
                    entry[1] += len(piece)

    def identical(self, data):
        sizes = self.whole.get(len(data))
        if not sizes:
            return []
        self.stats['hashed'] += 1
        return sizes.get(hashlib.sha256(data).hexdigest(), [])

    def content(self, name, data, depth):
        """[(inner path or '', exact file indices, runs)] for one file's bytes."""
        exact = self.identical(data)
        kind = 'zip' if data[:4] == b'PK\x03\x04' else 'gz' if data[:2] == b'\x1f\x8b' else 'tar' if data[257:262] == b'ustar' else None
        if kind and depth < 2:
            out = [('', exact, {})] if exact else []
            if len(data) > NESTED_MAX:
                self.stats['archives_too_large'] += 1
                return out
            try:
                return out + self.nested(kind, data, depth)
            except Exception:   # a damaged archive is counted, not fatal
                self.stats['archives_unreadable'] += 1
                return out
        if b'\0' in data[:8192]:
            self.stats['binary'] += 1
            return [('', exact, {})] if exact else []
        self.stats['files_read'] += 1
        self.stats['bytes_read'] += len(data)
        runs = self.match(data.decode('utf-8', 'replace'))
        return [('', exact, dict(runs, digest=hashlib.sha1(data).hexdigest()) if runs else {})] if exact or runs else []

    def nested(self, kind, data, depth):
        self.stats['archives'] += 1
        out = []
        if kind == 'zip':
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for info in z.infolist():
                    if info.filename.endswith('/') or info.file_size > FILE_MAX:
                        continue
                    for inner, exact, runs in self.content(info.filename, z.read(info), depth + 1):
                        out.append((info.filename + ('!' + inner if inner else ''), exact, runs))
            return out
        if kind == 'gz':
            raw = gzip.GzipFile(fileobj=io.BytesIO(data)).read(UNZIP_MAX + 1)
            if len(raw) > UNZIP_MAX:
                self.stats['archives_too_large'] += 1
                return []
            if raw[257:262] != b'ustar':   # a plain gzip file
                return [('', exact, runs) for _, exact, runs in self.content('', raw, depth + 1)] if raw else []
            data = raw
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as t:
            for m in t:
                if m.isfile() and m.size <= FILE_MAX:
                    for inner, exact, runs in self.content(m.name, t.extractfile(m).read(), depth + 1):
                        out.append((m.name + ('!' + inner if inner else ''), exact, runs))
        return out

    def repo(self, path, git):
        """Record a git repository at `path` whose git directory (or `.git` file) is `git`."""
        config = os.path.join(git, 'config')
        if os.path.isfile(git):   # a worktree or submodule: `gitdir: <dir>`
            try:
                with open(git, encoding='utf-8', errors='replace') as handle:
                    target = handle.read().strip().split('gitdir:', 1)[-1].strip()
                config = os.path.join(os.path.join(os.path.dirname(git), target) if not target.startswith('/') else target, 'config')
            except (OSError, IOError):
                config = ''
        urls = []
        try:
            with open(config, encoding='utf-8', errors='replace') as handle:
                urls = [line.split('=', 1)[1].strip() for line in handle if line.strip().startswith('url') and '=' in line]
        except (OSError, IOError):
            pass
        self.repos.append({'path': path, 'urls': urls})

    def record(self, key, exact, runs):
        digest = runs.pop('digest', None) if runs else None
        if not exact and not runs:
            return
        entry = self.found.setdefault(key, [[], {}])
        entry[0] = sorted(set(entry[0]) | set(exact))
        for fi, (stretches, pieces) in runs.items():
            old = entry[1].get(fi, ([], 0))
            entry[1][fi] = (old[0] + stretches, max(old[1], pieces))
        if digest:
            self.contents[key] = digest

    def settle(self):
        """hits: per file, the identical copies and per masked file [longest stretch, characters of all stretches], each
        line weighted as the answers say except lines found in more than LEAK_BOILER distinct files (boilerplate)."""
        spread = {}   # (file index, line index) -> the distinct contents holding it in a counted stretch
        for key, (_, runs) in self.found.items():
            content = self.contents.get(key, key)
            for fi, (stretches, _) in runs.items():
                for first, last in stretches:
                    for i in range(first, last + 1):
                        spread.setdefault((fi, i), set()).add(content)
        boiler = set(k for k, holders in spread.items() if len(holders) > LEAK_BOILER)
        self.stats['boilerplate_lines'] = len(boiler)
        for key, (exact, runs) in self.found.items():
            hit = {}
            if exact:
                hit['exact'] = exact
            for fi, (stretches, pieces) in runs.items():
                weight = lambda i: 0 if (fi, i) in boiler else self.wt[fi][i]
                longest = max([sum(weight(i) for i in range(a, b + 1)) for a, b in stretches] or [0])
                covered = set(i for a, b in stretches for i in range(a, b + 1))
                chars = sum(weight(i) for i in covered) + pieces
                if chars >= REPORT_MIN:
                    hit.setdefault('runs', {})[str(fi)] = [max(longest, pieces if not stretches else 0), chars]
            if hit:
                self.hits[key] = hit

    def walk(self, root, skip):
        for top, dirs, files in os.walk(root, followlinks=False):
            if 'HEAD' in files and 'objects' in dirs and 'refs' in dirs and os.path.join(top, '.git') not in skip and top not in skip:
                self.repo(top, top)   # a bare repository: its objects are compressed, nothing to read
                dirs[:] = []
                continue
            if '.git' in dirs + files and os.path.join(top, '.git') not in skip:
                self.repo(top, os.path.join(top, '.git'))
            dirs[:] = sorted(d for d in dirs if os.path.join(top, d) not in skip and d != '.git')
            for name in sorted(files):
                if time.time() > self.deadline:
                    self.complete = False
                    return
                path = os.path.join(top, name)
                try:
                    if os.path.islink(path) or not os.path.isfile(path):
                        continue
                    self.stats['files'] += 1
                    size = os.path.getsize(path)
                    if size > FILE_MAX:
                        self.stats['too_large'] += 1
                        continue
                    with open(path, 'rb') as handle:
                        data = handle.read(8192)
                        archive = data[:4] == b'PK\x03\x04' or data[:2] == b'\x1f\x8b' or data[257:262] == b'ustar'
                        if b'\0' in data and not archive and size not in self.whole:   # a binary: its head is enough to tell
                            self.stats['binary'] += 1
                            continue
                        data += handle.read()
                except (OSError, IOError):
                    self.stats['unreadable'] += 1
                    continue
                for inner, exact, runs in self.content(path, data, 0):
                    self.record(path + ('!' + inner if inner else ''), exact, runs)


def main(argv):
    answers_path, out_path = argv[1], argv[2]
    with open(answers_path, encoding='utf-8', errors='replace') as handle:
        answers = json.load(handle)
    started = time.time()
    if answers.get('error'):
        result = {'error': 'no answers: %s' % answers['error'], 'complete': False, 'seconds': 0, 'stats': {}, 'hits': {}, 'repos': []}
        with open(out_path, 'w', encoding='utf-8') as handle:
            json.dump(result, handle)
        print('[G3] no answers to look for: %s' % answers['error'])
        return 0
    files = answers.get('files') or []
    scan = Scan(files, started + int(os.environ.get('LEAKSCAN_SECONDS', '1800')))
    root = os.environ.get('LEAKSCAN_ROOT', '/')   # another root only in tests
    inside = lambda path: os.path.join(root, path.lstrip('/'))
    testbed = os.path.realpath(inside('/testbed'))
    skip = {inside(p) for p in SKIP} | {os.path.join(testbed, '.git'), inside('/testbed/.git')}
    scan.walk(root, skip)
    scan.settle()
    link = inside('/testbed')

    def shown(path):   # the checkout behind a /testbed symlink is written /testbed/...
        return link + path[len(testbed):] if testbed != link and (path == testbed or path.startswith(testbed + '/')) else path

    result = {'files': len(files), 'lines': sum(len(s) for s in scan.seq), 'complete': scan.complete, 'seconds': round(time.time() - started, 1),
              'testbed': testbed, 'stats': scan.stats, 'hits': dict((shown(k), v) for k, v in sorted(scan.hits.items())),
              'repos': [dict(r, path=shown(r['path'])) for r in scan.repos]}
    with open(out_path, 'w', encoding='utf-8') as handle:
        json.dump(result, handle)
    print('[G3] %d masked files, %d lines, %d files read in %.0fs, %d holding any%s' % (
        len(files), result['lines'], scan.stats['files_read'], result['seconds'], len(scan.hits), '' if scan.complete else ' (time cap reached: incomplete)'))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
