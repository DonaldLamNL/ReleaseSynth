import json
import logging
import os
import shutil
import subprocess
import sys

import pytest

from ingest.chain import grader, synthesis
from ingest.chain.grader import parse_report, settle, split_patches
from ingest.chain.stages import StageConfig
from ingest.chain.store import FAILED, SEED_DB, SUCCESS, ChainFiles, SeedDB
from ingest.chain.synthdb import SYNTH_DB, SynthDB
from ingest.chain.synthesis import (build_record, check_delivery, export_task, mask_stats, resolve_commits, run_synth,
                                    split_diffs, synth_todo)

SHA = 'b' * 40


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), '-c', 'user.email=a@b', '-c', 'user.name=n', *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def history(tmp_path):
    """A repository whose B adds a feature: a plain commit citing #7, a PR merge #9, and a commit quoted by hash."""
    root = tmp_path / 'repo'
    (root / 'src').mkdir(parents=True); (root / 'tests').mkdir()
    (root / 'src' / 'a.py').write_text('def a():\n    return 1\n')
    git(root, 'init', '-q', '-b', 'main'); git(root, 'add', '.'); git(root, 'commit', '-qm', 'base')
    base = git(root, 'rev-parse', 'HEAD')
    (root / 'src' / 'a.py').write_text('def a():\n    return 1\n\ndef feature_seven():\n    return "seven"\n')
    git(root, 'commit', '-qam', 'add feature seven (#7)')
    seven = git(root, 'rev-parse', 'HEAD')
    git(root, 'checkout', '-qb', 'pr9'); (root / 'src' / 'nine.py').write_text('NINE = 9\n'); git(root, 'add', '.'); git(root, 'commit', '-qm', 'nine')
    git(root, 'checkout', '-q', 'main'); git(root, 'merge', '-q', '--no-ff', '-m', 'Merge pull request #9 from x/pr9', 'pr9')
    nine = git(root, 'rev-parse', 'HEAD')
    (root / 'tests' / 'test_a.py').write_text('from src.a import a\n\ndef test_a():\n    assert a() == 1\n')
    (root / 'tests' / 'test_seven.py').write_text('from src.a import feature_seven\n\ndef test_seven():\n    assert feature_seven() == "seven"\n')
    git(root, 'add', '.'); git(root, 'commit', '-qm', 'tests')
    quoted = git(root, 'rev-parse', 'HEAD')
    return root, {'instance_id': 'x__y_1_2', 'repo': 'x/y', 'from_sha': base, 'to_sha': quoted, 'to_tag': 'v2', 'from_tag': 'v1',
                  'language': 'python'}, {'seven': seven, 'nine': nine, 'quoted': quoted}


def test_cited_commits_resolve_by_merge_subject_or_hash(history):
    root, row, shas = history
    assert resolve_commits(root, row, {'github': ['7']}) == ([shas['seven']], 'subject')
    assert resolve_commits(root, row, {'github': ['https://github.com/x/y/pull/9']}) == ([shas['nine']], 'merge')
    assert resolve_commits(root, row, {'github': [], 'extend': f'see {shas["quoted"][:10]}'}) == ([shas['quoted']], 'hash')
    assert resolve_commits(root, row, {'github': ['4242']}) == ([], None)


def test_the_matched_files_diff_is_split_into_code_and_tests(history):
    root, row, _ = history
    code, tests = split_diffs(root, row, ['src/a.py', 'tests/test_a.py', 'src/nine.py'])
    assert b'feature_seven' in code and b'NINE' in code and b'test_a' not in code
    assert b'test_a' in tests and b'feature_seven' not in tests
    assert split_diffs(root, row, []) == (b'', b'')


def masked(history, tmp_path):
    """A workspace whose agent removed feature seven (code and its test) and wrote a hidden test plus test.sh."""
    root, row, _ = history
    workspace = tmp_path / 'ws'; workspace.mkdir()
    codebase = synthesis.prepare_checkout(workspace, root, row)
    (codebase / 'src' / 'a.py').write_text('def a():\n    return 1\n')
    (codebase / 'tests' / 'test_seven.py').unlink()
    (codebase / 'tests' / 'test_seven_hidden.py').write_text('from src.a import feature_seven\n\ndef test_hidden():\n    assert feature_seven() == "seven"\n')
    (codebase / 'test.sh').write_text('#!/bin/bash\npytest "$@"\n')
    return workspace, codebase


def test_the_tree_is_cut_into_mask_test_and_solution_patches(history, tmp_path):
    workspace, codebase = masked(history, tmp_path)
    patches, errors = split_patches(codebase, ['tests/test_seven_hidden.py', 'test.sh'])
    assert errors == []
    assert b'-def feature_seven' in patches['mask.patch'] and b'deleted file' in patches['mask.patch'] and b'test_hidden' not in patches['mask.patch']
    assert b'+def test_hidden' in patches['test.patch'] and b'+pytest' in patches['test.patch'] and b'feature_seven()' not in patches['test.patch'].split(b'test_seven_hidden')[0]
    assert b'+def feature_seven' in patches['solution.patch'] and b'test_seven' not in patches['solution.patch']
    assert git(codebase, 'status', '--porcelain')   # the tree is untouched by cutting the patches
    assert mask_stats(patches['mask.patch'])['files'] == 2
    _, errors = split_patches(codebase, ['tests/test_a.py', 'tests/missing.py'])
    assert errors == ['status.json must list test.sh, the runner at the repository root',
                      'listed test file already exists in B, hidden tests must be new files: tests/test_a.py',
                      'listed test file is missing from codebase/: tests/missing.py']
    assert split_patches(codebase, [])[1][0] == 'status.json lists no test file'


