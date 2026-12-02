import subprocess

import pytest

from ingest.chain.collect.diffsize import diff_size
from ingest.chain.store import FAILED, PENDING, SUCCESS, ChainFiles, SeedDB


def transition(name, diff_loc=None, **extra):
    return {'instance_id': name, 'repo': 'o/r', 'to_tag': 'v2', 'from_sha': 'a', 'to_sha': 'b', 'notes_text': 'n',
            'diff_stats': {'diff_loc': diff_loc}, **extra}


def test_files_keep_the_last_line_per_key(tmp_path):
    files = ChainFiles(tmp_path)
    files.append('transitions', {'instance_id': 'a', 'stars': 1})
    files.append('transitions', {'instance_id': 'a', 'stars': 2})
    assert files.latest('transitions') == {('a',): {'instance_id': 'a', 'stars': 2}}
    with pytest.raises(ValueError):
        files.append('transitions', {'repo': 'o/r'})


def test_stages_move_from_pending_to_finished_and_matching_waits_for_extraction(tmp_path):
    db = SeedDB(tmp_path / 'chain_seed.db')
    assert db.sync([transition(name) for name in 'abc']) == {'added': 3, 'restarted': 0}
    assert sorted(db.todo(('extraction',))) == ['a', 'b', 'c'] and db.todo(('matching',)) == []
    assert db.get('extraction', 'a')['status'] is None   # nothing is written before something finishes
    db.finish('extraction', 'a', SUCCESS, {'reason': None}, changes=[{'id': 'change_1'}])
    db.finish('extraction', 'b', FAILED, {'reason': '503'}, changes=[])
    assert db.sync([transition('a'), transition('d')]) == {'added': 1, 'restarted': 0}   # finished rows survive a re-sync

    assert db.counts('extraction') == {FAILED: 1, 'None': 2, SUCCESS: 1} and db.overview() == {'extraction': 1, 'matching': 0, 'build': 0, 'total': 4}
    assert sorted(db.todo(('extraction',))) == ['b', 'c', 'd'] and db.todo(('matching',)) == ['a']
    assert sorted(db.todo(('extraction', 'matching'))) == ['a', 'b', 'c', 'd']
    assert db.get('matching', 'b')['status'] is None
    db.finish('matching', 'a', SUCCESS, {}, assignments=[{'id': 'change_1', 'files': ['a.py']}], unmatched=[])
    assert db.get('matching', 'a')['assignments'] == [{'id': 'change_1', 'files': ['a.py']}]
    with pytest.raises(ValueError):
        db.finish('matching', 'a', PENDING, {})


def test_changed_input_restarts_both_stages_and_drops_its_batches(tmp_path):
    db = SeedDB(tmp_path / 'chain_seed.db')
    db.sync([transition('a')])
    db.finish('extraction', 'a', SUCCESS, {}, changes=[{'id': 'change_1'}])
    db.add_batch('a', 'batch_0001', [{'id': 'change_1', 'files': ['x.py']}], {'input_tokens': 1})
    assert db.batches('a') == {'batch_0001': {'assignments': [{'id': 'change_1', 'files': ['x.py']}], 'usage': {'input_tokens': 1}}}
    assert db.sync([transition('a', notes_text='rewritten')]) == {'added': 0, 'restarted': 1}
    assert db.get('extraction', 'a')['status'] is None and db.get('matching', 'a')['status'] is None
    assert db.batches('a') == {}


def test_a_new_extraction_result_voids_the_recorded_batches(tmp_path):
    db = SeedDB(tmp_path / 'chain_seed.db')
    db.sync([transition('a')])
    db.finish('extraction', 'a', SUCCESS, {}, changes=[{'id': 'change_1'}])
    assert db.get('matching', 'a')['status'] is None
    db.add_batch('a', 'batch_0001', [{'id': 'change_1', 'files': ['x.py']}])
    assert db.get('matching', 'a')['status'] == PENDING   # the first recorded batch marks it partly done
    db.finish('extraction', 'a', SUCCESS, {}, changes=[{'id': 'change_1'}, {'id': 'change_2'}])
    assert db.batches('a') == {} and db.get('matching', 'a')['status'] is None


def test_pending_is_shuffled_independently_of_size_and_bounded_by_diff_loc(tmp_path):
    db = SeedDB(tmp_path / 'chain_seed.db')
    names = [f't{n:03d}' for n in range(200)]
    db.sync([transition(name, diff_loc=n * 100) for n, name in enumerate(names)] + [transition('unknown')])
    order = db.todo(('extraction',))
    assert sorted(order) == sorted(names + ['unknown']) and order == db.todo(('extraction',))   # a fixed permutation
    first = [int(name[1:]) for name in order[:50] if name != 'unknown']
    assert order != sorted(order) and 60 < sum(first) / len(first) < 140   # the first quarter is not the small quarter
    assert set(db.todo(('extraction',), max_diff_loc=1_000)) == set(names[:10])   # unknown size is left out of a bounded run
    assert set(db.todo(('extraction',), min_diff_loc=19_000)) == set(names[190:])


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_diff_size_counts_only_files_in_the_matching_scope(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.email', 't@t'); git(repo, 'config', 'user.name', 't')
    (repo / 'a.py').write_text('x = 1\n'); (repo / 'README.md').write_text('hello\n')
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'a'); first = git(repo, 'rev-parse', 'HEAD')
    (repo / 'a.py').write_text('x = 2\ny = 3\n'); (repo / 'README.md').write_text('bye\n')
    git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'b'); second = git(repo, 'rev-parse', 'HEAD')

    size = diff_size(repo, first, second, lambda path: path.endswith('.py'))
    text = git(repo, 'diff', first, second, '--', 'a.py')
    assert size == {'diff_loc': len(text.splitlines()), 'lines_of_changes': 3, 'diff_files': 1}   # README.md is not counted


def test_build_waits_for_matching_and_a_new_matching_voids_it(tmp_path):
    db = SeedDB(tmp_path / 'chain_seed.db')
    db.sync([transition('a'), transition('b')])
    assert db.todo(('build',)) == []
    matched = dict(assignments=[{'id': 'change_1', 'files': ['a.py', 'tests/test_a.py']}], unmatched=[])
    for key in 'ab':
        db.finish('extraction', key, SUCCESS, {}, changes=[{'id': 'change_1'}])
        db.finish('matching', key, SUCCESS, {}, **matched)
    assert sorted(db.todo(('build',))) == ['a', 'b'] and db.built('o/r') == []
    db.finish('build', 'a', SUCCESS, {'verified_by': 'harness'}, dockerfile='FROM ubuntu:22.04', run_tests='', rebuild='',
              test_files=['tests/test_a.py'], tests={'tests/test_a.py': 0}, reference=None)
    assert db.todo(('build',)) == ['b'] and db.built('o/r') == [('a', 'FROM ubuntu:22.04')]
    assert db.overview()['build'] == 1 and db.get('build', 'a')['test_files'] == ['tests/test_a.py']
    db.finish('matching', 'a', SUCCESS, {}, **matched)   # the files changed under the build: build again
    assert db.get('build', 'a')['status'] is None and sorted(db.todo(('build',))) == ['a', 'b']
