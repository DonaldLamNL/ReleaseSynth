import json
import random
import subprocess

import pytest

from ingest.chain.batching import batch_files, parse_diff


def write_batches(diff_path, out_dir, max_lines):
    """Write batch diffs and their manifest into a new or empty directory."""
    batches = batch_files(parse_diff(diff_path.read_bytes()), max_lines)
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise ValueError(f'output directory must be new or empty: {out_dir}')
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {'max_lines': max_lines, 'files': 0, 'lines': 0, 'batches': []}
    for index, batch in enumerate(batches, 1):
        name = f'batch_{index:04d}.diff'
        lines = sum(item.lines for item in batch)
        (out_dir / name).write_bytes(b''.join(item.content for item in batch))
        manifest['batches'].append({
            'diff': name, 'lines': lines, 'oversized': lines > max_lines,
            'files': [item.path for item in batch],
        })
        manifest['files'] += len(batch)
        manifest['lines'] += lines
    (out_dir / 'batches.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return manifest


def diff(path, lines=10):
    header = f'diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{lines-4} @@\n'
    return header.encode() + b'+value\n' * (lines - 4)


def paths(batches):
    return [[item.path for item in batch] for batch in batches]


def test_bottom_up_directory_groups_and_overflow():
    content = b''.join([
        diff('src/parser/a.py', 18), diff('src/parser/b.py', 10),
        diff('src/renderer/a.py', 9), diff('src/utils/a.py', 5),
        diff('tests/parser/a.py', 22),
    ])
    result = batch_files(parse_diff(content), 30)
    assert paths(result) == [
        ['src/parser/a.py', 'src/parser/b.py'],
        ['src/renderer/a.py', 'src/utils/a.py'], ['tests/parser/a.py'],
    ]
    assert all(sum(item.lines for item in batch) <= 30 for batch in result)


def test_directory_that_fits_stays_together_at_parent():
    files = parse_diff(diff('a.py', 6) + diff('src/a.py', 6) + diff('src/b.py', 6))
    assert paths(batch_files(files, 15)) == [['a.py'], ['src/a.py', 'src/b.py']]


def test_same_directory_splits_between_files_and_oversized_is_alone():
    files = parse_diff(diff('lib/a', 10) + diff('lib/b', 31) + diff('lib/c', 20) + diff('lib/d', 15))
    batches = batch_files(files, 30)
    assert paths(batches) == [['lib/a'], ['lib/b'], ['lib/c'], ['lib/d']]
    assert batches[1][0].content == diff('lib/b', 31)


def test_no_file_or_hunk_limit():
    content = b''.join(diff(f'src/file_{i:03}.py', 5) for i in range(170))
    assert len(batch_files(parse_diff(content), 1000)) == 1


def test_lossless_deterministic_and_budgeted_across_shuffled_inputs(tmp_path):
    rng = random.Random(12)
    chunks = [diff(f'{i % 4}/{i % 7}/file_{i}', rng.randint(5, 60)) for i in range(150)]
    expected = paths(batch_files(parse_diff(b''.join(chunks)), 50))
    rng.shuffle(chunks)
    source = tmp_path / 'changes.diff'
    source.write_bytes(b''.join(chunks))
    out = tmp_path / 'batches'
    report = write_batches(source, out, 50)
    assert [batch['files'] for batch in report['batches']] == expected
    recovered = []
    for batch in report['batches']:
        raw = (out / batch['diff']).read_bytes()
        assert len(raw.splitlines()) == batch['lines']
        assert batch['lines'] <= 50 or len(batch['files']) == 1 and batch['oversized']
        recovered.extend(item.content for item in parse_diff(raw))
    assert sorted(recovered) == sorted(chunks)
    assert report['files'] == 150
    assert json.loads((out / 'batches.json').read_text()) == report
    with pytest.raises(ValueError, match='new or empty'):
        write_batches(source, out, 50)
    assert sorted(item.content for b in report['batches'] for item in parse_diff((out / b['diff']).read_bytes())) == sorted(chunks)


def test_real_git_renames_binary_modes_deletions_and_quoted_paths(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args])

    git('init', '-q')
    git('config', 'user.name', 'Test')
    git('config', 'user.email', 'test@example.invalid')
    original = {'old name.txt': b'rename me\n', 'deleted.txt': b'delete me\n',
                'mode.sh': b'echo hi\n', 'binary.bin': b'\x00old',
                'src/中文.py': b'old\n', 'space b/name b/path.txt': b'\x00binary old',
                'space b/中文.bin': b'\x00old',
                'tab\tname.txt': b'old\n'}
    for name, content in original.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    git('add', '.')
    git('commit', '-qm', 'base')
    (repo / 'old name.txt').rename(repo / 'new name.txt')
    (repo / 'deleted.txt').unlink()
    (repo / 'mode.sh').chmod(0o755)
    for name in ('binary.bin', 'space b/name b/path.txt', 'space b/中文.bin'):
        (repo / name).write_bytes(b'\x00new')
    for name in ('src/中文.py', 'tab\tname.txt'):
        (repo / name).write_bytes(b'new\n')
    git('add', '.')
    raw = git('diff', '--cached', '--binary', '--no-ext-diff', '--no-textconv', '-M')
    files = parse_diff(raw)
    assert {item.path for item in files} == (set(original) - {'old name.txt'}) | {'new name.txt'}
    assert b''.join(item.content for item in files) == raw
    assert all(item.lines == len(item.content.splitlines()) for item in files)
    ordinary = git('diff', '--cached', '--no-ext-diff', '--no-textconv', '-M')
    assert {item.path for item in parse_diff(ordinary)} == {item.path for item in files}