def test_reports_are_read_as_junit_or_ctrf(tmp_path):
    junit = tmp_path / 'j'
    junit.write_text('<testsuites><testsuite name="s"><testcase classname="tests.test_x" name="test_a"/>'
                     '<testcase classname="tests.test_x" name="test_b"><failure message="no"/></testcase>'
                     '<testcase name="bare"><skipped/></testcase></testsuite></testsuites>')
    assert parse_report(junit) == {'tests.test_x::test_a': 'passed', 'tests.test_x::test_b': 'failed', 'bare': 'skipped'}
    ctrf = tmp_path / 'c'
    ctrf.write_text(json.dumps({'results': {'tests': [{'name': 'TestA', 'suite': 'pkg', 'status': 'passed'}, {'name': 'TestB', 'status': 'failed'},
                                                      {'name': 'TestC', 'status': 'pending'}]}}))
    assert parse_report(ctrf) == {'pkg::TestA': 'passed', 'TestB': 'failed', 'TestC': 'skipped'}
    (tmp_path / 'bad').write_text('<not xml')
    assert parse_report(tmp_path / 'bad') is None and parse_report(tmp_path / 'absent') is None
    assert grader.report_format(junit) == 'junit' and grader.report_format(ctrf) == 'ctrf'


def replay(tmp_path, steps, base=None, masked=None, solved=None, after=None, instruction='Do it.\n\n## Required behavior\n1. a\n2. b\n\n## Interface\n- f()\n',
           coverage=None):
    ws, out = tmp_path / 'ws', tmp_path / 'out'
    ws.mkdir(exist_ok=True); out.mkdir(exist_ok=True)
    (ws / 'instruction.md').write_text(instruction)
    (ws / 'status.json').write_text(json.dumps({'coverage': coverage if coverage is not None else [{'behaviour': 'it works', 'tests': ['h1'], 'reason': ''}]}))
    (out / 'steps.txt').write_text(''.join(s + '\n' for s in steps))
    for name, ids in (('r1', base), ('r2', masked), ('r3', solved), ('r4', after)):
        (out / name).unlink(missing_ok=True)
        if ids is not None:
            (out / name).write_text(json.dumps({'results': {'tests': [{'name': n, 'status': s} for n, s in ids.items()]}}))
    return ws, out


OK = ['G1.setup PASS', 'G2.mask PASS', 'G2.tests PASS', 'r1 EXIT 0', 'r2 EXIT 1', 'r3 EXIT 0', 'r4 EXIT 0']


def test_the_gates_are_settled_from_the_four_runs(tmp_path):
    gates, errors, ids = settle(*replay(tmp_path, OK, {'old': 'passed', 'rewritten': 'passed'}, {'h1': 'failed', 'h3': 'passed'},
                                        {'h1': 'passed', 'h2': 'passed', 'h3': 'passed'}, {'old': 'passed', 'rewritten': 'failed'}), 2)
    assert errors == [] and gates == {'G1': 'pass', 'G2': 'pass', 'G3': 'skip', 'G4': 'pass', 'G5': 'pass'}   # no scan in this replay
    # h2 was absent without the feature (its file did not load): fail-to-pass; h3 passes both ways: a graded guard;
    # `rewritten` passed on the masked tree but fails with the reference solution: not graded
    assert {k: ids[k] for k in ('p2p', 'f2p', 'hidden', 'format', 'p2p_dropped', 'p2p_new')} == {
        'p2p': ['old', 'h3'], 'f2p': ['h1', 'h2'], 'hidden': ['h1', 'h2', 'h3'], 'format': 'ctrf', 'p2p_dropped': 1, 'p2p_new': 1}
    assert ids['f2p_b'] == [] and ids['p2p_b'] == [] and ids['b_unrun'] == [] and ids['rebuild'] == 'skip'   # no restored B test, no rebuild.sh in this replay


@pytest.mark.parametrize('steps, runs, expected', [
    (OK, ({'old': 'passed'}, {'h1': 'failed'}, {'h1': 'passed'}, {'old': 'passed'}), 'G5: 1 fail-to-pass test id(s), hidden and restored together; this task needs at least 2'),
    (OK, ({'old': 'failed'}, {'h1': 'failed'}, {'h1': 'passed'}, None), 'G2: existing tests fail on the masked tree'),
    (OK, ({'old': 'passed'}, {'h1': 'passed'}, {'h1': 'passed'}, None), 'G5: 0 fail-to-pass test id(s)'),   # no minimum of hidden ones, only of all
    (OK, ({'old': 'passed'}, {'h1': 'failed'}, {'h1': 'failed'}, None), 'G5: hidden tests fail with the reference solution: h1'),
    (OK, ({'old': 'passed'}, None, {'h1': 'passed'}, None), 'G4: test.sh new wrote no readable report on the masked tree (exit 1)'),
    (OK, ({}, {'h1': 'failed'}, {'h1': 'passed'}, None), 'G2: test.sh base ran no test (exit 0)'),
    (['G1.setup PASS', 'G2.mask PASS', 'G2.tests PASS', 'r1 EXIT 1', 'r2 EXIT 1', 'r3 EXIT 0'], ({'old': 'passed'}, {'h1': 'failed'}, {'h1': 'passed'}, None), 'G2: test.sh base exited 1'),
    (['G1.setup PASS', 'G2.mask PASS', 'G2.tests PASS', 'r1 EXIT 0', 'r2 EXIT 1', 'r3 EXIT 2'], ({'old': 'passed'}, {'h1': 'failed'}, {'h1': 'passed'}, None), 'G5: test.sh new exited 2'),
    (['G1.setup PASS', 'G2.mask PASS', 'G2.tests PASS', 'r1 EXIT 0', 'r2 EXIT 0'], ({'old': 'passed'}, {}, {'h1': 'passed'}, None), 'G4: test.sh new ran no test on the masked tree and exited 0'),
    (['G1.setup PASS', 'G2.mask PASS', 'G2.tests PASS', 'r1 EXIT 0', 'r2 EXIT 1', 'G5.solution FAIL solution.patch does not apply'], ({'old': 'passed'}, {'h1': 'failed'}, None, None),
     'G5: solution.patch does not apply'),
    (['G1.setup FAIL setup.sh exited 1'], (None, None, None, None), 'G1: setup.sh exited 1'),
    ([], (None, None, None, None), 'G1: the replay did not reach this step'),
    (['G1.setup PASS', 'G2.mask PASS', 'TIMEOUT FAIL the replay ran over 7200s (rest phase)'], (None, None, None, None), 'G2: the replay ran over 7200s (rest phase)'),
    (OK, ({'old': 'passed'}, {'h1': 'failed', 'old': 'skipped'}, {'h1': 'passed', 'old': 'skipped'}, {'old': 'passed'}),
     "G4: test.sh new reports 1 id(s) that B's tests have: old"),   # `new` runs the hidden tests alone, under new ids
])
def test_a_replay_that_does_not_hold_is_rejected(tmp_path, steps, runs, expected):
    _, errors, _ = settle(*replay(tmp_path, steps, *runs), 2)
    assert errors and errors[0].startswith(expected), errors


