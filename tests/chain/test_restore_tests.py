"""Restoring B's tests that a mask edited or deleted: a forward patch computed from the mask alone, validated against git."""
import os
import subprocess

import pytest

from ingest.chain.grader import file_blocks, is_test_path, reverse_block, restore_tests_patch


def git(cwd, *args, **kw):
    env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
    return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, env=env, **kw).stdout


@pytest.fixture
def repo(tmp_path):
    """B: a source file, four tests (edited, deleted, mode-changed, binary fixture) and a file without a trailing newline."""
    work = tmp_path / 'b'
    work.mkdir()
    git(work, 'init', '-q', '-b', 'main')
    files = {'src/divide.py': 'def divide(a, b):\n    if b == 0:\n        raise ZeroDivisionError\n    return a / b\n',
             'tests/test_divide.py': 'from src.divide import divide\n\ndef test_basic():\n    assert divide(4, 2) == 2\n\ndef test_zero():\n    import pytest\n    with pytest.raises(ZeroDivisionError):\n        divide(1, 0)\n',
             'tests/test_zero_only.py': 'def test_zero_message():\n    assert True\n',
             'tests/run.sh': '#!/bin/sh\necho run\n',
             'tests/no_newline_test.py': 'def test_x():\n    assert 1',
             'tests/fixtures/data.bin': bytes(range(256)) * 4}
    for name, content in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    os.chmod(work / 'tests' / 'run.sh', 0o755)
    git(work, 'add', '-A')
    git(work, 'commit', '-q', '-m', 'B')
    return work


def mask_the_tree(work):
    """What a synth agent does: remove the feature, edit a test, delete a test, flip a mode, change a binary fixture, edit the
    no-newline file, and add an unlisted new test file (which stays in the solver's tree)."""
    (work / 'src' / 'divide.py').write_text('def divide(a, b):\n    return a / b\n')
    (work / 'tests' / 'test_divide.py').write_text('from src.divide import divide\n\ndef test_basic():\n    assert divide(4, 2) == 2\n')
    (work / 'tests' / 'test_zero_only.py').unlink()
    os.chmod(work / 'tests' / 'run.sh', 0o644)
    (work / 'tests' / 'fixtures' / 'data.bin').write_bytes(b'\x00' * 100)
    (work / 'tests' / 'no_newline_test.py').write_text('def test_x():\n    assert 2')
    (work / 'tests' / 'test_added_unlisted.py').write_text('def test_new():\n    pass\n')
    git(work, 'add', '-A')
    return git(work, 'diff', '--cached', '--no-renames', '--binary', 'HEAD').decode()


def test_restore_patch_puts_the_masked_tests_back_to_b_exactly(repo, tmp_path):
    mask = mask_the_tree(repo)
    git(repo, 'reset', '-q', '--hard')   # back to B: the task image is B plus mask.patch
    patch, restored, skipped = restore_tests_patch(mask)
    assert sorted(restored) == ['tests/fixtures/data.bin', 'tests/no_newline_test.py', 'tests/run.sh', 'tests/test_divide.py', 'tests/test_zero_only.py']
    assert skipped == {} and 'tests/test_added_unlisted.py' not in patch and 'src/divide.py' not in patch
    # the masked tree, as the task image holds it: B plus mask.patch; then the restore patch must apply and give B's tests back
    (tmp_path / 'mask.patch').write_text(mask)
    (tmp_path / 'restore.patch').write_text(patch)
    git(repo, 'apply', '--whitespace=nowarn', str(tmp_path / 'mask.patch'))
    git(repo, 'apply', '--check', '--whitespace=nowarn', str(tmp_path / 'restore.patch'))
    git(repo, 'apply', '--whitespace=nowarn', str(tmp_path / 'restore.patch'))
    assert git(repo, 'status', '--porcelain', '--', 'tests/fixtures/data.bin', 'tests/no_newline_test.py', 'tests/run.sh',
               'tests/test_divide.py', 'tests/test_zero_only.py').decode() == ''   # identical to B, mode included
    assert (repo / 'tests' / 'test_zero_only.py').is_file() and 'test_zero' in (repo / 'tests' / 'test_divide.py').read_text()
    assert (repo / 'tests' / 'fixtures' / 'data.bin').read_bytes() == bytes(range(256)) * 4
    assert (repo / 'src' / 'divide.py').read_text() == 'def divide(a, b):\n    return a / b\n'   # the feature stays masked
    assert (repo / 'tests' / 'test_added_unlisted.py').is_file()   # the agent's unlisted file is left alone


def test_restore_patch_combines_with_the_hidden_tests_patch(repo, tmp_path):
    mask = mask_the_tree(repo)
    git(repo, 'reset', '-q')
    (repo / 'tests' / 'test_hidden.py').write_text('def test_hidden():\n    pass\n')
    (repo / 'test.sh').write_text('#!/bin/bash\n')
    git(repo, 'add', '-A')
    hidden = git(repo, 'diff', '--cached', '--no-renames', '--binary', 'HEAD', '--', 'tests/test_hidden.py', 'test.sh').decode()
    git(repo, 'reset', '-q', '--hard')
    patch, restored, _ = restore_tests_patch(mask)
    combined = hidden + patch
    (tmp_path / 'mask.patch').write_text(mask)
    (tmp_path / 'test.patch').write_text(combined)
    git(repo, 'apply', '--whitespace=nowarn', str(tmp_path / 'mask.patch'))
    git(repo, 'apply', '--whitespace=nowarn', str(tmp_path / 'test.patch'))
    assert (repo / 'tests' / 'test_hidden.py').is_file() and (repo / 'test.sh').is_file()
    assert git(repo, 'status', '--porcelain', '--', *restored).decode() == ''


def test_reverse_block_is_an_involution_on_text_hunks(repo):
    mask = mask_the_tree(repo)
    for block in file_blocks(mask):
        if 'GIT binary patch' in block or 'new file mode' in block:
            continue
        twice = reverse_block(reverse_block(block))
        assert twice == block, block.splitlines()[0]


def test_unreversible_hunks_are_reported_not_guessed():
    binary_without_data = 'diff --git a/tests/x.bin b/tests/x.bin\nindex 1111111..2222222 100644\nBinary files a/tests/x.bin and b/tests/x.bin differ\n'
    patch, restored, skipped = restore_tests_patch(binary_without_data)
    assert patch == '' and restored == [] and skipped == {'tests/x.bin': 'binary hunk without data'}
    rename = 'diff --git a/tests/a.py b/tests/b.py\nsimilarity index 100%\nrename from tests/a.py\nrename to tests/b.py\n'
    assert restore_tests_patch(rename)[2] == {'tests/b.py': 'renames cannot be reversed here'}
    assert restore_tests_patch('diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n@@ -1 +1 @@\n-a\n+b\n') == ('', [], {})
    assert is_test_path('tests/x.py') and not is_test_path('src/x.py')
