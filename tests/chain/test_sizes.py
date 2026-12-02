import subprocess

from ingest.chain.sizes import change_lines, file_lines, parse_numstat


def test_numstat_keeps_the_new_path_of_a_rename_and_marks_binary_files():
    raw = b'3\t1\tsrc/a.py\x000\t0\t\x00src/old.py\x00src/new.py\x00-\t-\tlogo.png\x00'
    assert parse_numstat(raw) == {'src/a.py': [3, 1], 'src/new.py': [0, 0], 'logo.png': [None, None]}
    assert parse_numstat(b'') == {}


def test_file_lines_counts_a_real_diff(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(tmp_path), *args]).decode().strip()
    git('init', '-q'); git('config', 'user.name', 'T'); git('config', 'user.email', 't@example.invalid')
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'keep.py').write_text('a\nb\nc\n')
    (tmp_path / 'src' / 'move.py').write_text(''.join(f'line {i}\n' for i in range(20)))
    git('add', '.'); git('commit', '-qm', 'A')
    a = git('rev-parse', 'HEAD')
    (tmp_path / 'src' / 'keep.py').write_text('a\nB\nc\nd\n')
    git('mv', 'src/move.py', 'src/moved.py')
    (tmp_path / 'blob.bin').write_bytes(bytes(range(256)))
    git('add', '.'); git('commit', '-qm', 'B')
    lines = file_lines(tmp_path, a, git('rev-parse', 'HEAD'))
    assert lines == {'src/keep.py': [2, 1], 'src/moved.py': [0, 0], 'blob.bin': [None, None]}


def test_change_lines_sums_each_change_and_splits_shared_code_files():
    assignments = [{'id': 'change_1', 'files': ['src/core.py', 'src/feature.py', 'tests/test_feature.py']},
                   {'id': 'change_2', 'files': ['src/core.py', 'assets/logo.png']}]
    lines = {'src/core.py': [100, 20], 'src/feature.py': [300, 0], 'tests/test_feature.py': [50, 5], 'assets/logo.png': [None, None]}
    first, second = change_lines(assignments, lines)
    assert first == {**assignments[0], 'lines': {'files': 3, 'added': 450, 'deleted': 25, 'code_files': 2, 'code_added': 400,
                                                 'code_deleted': 20, 'shared_files': 1, 'binary_files': 0, 'code_added_split': 350}}
    assert second['lines'] == {'files': 2, 'added': 100, 'deleted': 20, 'code_files': 1, 'code_added': 100, 'code_deleted': 20,
                               'shared_files': 1, 'binary_files': 1, 'code_added_split': 50}