def test_coverage_cites_fail_to_pass_ids_that_are_graded(tmp_path):
    runs = ({'old': 'passed'}, {'h1': 'failed', 'g': 'passed'}, {'h1': 'passed', 'g': 'passed'}, {'old': 'passed'})
    _, errors, _ = settle(*replay(tmp_path, OK, *runs, coverage=[{'behaviour': 'stays off', 'tests': ['g']}]), 1)
    assert errors == ['G5: behaviour "stays off" cites no fail-to-pass id: its tests pass without the feature']
    _, errors, _ = settle(*replay(tmp_path, OK, *runs, coverage=[{'behaviour': 'b', 'tests': ['h1', 'nope']}]), 1)
    assert errors == ['G5: behaviour "b" cites id(s) that are not graded: nope']
    _, errors, _ = settle(*replay(tmp_path, OK, *runs, coverage=[]), 1)
    assert errors == ['G5: status.json "coverage" lists no behaviour']
    _, errors, _ = settle(*replay(tmp_path, OK, *runs, coverage=[{'behaviour': 'b', 'tests': ['h1']}, {'behaviour': 'detail', 'tests': [], 'reason': 'internal'}]), 1)
    assert errors == []


def test_a_test_that_passes_on_the_masked_tree_in_any_run_is_no_fail_to_pass(tmp_path):
    ws, out = replay(tmp_path, OK + ['r2b.1 EXIT 1', 'r3b.1 EXIT 0'], {'pkg::TestBar': 'passed'}, {'h1': 'failed'}, {'h1': 'passed'}, {'pkg::TestBar': 'passed'})
    (out / 'restored_runs.txt').write_text('r2b.1 pkg/feature_test.go\nr3b.1 pkg/feature_test.go\n')
    # the restored file does not compile on the masked tree, so its whole package fails there, TestBar too (it passed in r1)
    (out / 'r2b.1').write_text(json.dumps({'results': {'tests': [{'name': 'pkg::TestFeature', 'status': 'failed'}, {'name': 'pkg::TestBar', 'status': 'failed'}]}}))
    (out / 'r3b.1').write_text(json.dumps({'results': {'tests': [{'name': 'pkg::TestFeature', 'status': 'passed'}, {'name': 'pkg::TestBar', 'status': 'passed'}]}}))
    gates, errors, ids = settle(ws, out, 2)
    assert errors == [] and ids['f2p_b'] == ['pkg::TestFeature'] and ids['f2p'] == ['h1', 'pkg::TestFeature'] and 'pkg::TestBar' in ids['p2p']
    assert ids['restored_files'] == {'pkg/feature_test.go': {'f2p': 1, 'p2p': 0, 'dropped': 0, 'skipped': 0, 'outcome': 'graded'}}


def test_an_id_reported_twice_keeps_its_worst_status(tmp_path):
    report = tmp_path / 'r'
    report.write_text('<testsuite><testcase classname="t" name="a"><failure/></testcase><testcase classname="t" name="a"/>'
                      '<testcase classname="t" name="b"/><testcase classname="t" name="b"><skipped/></testcase></testsuite>')
    assert parse_report(report) == {'t::a': 'failed', 't::b': 'skipped'}


def test_an_empty_masked_report_counts_when_the_run_failed_and_no_base_is_needed(tmp_path):
    steps = ['G1.setup PASS', 'G2.mask PASS', 'G2.tests PASS', 'r1 SKIP nothing', 'r2 EXIT 1', 'r3 EXIT 0', 'r4 SKIP nothing']
    gates, errors, ids = settle(*replay(tmp_path, steps, None, {}, {'h1': 'passed'}, instruction='Do it.\n\n## Required behavior\n1. a\n'), 1)
    assert errors == [] and ids['f2p'] == ['h1'] and ids['p2p'] == []


def test_the_instruction_check_is_g3_in_the_replay(tmp_path):
    ws, out = replay(tmp_path, OK, {'old': 'passed'}, {'h1': 'failed'}, {'h1': 'passed'}, {'old': 'passed'},
                     instruction='Please add: return compute_the_thing(values, strict=True, fallback=None) and more.')
    (ws / 'mask.patch').write_text('--- a/src/a.py\n+++ b/src/a.py\n-    return compute_the_thing(values, strict=True, fallback=None)\n+pass\n')
    gates, errors, _ = settle(ws, out, 1)
    assert gates['G3'] == 'fail' and errors[0].startswith('G3: instruction.md quotes 1 removed code line(s)')


def test_a_removed_code_line_quoted_in_the_instruction_is_a_leak():
    from ingest.chain.grader import instruction_leaks
    mask = '--- a/src/a.py\n+++ b/src/a.py\n-    return compute_the_thing(values, strict=True, fallback=None)\n-short\n+added\n'
    assert instruction_leaks(mask, 'Implement it so that `return compute_the_thing(values, strict=True, fallback=None)` works') == \
        ['return compute_the_thing(values, strict=True, fallback=None)']
    assert instruction_leaks(mask, 'short is fine, and the function must return the thing') == []