def test_empty_input_invalid_input_and_limits(tmp_path):
    assert parse_diff(b'') == []
    assert batch_files([], 1) == []
    with pytest.raises(ValueError, match='positive'):
        batch_files([], 0)
    with pytest.raises(ValueError, match='plain git diff'):
        parse_diff(b'not a diff')
    with pytest.raises(ValueError, match='duplicate'):
        parse_diff(diff('a') + diff('a'))
    with pytest.raises(ValueError, match='invalid repository path'):
        parse_diff(diff('../a'))
    assert parse_diff(diff('a').rstrip(b'\n'))[0].lines == 10


def test_unterminated_final_block_remains_intact_when_reordered(tmp_path):
    source = tmp_path / 'changes.diff'
    content = diff('z') + diff('a').rstrip(b'\n')
    source.write_bytes(content)
    out = tmp_path / 'out'
    report = write_batches(source, out, 100)
    recovered = [item.content for batch in report['batches']
                 for item in parse_diff((out / batch['diff']).read_bytes())]
    assert sorted(recovered) == sorted(item.content for item in parse_diff(content))


def test_a_file_that_became_a_symlink_is_one_file_diff(tmp_path):
    """git prints a type change (`T` in --raw) as a deletion block plus a creation block for the same path."""
    repo = tmp_path / 'repo'
    repo.mkdir()
    git = lambda *args: subprocess.run(['git', '-C', str(repo), '-c', 'user.email=a@b', '-c', 'user.name=n', *args],
                                       check=True, capture_output=True).stdout
    git('init', '-q')
    (repo / 'AGENTS.md').write_text('rules\n')
    (repo / 'CLAUDE.md').write_text('rules\n')
    (repo / 'src.py').write_text('x = 1\n')
    git('add', '.')
    git('commit', '-qm', 'one')
    (repo / 'CLAUDE.md').unlink()
    (repo / 'CLAUDE.md').symlink_to('AGENTS.md')
    (repo / 'src.py').write_text('x = 2\n')
    git('add', '-A')
    git('commit', '-qm', 'two')
    patch = git('diff', '--no-ext-diff', '--no-color', 'HEAD~1', 'HEAD', '--')
    assert patch.count(b'diff --git a/CLAUDE.md b/CLAUDE.md') == 2
    files = parse_diff(patch)
    assert [item.path for item in files] == ['CLAUDE.md', 'src.py']
    assert b''.join(item.content for item in files) == patch and sum(item.lines for item in files) == patch.count(b'\n')