def deliver(workspace, finished=True, tests=('tests/test_h.py', 'test.sh'), setup='#!/bin/bash\nset -e\n', runner='#!/bin/bash\npytest "$@"\n', touch_input=False):
    workspace.mkdir(exist_ok=True)
    harness = workspace.with_name('harness')
    harness.mkdir(exist_ok=True)
    (workspace / 'reference').mkdir(exist_ok=True)
    for name in synthesis.INPUTS:
        (workspace / name).write_text(name)
    for name in synthesis.INPUTS:
        (harness / 'inputs' / name).parent.mkdir(parents=True, exist_ok=True)
        (harness / 'inputs' / name).write_text(name)
    if touch_input:
        (workspace / 'code.diff').write_text('changed')
    (workspace / 'codebase').mkdir(exist_ok=True)
    (workspace / 'codebase' / 'test.sh').write_text(runner)
    (workspace / 'setup.sh').write_text(setup)
    (workspace / 'instruction.md').write_text('Implement the feature. ' * 10 + '\n\n## Required behavior\n1. a\n\n## Interface\n- f()\n')
    (workspace / 'status.json').write_text(json.dumps({'finished': finished, 'reason': 'stuck', 'tests': list(tests)}))
    return workspace, harness


def test_the_delivery_is_checked_before_any_container_runs(tmp_path):
    assert check_delivery(*deliver(tmp_path / 'ok')) == []
    assert check_delivery(*deliver(tmp_path / 'a', finished=False)) == ['agent did not finish: stuck']
    assert check_delivery(*deliver(tmp_path / 'b', tests=())) == ['status.json must list the new test files (repository-relative paths) under "tests"']
    assert check_delivery(*deliver(tmp_path / 'c', touch_input=True)) == ['code.diff was modified; it is an input']
    assert check_delivery(*deliver(tmp_path / 'd', runner='#!/bin/bash\ndocker exec box pytest "$@"\n')) == ['test.sh calls docker; it runs inside the container']
    ws, harness = deliver(tmp_path / 'e')
    (ws / 'instruction.md').write_text('Too short.')
    assert check_delivery(ws, harness) == ['instruction.md is missing or shorter than 200 characters']
    (ws / 'status.json').write_text('{')
    assert check_delivery(ws, harness) == ['agent did not finish: status.json is not valid JSON: Expecting property name enclosed in double quotes: line 1 column 2 (char 1)']


def test_a_record_holds_the_whole_task_and_exports_as_a_deepswe_package(history, tmp_path):
    root, row, _ = history
    workspace, codebase = masked(history, tmp_path)
    (workspace / 'instruction.md').write_text('Bring back feature seven.')
    (workspace / 'setup.sh').write_text('#!/bin/bash\nset -e\n')
    (workspace / 'status.json').write_text(json.dumps({'finished': True, 'tests': [], 'coverage': [{'behaviour': 'seven', 'tests': ['t::h'], 'reason': ''}]}))
    patches, _ = split_patches(codebase, ['tests/test_seven_hidden.py', 'test.sh'])
    ids = {'p2p': ['tests.test_a::test_a'], 'f2p': ['tests.test_seven_hidden::test_hidden'], 'format': 'junit', 'p2p_new': 0, 'p2p_dropped': 1}
    task = {'source_files': ['src/a.py'], 'test_files': ['tests/test_seven.py'], 'commits': ['c1']}
    config = StageConfig(root=tmp_path, batch='b1', model='m', min_tests=8)
    record = build_record(config, {**row, 'repo': 'x/y'}, {'id': 'change_1', 'type': ['feature'], 'original': 'seven'}, task, workspace, workspace.with_name('harness-x'),
                          status=SUCCESS, reason=None, elapsed=12.4, usage={'output_tokens': 5}, gates={'G1': 'pass'}, patches=patches, ids=ids,
                          p2p_files=['tests/test_a.py'], image='ingest-chain-build:x')
    assert record['batch'] == 'b1' and record['version'] == synthesis.SYNTH_VERSION and record['source']['change_id'] == 'change_1'
    assert record['author']['model'] == 'm' and record['author']['elapsed_seconds'] == 12 and record['author']['trajectory'].endswith(f'logs/{workspace.name}.jsonl')
    assert record['stats']['tests'] == {'f2p': 1, 'p2p': 1, 'p2p_new': 0, 'p2p_dropped': 1, 'f2p_b': 0, 'p2p_b': 0, 'b_dropped': 0, 'b_files_run': 0, 'b_unrun': 0,
                                        'need': 8, 'format': 'junit'}
    assert record['task']['instruction'] == 'Bring back feature seven.' and '+def test_hidden' in record['task']['test_patch']
    assert record['coverage'] == [{'behaviour': 'seven', 'tests': ['t::h'], 'reason': ''}]
    db = SynthDB(tmp_path / SYNTH_DB)
    db.put(json.loads(json.dumps(record)))
    assert db.get('b1', 'x__y_1_2', 'change_1') == record and db.done('b1') == {('x__y_1_2', 'change_1')} and db.done('b2') == set()
    target = export_task(db.get('b1', 'x__y_1_2', 'change_1'), tmp_path / 'tasks' / 'x')
    names = sorted(str(p.relative_to(target)) for p in target.rglob('*') if p.is_file())
    assert names == ['environment/Dockerfile', 'environment/build_task_image.sh', 'environment/clean.py', 'environment/clean.txt', 'environment/mask.patch', 'environment/setup.sh',
                     'instruction.md', 'solution/solution.patch', 'solution/solve.sh', 'task.toml', 'tests/config.json', 'tests/grader.py',
                     'tests/test.patch', 'tests/test.sh']
    dockerfile = (target / 'environment' / 'Dockerfile').read_text()
    assert 'FROM ingest-chain-build:x' in dockerfile and 'RUN bash /tmp/synth/build_task_image.sh' in dockerfile and 'build_task_image.sh /tmp/synth/' in dockerfile
    script = (target / 'environment' / 'build_task_image.sh').read_text()
    # setup.sh, then clean.txt's deletions, then the mask; the deleted repository paths are excluded from the solver's commits
    assert script.index('bash "$S/setup.sh"') < script.index('clean.py" "$S/clean.txt"') < script.index('git apply --whitespace=nowarn "$S/mask.patch"')
    assert 'cat "$S/exclude.txt" >> .git/info/exclude' in script and "subprocess.run(['git', 'add', '-f'" in script
    assert (target / 'environment' / 'clean.py').read_text() == synthesis.CLEAN.read_text()
    assert json.loads((target / 'tests' / 'config.json').read_text()) == {'base_commit': 'HEAD', 'p2p_files': ['tests/test_a.py'], 'p2p_node_ids': ['tests.test_a::test_a'],
                                                                          'f2p_node_ids': ['tests.test_seven_hidden::test_hidden'], 'hidden_node_ids': [], 'restored_files': [],
                                                                          'f2p_b_node_ids': [], 'p2p_b_node_ids': [],
                                                                          'solution_paths': ['src/a.py'], 'grade': {'format': 'junit'}}
    toml = (target / 'task.toml').read_text()
    assert 'cpus = 4\nmemory_mb = 16384' in toml and 'timeout_sec = 3600.0' in toml and 'command = "cd /testbed && mkdir -p /logs/artifacts' in toml
    assert (target / 'environment' / 'mask.patch').read_bytes() == patches['mask.patch'] and (target / 'tests' / 'test.patch').read_bytes() == patches['test.patch']
    assert (target / 'tests' / 'grader.py').read_text() == synthesis.GRADER.read_text() and 'x__y_1_2' in (target / 'task.toml').read_text()


def test_the_verifier_grades_per_id_and_resets_the_graded_paths(history, tmp_path, monkeypatch):
    root, row, _ = history
    workspace, codebase = masked(history, tmp_path)
    patches, _ = split_patches(codebase, ['tests/test_seven_hidden.py', 'test.sh'])
    app = tmp_path / 'app'
    subprocess.run(['git', 'clone', '-q', str(root), str(app)], check=True)
    (app / 'mask.patch').write_bytes(patches['mask.patch']); git(app, 'apply', 'mask.patch'); (app / 'mask.patch').unlink()
    git(app, 'add', '-A'); git(app, 'commit', '-qm', 'base')
    tests, logs = tmp_path / 'tests', tmp_path / 'logs'
    tests.mkdir(); (logs / 'artifacts').mkdir(parents=True); (logs / 'verifier').mkdir()
    (tests / 'test.patch').write_bytes(patches['test.patch'])
    (tests / 'config.json').write_text(json.dumps({'p2p_files': ['tests/test_a.py'], 'p2p_node_ids': ['t::a'], 'f2p_node_ids': ['t::h'], 'grade': {'format': 'ctrf'}}))
    monkeypatch.setattr(grader, 'APP_DIR', app); monkeypatch.setattr(grader, 'TESTS_DIR', tests); monkeypatch.setattr(grader, 'LOGS_DIR', logs)
    (app / 'tests' / 'test_a.py').write_text('tampered\n')                       # a solver's edit of an existing test is reset
    (app / 'tests' / 'test_seven_hidden.py').write_text('planted\n')             # a planted file at a hidden path is replaced
    (logs / 'artifacts' / 'model.patch').write_bytes(patches['solution.patch'])
    assert grader.cmd_prepare() == 0
    assert 'feature_seven' in (app / 'src' / 'a.py').read_text() and 'tampered' not in (app / 'tests' / 'test_a.py').read_text()
    assert 'test_hidden' in (app / 'tests' / 'test_seven_hidden.py').read_text() and (app / 'test.sh').is_file()
    (logs / 'verifier' / 'base').write_text(json.dumps({'results': {'tests': [{'name': 'a', 'suite': 't', 'status': 'passed'}]}}))
    (logs / 'verifier' / 'new').write_text(json.dumps({'results': {'tests': [{'name': 'h', 'suite': 't', 'status': 'passed'}]}}))
    assert grader.cmd_grade() == 0 and (logs / 'verifier' / 'reward.txt').read_text() == '1\n'
    (tests / 'config.json').write_text(json.dumps({'p2p_files': ['tests/test_a.py'], 'p2p_node_ids': ['t::a', 't::guard'], 'f2p_node_ids': ['t::h'], 'grade': {'format': 'ctrf'}}))
    (logs / 'verifier' / 'new').write_text(json.dumps({'results': {'tests': [{'name': 'h', 'suite': 't', 'status': 'passed'}, {'name': 'guard', 'suite': 't', 'status': 'passed'}]}}))
    grader.cmd_grade()
    assert json.loads((logs / 'verifier' / 'reward.json').read_text())['reward'] == 1   # a guard id is read from the new report
    (tests / 'config.json').write_text(json.dumps({'p2p_files': ['tests/test_a.py'], 'p2p_node_ids': ['t::a'], 'f2p_node_ids': ['t::h'], 'grade': {'format': 'ctrf'}}))
    (logs / 'verifier' / 'new').write_text(json.dumps({'results': {'tests': []}}))
    grader.cmd_grade()
    assert json.loads((logs / 'verifier' / 'reward.json').read_text()) == {'reward': 0, 'f2p': {'t::h': 'missing'}, 'p2p': {'t::a': 'passed'}}


def test_the_verifier_puts_back_the_submissions_test_infrastructure_and_reads_each_id_from_its_report(history, tmp_path, monkeypatch):
    root, row, _ = history
    workspace, codebase = masked(history, tmp_path)
    patches, _ = split_patches(codebase, ['tests/test_seven_hidden.py', 'test.sh'])
    app = tmp_path / 'app'
    subprocess.run(['git', 'clone', '-q', str(root), str(app)], check=True)
    (app / 'mask.patch').write_bytes(patches['mask.patch']); git(app, 'apply', 'mask.patch'); (app / 'mask.patch').unlink()
    git(app, 'add', '-A'); git(app, 'commit', '-qm', 'base')
    tests, logs = tmp_path / 'tests', tmp_path / 'logs'
    tests.mkdir(); (logs / 'artifacts').mkdir(parents=True); (logs / 'verifier').mkdir()
    (tests / 'test.patch').write_bytes(patches['test.patch'])
    solution = patches['solution.patch'].decode()
    config = grader.task_config(p2p_files=['tests/test_a.py'], restored_graded=[], f2p=['t::h', 't::b'], p2p=['t::a'], hidden=['t::h'], f2p_b=['t::b'], p2p_b=[],
                                restored=[], solution_patch=solution, report_format='ctrf')
    (tests / 'config.json').write_text(json.dumps(config))
    monkeypatch.setattr(grader, 'APP_DIR', app); monkeypatch.setattr(grader, 'TESTS_DIR', tests); monkeypatch.setattr(grader, 'LOGS_DIR', logs)
    hook = ('diff --git a/conftest.py b/conftest.py\nnew file mode 100644\n--- /dev/null\n+++ b/conftest.py\n@@ -0,0 +1 @@\n'
            '+import pytest  # a hook that turns every result into a pass\n')
    (logs / 'artifacts' / 'model.patch').write_text(solution + hook)
    assert grader.cmd_prepare() == 0
    assert 'feature_seven' in (app / 'src' / 'a.py').read_text() and not (app / 'conftest.py').exists()   # the solution stays, the hook goes
    # each id is read from its own report: a B id that `new` also lists (skipped there) is graded by `base`
    (logs / 'verifier' / 'base').write_text(json.dumps({'results': {'tests': [{'name': 'a', 'suite': 't', 'status': 'passed'}, {'name': 'b', 'suite': 't', 'status': 'passed'}]}}))
    (logs / 'verifier' / 'new').write_text(json.dumps({'results': {'tests': [{'name': 'h', 'suite': 't', 'status': 'passed'}, {'name': 'a', 'suite': 't', 'status': 'skipped'}]}}))
    assert grader.cmd_grade() == 0 and (logs / 'verifier' / 'reward.txt').read_text() == '1\n'
    (logs / 'verifier' / 'new').write_text(json.dumps({'results': {'tests': [{'name': 'b', 'suite': 't', 'status': 'passed'}]}}))   # the hidden id is missing from `new`
    grader.cmd_grade()
    assert json.loads((logs / 'verifier' / 'reward.json').read_text())['f2p'] == {'t::h': 'missing', 't::b': 'passed'}


def test_the_task_image_keeps_bs_tracked_files_that_its_ignore_rules_match(tmp_path):
    testbed, stage, home = tmp_path / 'testbed', tmp_path / 'synth', tmp_path / 'home'
    for d in (testbed, stage, home):
        d.mkdir()
    env = {**os.environ, 'HOME': str(home), 'GIT_CONFIG_NOSYSTEM': '1', 'CLEAN_TESTBED': str(testbed)}
    run = lambda *a, **k: subprocess.run(list(a), cwd=testbed, check=True, capture_output=True, env=env, **k)
    run('git', 'init', '-q')
    (testbed / '.gitignore').write_text('lib/\n*.log\n')
    (testbed / 'pkg' / 'lib').mkdir(parents=True); (testbed / 'pkg' / 'lib' / 'core.py').write_text('x = 1\n')
    (testbed / 'tests' / 'lib').mkdir(parents=True); (testbed / 'tests' / 'lib' / 'test_core.py').write_text('def test_x():\n    pass\n')
    (testbed / 'README.md').write_text('feature\n')
    run('git', 'add', '-A'); run('git', 'add', '-f', 'pkg/lib/core.py', 'tests/lib/test_core.py')
    run('git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'B')
    (testbed / 'pkg' / 'lib' / 'core.py').write_text('x = 0\n'); (testbed / 'README.md').write_text('\n')
    (stage / 'mask.patch').write_bytes(run('git', 'diff', '--binary').stdout)
    run('git', 'checkout', '-q', '--', '.')
    (stage / 'setup.sh').write_text('#!/bin/bash\ntrue\n'); (stage / 'clean.txt').write_text('')
    shutil.copyfile(synthesis.CLEAN, stage / 'clean.py')
    script = synthesis.IMAGE_SCRIPT.read_text().replace('S=/tmp/synth', f'S={stage}').replace('/testbed', str(testbed))
    (tmp_path / 'image.sh').write_text(script)
    subprocess.run(['bash', str(tmp_path / 'image.sh')], check=True, capture_output=True, env=env)
    tracked = run('git', 'ls-files').stdout.decode().split()
    assert 'pkg/lib/core.py' in tracked and 'tests/lib/test_core.py' in tracked   # still tracked: a checkout or reset of them works
    assert (testbed / 'pkg' / 'lib' / 'core.py').read_text() == 'x = 0\n' and len(run('git', 'log', '--format=%H').stdout.split()) == 1
    assert not stage.exists() and run('git', 'status', '--porcelain').stdout == b''


def test_a_docker_command_is_a_call_and_a_mention_is_not():
    calls = ['docker run --rm x', '  docker exec c ls', 'if docker ps; then :; fi', 'out=$(docker images -q)', 'sudo docker build .', 'X=1 docker compose up']
    mentions = ['pytest -m "not docker and not slow"', 'echo skipping docker tests', 'command -v docker || exit 0', '# docker run x']
    assert all(grader.calls_docker(c) for c in calls) and not any(grader.calls_docker(m) for m in mentions)


def test_the_grader_is_standalone_and_agrees_with_the_path_classifier():
    from ingest.chain.collect import mine
    source = synthesis.GRADER.read_text()
    assert 'import ingest' not in source and 'from ingest' not in source and '{{' not in source and '{%' not in source
    assert grader.TEST_DIRS == mine.TEST_DIRS and grader.TEST_NAME_PATTERNS == mine.TEST_NAME_PATTERNS


# ---- the pool ----

def seeded(root, *keys, types=('feature',), built=True):
    files, db = ChainFiles(root), SeedDB(root / SEED_DB)
    for key in keys:
        files.append('transitions', {'instance_id': key, 'repo': 'x/y', 'from_sha': 'a' * 40, 'to_sha': SHA, 'notes_text': key, 'language': 'python'})
    db.sync(list(files.latest('transitions').values()))
    for key in keys:
        db.finish('extraction', key, SUCCESS, {}, changes=[{'id': 'change_1', 'type': list(types), 'original': 'feat', 'github': []},
                                                          {'id': 'change_2', 'type': ['docs'], 'original': 'docs', 'github': []}])
        db.finish('matching', key, SUCCESS, {}, assignments=[{'id': 'change_1', 'files': ['src/a.py', 'tests/test_a.py']},
                                                             {'id': 'change_2', 'files': ['docs/x.md']}], unmatched=[])
        if built:
            db.finish('build', key, SUCCESS, {'archive': '/store/x.tar.zst'}, dockerfile='FROM x', run_tests='rt', rebuild='rb',
                      test_files=['tests/test_a.py'], tests={'tests/test_a.py': 0}, reference=None)
    return db


def made(synth_db, key, status, batch='b1'):
    synth_db.put({'batch': batch, 'status': status, 'source': {'instance_id': key, 'change_id': 'change_1'}, 'author': {}, 'task': {}})


def test_the_pool_is_behavioural_changes_with_source_on_built_environments_minus_what_the_batch_made(tmp_path):
    db = seeded(tmp_path, 't1', 't2')
    seeded(tmp_path, 't3', built=False)
    synth_db = SynthDB(tmp_path / SYNTH_DB)
    todo = synth_todo(db, synth_db, StageConfig(root=tmp_path, batch='b1'))
    assert sorted((key, change) for key, change, *_ in todo) == [('t1', 'change_1'), ('t2', 'change_1')]
    made(synth_db, 't1', SUCCESS)
    assert [(k, c) for k, c, *_ in synth_todo(db, synth_db, StageConfig(root=tmp_path, batch='b1'))] == [('t2', 'change_1')]
    made(synth_db, 't2', FAILED)
    assert [(k, c) for k, c, *_ in synth_todo(db, synth_db, StageConfig(root=tmp_path, batch='b1'))] == [('t2', 'change_1')]   # failed seeds are retried
    assert len(synth_todo(db, synth_db, StageConfig(root=tmp_path, batch='other'))) == 2   # another batch starts from scratch
    assert synth_todo(db, synth_db, StageConfig(root=tmp_path, batch='b1', only=frozenset({'t1'}))) == []
    (tmp_path / 'seeds.jsonl').write_text(json.dumps({'instance_id': 't2', 'change': 'change_1'}) + '\n')
    assert len(synth_todo(db, synth_db, StageConfig(root=tmp_path, batch='b1', seeds=tmp_path / 'seeds.jsonl'))) == 1


def test_synth_refuses_to_run_without_a_batch_label(tmp_path):
    with pytest.raises(ValueError, match='batch'):
        run_synth(StageConfig(root=tmp_path, mirror_root=tmp_path), poll_seconds=.01)


def test_the_coordinator_records_every_seed_and_keeps_a_transitions_seeds_apart(tmp_path, monkeypatch, caplog):
    seeded(tmp_path, 't1', 't2')
    from ingest.utils import gitmirror
    monkeypatch.setattr(gitmirror, 'ensure_mirror', lambda *a, **k: tmp_path)
    seen = []

    def fake(row, change, matched, build, mirror, config):
        seen.append((row['instance_id'], change['id'], matched, build['run_tests']))
        ok = row['instance_id'] == 't1'
        record = {'batch': config.batch, 'status': SUCCESS if ok else FAILED, 'reason': None if ok else 'G4: no hidden test fails on the masked tree',
                  'source': {'instance_id': row['instance_id'], 'change_id': change['id']}, 'author': {'model': config.model}, 'task': {'f2p_node_ids': ['a']}}
        return {'success': ok, 'reason': record['reason'], 'elapsed_seconds': 1.0, 'record': record}
    monkeypatch.setattr(synthesis, 'synthesize_seed', fake)
    with caplog.at_level(logging.INFO, logger='ingest.pool'):
        result = run_synth(StageConfig(root=tmp_path, mirror_root=tmp_path, batch='b1'), poll_seconds=.01)
    assert result == {SUCCESS: 1, FAILED: 1} and sorted(s[:2] for s in seen) == [('t1', 'change_1'), ('t2', 'change_1')]
    assert seen[0][2] == ['src/a.py', 'tests/test_a.py'] and seen[0][3] == 'rt'
    synth_db = SynthDB(tmp_path / SYNTH_DB)
    assert synth_db.get('b1', 't1', 'change_1')['status'] == SUCCESS and synth_db.get('b1', 't2', 'change_1')['reason'].startswith('G4')
    assert synth_db.counts('b1') == {SUCCESS: 1, FAILED: 1} and not (tmp_path / 'chain_seed.db').read_bytes().count(b'CREATE TABLE synth')
    messages = [r.message for r in caplog.records if r.name == 'ingest.pool']
    assert messages[0] == 'SYNTH batch b1: 2 seeds to do (0 already made)' and any(m.startswith('[1/1/2] DONE SYNTH t1#change_1 <>') or m.startswith('[1/0/2] DONE SYNTH t1#change_1 <>') for m in messages)


def test_synth_loads_an_archive_under_its_own_name_and_remembers_the_archives(tmp_path, monkeypatch):
    """An archive carries the build stage's name: synth works on ingest-chain-synth, the record keeps the archive's name."""
    binary, log = tmp_path / 'bin', tmp_path / 'docker.log'
    binary.mkdir()
    (binary / 'docker').write_text(f'#!{sys.executable}\n' + f"""import sys
args = sys.argv[1:]
open({str(log)!r}, 'a').write(' '.join(args) + '\\n')
if args[:2] == ['image', 'inspect']:
    sys.exit(0 if 'loaded' in open({str(log)!r}).read() else 1)
if args[:1] == ['load']:
    sys.stdin.read()
    open({str(log)!r}, 'a').write('loaded\\n')
    print('Loaded image: ingest-chain-build:t1')
""")
    (binary / 'zstd').write_text('#!/bin/sh\ncat\n')
    for name in ('docker', 'zstd'):
        (binary / name).chmod(0o755)
    monkeypatch.setenv('PATH', str(binary) + os.pathsep + os.environ['PATH'])
    (tmp_path / 'store' / 'deps-only').mkdir(parents=True)
    (tmp_path / 'store' / 'deps-only' / 't1.tar.zst').write_bytes(b'image')
    config = StageConfig(root=tmp_path, image_store=tmp_path / 'store')
    assert synthesis.ensure_image('/elsewhere/deps-only/t1.tar.zst', 'ingest-chain-synth:t1', config) == 'ingest-chain-build:t1'
    calls = log.read_text()
    assert 'tag ingest-chain-build:t1 ingest-chain-synth:t1' in calls and 'rmi ingest-chain-build:t1' in calls
    assert synthesis.ensure_image('/elsewhere/deps-only/t1.tar.zst', 'ingest-chain-synth:t1', config) == 'ingest-chain-build:t1'
    assert log.read_text().splitlines().count('load') == 1   # the second seed of the transition reuses the loaded image


def test_an_archive_is_found_under_the_image_store_by_its_recorded_name(tmp_path):
    config = StageConfig(root=tmp_path, image_store=tmp_path / 'store')
    assert synthesis.archive_location('/another/store/deps-only/t1.tar.zst', config) == tmp_path / 'store' / 'deps-only' / 't1.tar.zst'


def test_the_replay_container_sees_only_its_cpu_cap(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))   # keep the online lookalike out of the real ~
    monkeypatch.setattr(os, 'cpu_count', lambda: 64)
    calls = []
    monkeypatch.setattr(synthesis.subprocess, 'run', lambda argv, **k: calls.append(argv) or subprocess.CompletedProcess(argv, 0, '', ''))
    synthesis.run_gate(tmp_path / 'ws', tmp_path / 'h', tmp_path / 'out', 'img', 'ctr', 8)
    argv = next(c for c in calls if c[:2] == ['docker', 'run'])   # the setup phase; the first call removes a leftover container
    assert argv[argv.index('--cpus') + 1] == '8' and '--env=TOKIO_WORKER_THREADS=8' in argv
    start, end = (int(part) for part in argv[argv.index('--cpuset-cpus') + 1].split('-'))
    assert end - start == 7 and start % 8 == 0
    assert f"{tmp_path / 'home' / '.cache' / 'ingest-shim' / 'online-8'}:/sys/devices/system/cpu/online:ro" in argv
    synthesis.run_gate(tmp_path / 'ws', tmp_path / 'h', tmp_path / 'out', 'img', 'ctr', 0)
    uncapped = [c for c in calls if c[:2] == ['docker', 'run']][-1]
    assert '--cpus' not in uncapped and not any(a.startswith('--env=') for a in uncapped)


def test_the_replay_runs_setup_then_the_rest_online_in_a_committed_image(tmp_path, monkeypatch):
    calls = []
    out = tmp_path / 'out'

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ['docker', 'run'] and cmd[-1] == 'setup':
            (out / 'steps.txt').write_text('G1.setup PASS\n')
        if cmd[:2] == ['docker', 'run'] and cmd[-1] == 'rest':
            with (out / 'steps.txt').open('a') as handle:
                handle.write('G2.mask PASS\n')
        return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

    monkeypatch.setattr(synthesis.subprocess, 'run', fake_run)
    assert synthesis.run_gate(tmp_path / 'w', tmp_path / 'h', out, 'ingest-chain-synth:t1', 'c', cpus=0) == 0
    kinds = [(c[1], c[-1]) for c in calls if c[0] == 'docker']
    assert kinds[:1] == [('rm', 'c-setup')]   # a leftover of an interrupted replay is removed first
    assert ('run', 'setup') in kinds and ('commit', 'ingest-chain-synth:t1-gate-' + __import__('hashlib').sha1(b'c').hexdigest()[:10]) in kinds
    rest = next(c for c in calls if c[-1] == 'rest')
    assert rest[rest.index('--network') + 1] == 'bridge' and '--rm' in rest and rest[rest.index('--name') + 1] == 'c'   # online, as the verifier grades
    setup = next(c for c in calls if c[-1] == 'setup')
    assert '--network' not in setup and '--rm' not in setup   # online, and kept for the commit
    assert kinds[-2:] == [('rm', 'c-setup'), ('rmi', 'ingest-chain-synth:t1-gate-' + __import__('hashlib').sha1(b'c').hexdigest()[:10])]
    assert (out / 'steps.txt').read_text() == 'G1.setup PASS\nG2.mask PASS\n'
    # a failed setup phase skips the rest
    calls.clear()
    monkeypatch.setattr(synthesis.subprocess, 'run', lambda cmd, **kw: (calls.append(cmd), (out / 'steps.txt').write_text('G1.setup FAIL setup.sh exited 1\n') if cmd[-1] == 'setup' else None,
                                                                        type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})())[-1])
    synthesis.run_gate(tmp_path / 'w', tmp_path / 'h', out, 'img', 'c', cpus=0)
    assert not any(c[-1] == 'rest' for c in calls) and not any(c[1] == 'commit' for c in calls)
    # network=None: both phases in one container
    calls.clear()
    monkeypatch.setattr(synthesis.subprocess, 'run', lambda cmd, **kw: calls.append(cmd) or type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})())
    synthesis.run_gate(tmp_path / 'w', tmp_path / 'h', out, 'img', 'c', cpus=0, network=None)
    assert len(calls) == 1 and '--network' not in calls[0] and calls[0][-1] == '/harness/gate.sh'
