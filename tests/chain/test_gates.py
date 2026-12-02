"""Restored B tests in the gates: graded with the hidden ones, rebuild steps, per-file runs, rebuild.sh exported."""
import json
from pathlib import Path

import pytest

from ingest.chain.grader import cmd_split, settle
from ingest.chain.store import SUCCESS
from ingest.chain.synthesis import export_task
from tests.chain.test_restore_tests import git, mask_the_tree, repo  # noqa: F401  (fixture)


def junit(path: Path, cases: dict[str, str]) -> None:
    body = ''.join(f'<testcase classname="t" name="{n}">{"<failure/>" if s == "failed" else "<skipped/>" if s == "skipped" else ""}</testcase>' for n, s in cases.items())
    path.write_text(f'<testsuite>{body}</testsuite>')


def write_out(out: Path, steps: list[str], reports: dict[str, dict[str, str]], runs: list[str]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / 'steps.txt').write_text(''.join(s + '\n' for s in steps))
    (out / 'restored_runs.txt').write_text(''.join(r + '\n' for r in runs))
    for slot, cases in reports.items():
        junit(out / slot, cases)
        (out / f'{slot}.log').write_text('')


def coverage(ws: Path, *ids: str) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    (ws / 'status.json').write_text(json.dumps({'coverage': [{'behaviour': 'the feature', 'tests': list(ids), 'reason': ''}]}))


def test_settle_grades_restored_b_tests_per_file_and_records_each_files_outcome(tmp_path):
    out = tmp_path / 'out'
    coverage(tmp_path / 'w', 't::hid')
    write_out(out, ['G1.setup PASS', 'G2.mask PASS', 'G2.build PASS', 'G2.tests PASS', 'G4.restore PASS restored 3 test path(s) from B', 'r1 EXIT 0', 'r2 EXIT 1',
                    'r2b.1 EXIT 1', 'r2b.2 EXIT 0', 'r2b.3 EXIT 0', 'G5.build PASS', 'r3 EXIT 0', 'r3b.1 EXIT 0', 'r3b.2 EXIT 1', 'r3b.3 EXIT 0', 'r4 EXIT 0'],
              {'r1': {'old': 'passed'}, 'r4': {'old': 'passed'},
               'r2': {'hid': 'failed', 'guard': 'passed'}, 'r3': {'hid': 'passed', 'guard': 'passed'},
               'r2b.1': {'b_feature': 'failed', 'b_other': 'passed', 'b_skip': 'skipped'},          # tests/test_a.py on the masked tree
               'r3b.1': {'b_feature': 'passed', 'b_other': 'passed', 'b_skip': 'skipped'},          # with the solution
               'r2b.2': {'b_flaky': 'passed', 'b_integration': 'failed'}, 'r3b.2': {'b_flaky': 'failed', 'b_integration': 'failed'}},
              ['r2b.1 tests/test_a.py', 'r2b.2 tests/test_b.py', 'r2b.3 tests/test_c.py'])   # test_c.py: the runner wrote no report
    gates, errors, ids = settle(tmp_path / 'w', out, min_tests=1)
    assert errors == [] and gates == {'G1': 'pass', 'G2': 'pass', 'G3': 'skip', 'G4': 'pass', 'G5': 'pass'}
    assert ids['f2p'] == ['t::b_feature', 't::hid'] and ids['f2p_b'] == ['t::b_feature'] and ids['hidden'] == ['t::guard', 't::hid']
    assert ids['p2p_b'] == ['t::b_other'] and ids['p2p'] == ['t::old', 't::guard', 't::b_other']
    assert ids['b_dropped'] == 2 and ids['b_unrun'] == ['tests/test_c.py'] and ids['b_files_run'] == 3 and ids['rebuild'] == 'pass'
    assert ids['restored_graded'] == ['tests/test_a.py'] and ids['restored_files'] == {
        'tests/test_a.py': {'f2p': 1, 'p2p': 1, 'dropped': 0, 'skipped': 1, 'outcome': 'graded'},
        'tests/test_b.py': {'f2p': 0, 'p2p': 0, 'dropped': 2, 'skipped': 0, 'outcome': 'fails with the solution'},
        'tests/test_c.py': {'f2p': 0, 'p2p': 0, 'dropped': 0, 'skipped': 0, 'outcome': 'no report with the solution'}}
    # the floor counts hidden and restored fail-to-pass ids together
    gates, errors, ids = settle(tmp_path / 'w', out, min_tests=2)
    assert errors == [] and len(ids['f2p']) == 2
    assert settle(tmp_path / 'w', out, min_tests=3)[1] == ['G5: 2 fail-to-pass test id(s), hidden and restored together; this task needs at least 3']


def test_settle_fails_on_a_broken_rebuild_or_restoration(tmp_path):
    out = tmp_path / 'out'
    write_out(out, ['G1.setup PASS', 'G2.mask PASS', 'G2.build FAIL rebuild.sh exited 2 on the masked tree: error'], {}, [])
    gates, errors, _ = settle(tmp_path / 'w', out, 8)
    assert gates == {'G1': 'pass', 'G2': 'fail'} and errors == ['G2: rebuild.sh exited 2 on the masked tree: error']
    write_out(out, ['G1.setup PASS', 'G2.mask PASS', 'G2.tests PASS', 'r1 SKIP none', 'r2 EXIT 1', 'G4.restore FAIL the B tests do not restore on the masked tree: x'],
              {'r2': {'hid': 'failed'}}, [])
    assert settle(tmp_path / 'w', out, 8)[1] == ['G4: the B tests do not restore on the masked tree: x']
    write_out(out, ['G1.setup PASS', 'G2.mask PASS', 'G2.tests PASS', 'G4.restore SKIP no B test to restore', 'G2.build SKIP no rebuild.sh', 'r1 SKIP none', 'r2 EXIT 1',
                    'r2b SKIP none', 'G5.build FAIL rebuild.sh exited 1 with the reference solution: boom'], {'r2': {'hid': 'failed'}}, [])
    gates, errors, _ = settle(tmp_path / 'w', out, 8)
    assert errors == ['G5: rebuild.sh exited 1 with the reference solution: boom'] and gates['G4'] == 'pass'
    write_out(out, ['G1.setup FAIL setup.sh produced build output from B (it belongs to rebuild.sh): dist/x.js'], {}, [])
    assert settle(tmp_path / 'w', out, 8)[1] == ['G1: setup.sh produced build output from B (it belongs to rebuild.sh): dist/x.js']
    write_out(out, ['G1.setup PASS', 'G1.clean FAIL clean.txt lists a test file: tests/t.py'], {}, [])
    assert settle(tmp_path / 'w', out, 8)[1] == ['G1: clean.txt lists a test file: tests/t.py']


def test_split_rejects_an_unlisted_new_test_file_and_runs_only_restored_test_files(repo, tmp_path):
    mask_the_tree(repo)
    git(repo, 'reset', '-q')   # the agent's tree stays masked; status.json lists its hidden tests
    (repo / 'tests' / 'test_hidden.py').write_text('def test_hidden():\n    pass\n')
    (repo / 'test.sh').write_text('#!/bin/bash\n')
    workspace = repo.parent
    (workspace / 'status.json').write_text(json.dumps({'tests': ['tests/test_hidden.py', 'test.sh']}))
    (workspace / 'codebase').symlink_to(repo)
    assert cmd_split(workspace) == 1   # tests/test_added_unlisted.py would stay in the solver's tree, ungraded
    (repo / 'tests' / 'test_added_unlisted.py').unlink()
    assert cmd_split(workspace) == 0
    restored = (workspace / 'restored.txt').read_text().split()
    run = (workspace / 'restored_run.txt').read_text().split()
    assert sorted(restored) == ['tests/fixtures/data.bin', 'tests/no_newline_test.py', 'tests/run.sh', 'tests/test_divide.py', 'tests/test_zero_only.py']
    assert sorted(run) == ['tests/no_newline_test.py', 'tests/test_divide.py', 'tests/test_zero_only.py']   # run.sh (a helper) and the fixture only come back
    assert 'tests/test_hidden.py' in (workspace / 'test.patch').read_text() and 'tests/test_hidden.py' not in restored
    harness = tmp_path / 'harness'
    harness.mkdir()
    (harness / 'build_tests.txt').write_text('tests/run.sh\n')   # a file the build ran as a test is one
    assert cmd_split(workspace, harness) == 0 and 'tests/run.sh' in (workspace / 'restored_run.txt').read_text().split()


def test_export_ships_rebuild_and_lists_the_restored_files_for_the_verifier(tmp_path):
    record = {'batch': 'b9', 'status': SUCCESS, 'reason': None, 'source': {'instance_id': 't1', 'change_id': 'c1'}, 'author': {'model': 'm'},
              'task': {'mask_patch': 'diff --git a/x b/x\n-old\n', 'test_patch': 'diff --git a/test.sh b/test.sh\n+#!/bin/bash\n',
                       'f2p_node_ids': ['t::a', 't::b'], 'p2p_node_ids': ['t::p'], 'p2p_files': ['tests/test_a.py', 'tests/test_b.py']},
              'stats': {'tests': {'f2p': 2, 'p2p': 1}}}
    record['source'].update(repo='acme/t1', to_sha='b' * 40, language='python')
    record['task'].update(instruction='do it', setup_sh='#!/bin/bash\n', solution_patch='', image='ingest-chain-build:t1', report_format='junit')
    record['task'].update(mask_patch='diff --git a/tests/test_a.py b/tests/test_a.py\n--- a/tests/test_a.py\n+++ b/tests/test_a.py\n@@ -1 +1 @@\n-old\n+new\n'
                                     'diff --git a/tests/data.toml b/tests/data.toml\n--- a/tests/data.toml\n+++ b/tests/data.toml\n@@ -1 +1 @@\n-a\n+b\n',
                          restored_test_files=['tests/test_a.py', 'tests/data.toml'], p2p_files=['tests/test_z.py'],
                          f2p_b_node_ids=['t::b'], p2p_b_node_ids=[])
    target = export_task(record, tmp_path / 'task', rebuild='#!/bin/bash\nmake\n')
    assert (target / 'tests' / 'rebuild.sh').read_text() == '#!/bin/bash\nmake\n'
    config = json.loads((target / 'tests' / 'config.json').read_text())
    assert config['p2p_files'] == ['tests/test_z.py', 'tests/test_a.py']   # the restored test file runs in `base`; the fixture is restored, not run
    assert config['restored_files'] == ['tests/test_a.py', 'tests/data.toml'] and config['f2p_b_node_ids'] == ['t::b']
    assert 'rebuild.sh' in (target / 'tests' / 'test.sh').read_text()
    plain = export_task(record, tmp_path / 'task2')
    assert not (plain / 'tests' / 'rebuild.sh').exists()

def test_export_only_listed_keys_once_across_batches(tmp_path, monkeypatch):
    from ingest.chain import synthesis
    from ingest.chain.synthesis import export_tasks, read_export_keys
    records = {'b1': [{'source': {'instance_id': 'r__1_2', 'change_id': 'change_1'}, 'task': {'test_patch': 'x'}},
                      {'source': {'instance_id': 'r__1_2', 'change_id': 'change_2'}, 'task': {'test_patch': 'x'}}],
               'b2': [{'source': {'instance_id': 'r__1_2', 'change_id': 'change_1'}, 'task': {'test_patch': 'x'}},
                      {'source': {'instance_id': 'r__1_2', 'change_id': 'change_3'}, 'task': {'test_patch': 'x'}}]}

    class Db:
        def records(self, batch, status):
            return records[batch]
    exported = []
    monkeypatch.setattr(synthesis, 'export_task', lambda record, target, rebuild=None: exported.append((target.name, record)))
    keys = tmp_path / 'keys.tsv'
    keys.write_text('batch\tinstance_id\tchange_id\tnote\nb2\tr__1_2\tchange_1\tx\nb1\tr__1_2\tchange_2\ty\n')
    assert read_export_keys(keys) == {'b2': {('r__1_2', 'change_1')}, 'b1': {('r__1_2', 'change_2')}}
    assert export_tasks(Db(), 'b2,b1', tmp_path / 'out', only=read_export_keys(keys)) == 2
    assert sorted(name for name, _ in exported) == ['r__1_2__change_1', 'r__1_2__change_2']
    exported.clear()
    plain = tmp_path / 'keys.txt'
    plain.write_text('r__1_2__change_1\n# comment\nr__1_2__change_3\n')
    assert export_tasks(Db(), 'b1,b2', tmp_path / 'out2', only=read_export_keys(plain)) == 2   # change_1 from b1 once, change_3 from b2
    assert [name for name, _ in exported] == ['r__1_2__change_1', 'r__1_2__change_3']
    assert export_tasks(Db(), 'b1,b2', tmp_path / 'out3') == 3   # no filter: every key once, first batch wins


def test_restored_files_run_only_when_they_are_test_files():
    from ingest.chain.grader import restore_lists
    def edit(path, lines):
        return f'diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,2 +1,1 @@\n' + ''.join(f'-{l}\n' for l in lines) + ' keep\n'
    mask = (edit('pkg/testing/helpers.go', ['func helper() {}']) + edit('pkg/testing/feature.go', ['func TestFeature(t *testing.T) {']) +
            edit('web/__tests__/util.js', ['export const x = 1']) + edit('web/__tests__/widget.js', ["it('renders', () => {"]) +
            edit('tests/conftest.py', ['def fixture_a(): pass']) + edit('tests/FooTest.java', ['void x() {}']) + edit('tests/data.json', ['{}']))
    restored, run = restore_lists(mask)
    assert sorted(restored) == ['pkg/testing/feature.go', 'pkg/testing/helpers.go', 'tests/FooTest.java', 'tests/conftest.py', 'tests/data.json',
                                'web/__tests__/util.js', 'web/__tests__/widget.js']
    assert sorted(run) == ['pkg/testing/feature.go', 'tests/FooTest.java', 'web/__tests__/util.js', 'web/__tests__/widget.js']   # helpers and data come back, unrun
    assert 'pkg/testing/helpers.go' in restore_lists(mask, {'pkg/testing/helpers.go'})[1]   # the build ran it as a test
    assert 'tests/data.json' in restore_lists(mask, {'tests/data.json'})[1]   # whatever its suffix
    named = (edit('tests/admin_views/tests.py', ['        self.assertEqual(r.status_code, 302)']) + edit('src/__tests__/parser.js', ["    expect(p).toBe(1);"]) +
             edit('src/test/java/org/x/TestParser.java', ['        assertEquals(1, p);']) + edit('Tests/CoreTests/ParserTests.swift', ['        XCTAssertEqual(p, 1)']) +
             edit('src/__tests__/fixtures/input.js', ['export default 1']) + edit('test/widget_test.dart', ['    expect(w, 1);']))
    assert sorted(restore_lists(named)[1]) == ['Tests/CoreTests/ParserTests.swift', 'src/__tests__/parser.js', 'src/test/java/org/x/TestParser.java',
                                               'test/widget_test.dart', 'tests/admin_views/tests.py']   # assertion-only edits, run by their names


def test_the_shipped_test_patch_is_the_hidden_tests_then_the_gates_restoration(tmp_path):
    from ingest.chain import grader
    assert grader.join_tests(b'H', b'E\n') == b'H\nE\n' and grader.join_tests(b'H\n', b'') == b'H\n' and grader.join_tests(b'', b'E') == b'E'
    reward, log = tmp_path / 'reward.json', tmp_path / 'verify.log'
    reward.write_text(json.dumps({'reward': 0, 'f2p': {'t::a': 'passed', 't::b': 'missing'}, 'p2p': {'t::c': 'failed'}}))
    log.write_text('collected 3 items\n')
    import contextlib, io
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        grader.cmd_explain(reward, log)
    assert buffer.getvalue().startswith('the shipped verifier fails 2 graded id(s) with the reference solution: t::b (missing), t::c (failed)')


def test_check_sh_and_the_last_step_are_valid_shell(tmp_path):
    import subprocess
    from ingest.chain.prompts import render_template
    from ingest.chain.synthesis import FINAL, GRADER, check_kit
    text = render_template('synth_check.sh.j2', grader_source=GRADER.read_text(), from_sha='a', to_sha='b', repository='o/r', memory='16g', verifier_timeout=3600,
                         image_tag='ingest-chain-synth:x', container='c', workspace='/w', harness='/h', min_tests=10, **check_kit('#!/bin/bash\nmake -j4\n'))
    (tmp_path / 'check.sh').write_text(text)
    assert 'final.sh' in text and '--memory 16g' in text and 'delivery' in text
    # the agent's container mounts only the workspace: G6 runs from check.sh's own copies, not the harness directory
    assert 'H="$KIT"' in text and 'bash "$KIT/final.sh"' in text and '"$H/final.sh"' not in text and 'make -j4' in text
    for name in ('final.sh', 'build_task_image.sh', 'verify.sh', 'solve.sh', 'clean.py', 'rebuild.sh', 'collect.sh'):
        assert f'cat > "$KIT/{name}"' in text
    for script in (tmp_path / 'check.sh', FINAL):
        assert subprocess.run(['bash', '-n', str(script)], capture_output=True).returncode == 0


def test_the_hidden_tests_meet_the_masked_tree_with_bs_tests_restored():
    from ingest.chain.synthesis import PROMPTS
    gate = (PROMPTS / 'synth_gate.sh').read_text()
    assert gate.index('restore || exit 0') < gate.index('run r2 new') < gate.index('run_restored r2b')   # a fixture the mask removed is no feature


GOOD_STEPS = ['G1.setup PASS', 'G2.mask PASS', 'G2.build PASS', 'G2.tests PASS', 'r1 EXIT 0', 'G4.restore PASS restored 1 test path(s) from B', 'r2 EXIT 1',
              'r2b.1 EXIT 1', 'G5.build PASS', 'r3 EXIT 0', 'r3b.1 EXIT 0', 'r4 EXIT 0']
GOOD_REPORTS = {'r1': {f'old{i}': 'passed' for i in range(5)}, 'r4': {f'old{i}': 'passed' for i in range(5)},
                'r2': {f'hid{i}': 'failed' for i in range(10)}, 'r3': {f'hid{i}': 'passed' for i in range(10)},
                'r2b.1': {'b_feature': 'failed'}, 'r3b.1': {'b_feature': 'passed'}}


@pytest.mark.parametrize('steps, drop, error', [
    (GOOD_STEPS[:-1] + ['TIMEOUT FAIL the replay ran over 7200s'], 'r4', 'G5: the replay ran over 7200s'),   # killed while r4 ran
    (GOOD_STEPS, 'r4', 'G5: test.sh base wrote no readable report with the reference solution'),           # r4 ran, no report (an OOM kill)
    (GOOD_STEPS[:-2] + ['TIMEOUT FAIL the replay ran over 7200s'], 'r3b.1', 'G5: the replay ran over 7200s'),
])
def test_a_replay_that_never_ran_bs_tests_with_the_solution_fails(tmp_path, steps, drop, error):
    out = tmp_path / 'out'
    coverage(tmp_path / 'w', 't::hid0')
    write_out(out, steps, {k: v for k, v in GOOD_REPORTS.items() if k != drop}, ['r2b.1 tests/test_a.py', 'r3b.1 tests/test_a.py'])
    gates, errors, ids = settle(tmp_path / 'w', out, 10)
    assert gates.get('G5') == 'fail' and errors[0].startswith(error), errors
    write_out(out, GOOD_STEPS, GOOD_REPORTS, ['r2b.1 tests/test_a.py', 'r3b.1 tests/test_a.py'])
    gates, errors, ids = settle(tmp_path / 'w', out, 10)
    assert gates['G5'] == 'pass' and len(ids['p2p']) == 5 and ids['f2p_b'] == ['t::b_feature'], errors


def test_an_id_only_a_failed_build_reports_is_not_shared_with_bs_tests(tmp_path):
    out = tmp_path / 'out'
    coverage(tmp_path / 'w', 't::hid0')
    reports = {**GOOD_REPORTS, 'r2': {'TestMain': 'failed'}, 'r2b.1': {'TestMain': 'failed'}}   # Go: neither package compiles without the feature
    write_out(out, GOOD_STEPS, reports, ['r2b.1 pkg/feature_test.go', 'r3b.1 pkg/feature_test.go'])
    gates, errors, ids = settle(tmp_path / 'w', out, 10)
    assert gates['G4'] == 'pass' and gates['G5'] == 'pass', errors
    reports['r3'] = {**reports['r3'], 'b_feature': 'passed'}   # a hidden test under the name of one of B's: graded twice
    write_out(out, GOOD_STEPS, reports, ['r2b.1 pkg/feature_test.go', 'r3b.1 pkg/feature_test.go'])
    gates, errors, ids = settle(tmp_path / 'w', out, 10)
    assert gates['G4'] == 'fail' and "that B's tests have: t::b_feature" in errors[0]


def test_an_id_that_passed_once_on_the_masked_tree_is_not_fail_to_pass(tmp_path):
    out = tmp_path / 'out'
    coverage(tmp_path / 'w', 't::hid0')
    steps = GOOD_STEPS[:8] + ['r2b.2 EXIT 1'] + GOOD_STEPS[8:11] + ['r3b.2 EXIT 0', 'r4 EXIT 0']
    reports = {**GOOD_REPORTS, 'r2b.1': {'parse': 'passed'}, 'r2b.2': {'parse': 'failed', 'b_feature': 'failed'},   # one title in two files
               'r3b.1': {'parse': 'passed'}, 'r3b.2': {'parse': 'passed', 'b_feature': 'passed'}}
    write_out(out, steps, reports, ['r2b.1 a.test.js', 'r2b.2 b.test.js', 'r3b.1 a.test.js', 'r3b.2 b.test.js'])
    gates, errors, ids = settle(tmp_path / 'w', out, 10)
    assert gates['G5'] == 'pass' and ids['f2p_b'] == ['t::b_feature'] and 't::parse' not in ids['p2p_b'], errors


def test_split_rejects_a_mask_deleting_a_file_the_ignore_rules_match(repo):
    (repo / '.gitignore').write_text('gen/\n')
    (repo / 'gen').mkdir()
    (repo / 'gen' / 'feature.py').write_text('def feature():\n    return 42\n')
    git(repo, 'add', '-A')
    git(repo, 'add', '-f', 'gen/feature.py')   # B tracks it in spite of the rule
    git(repo, 'commit', '-qm', 'tracked under an ignore rule')
    (repo / 'gen' / 'feature.py').unlink()     # the mask deletes it; a solver re-creates it and `git add -A` leaves it out
    (repo / 'tests' / 'test_hidden.py').write_text('def test_hidden():\n    pass\n')
    (repo / 'test.sh').write_text('#!/bin/bash\n')
    workspace = repo.parent
    (workspace / 'status.json').write_text(json.dumps({'tests': ['tests/test_hidden.py', 'test.sh']}))
    (workspace / 'codebase').symlink_to(repo)
    assert cmd_split(workspace) == 1
    (repo / '.gitignore').write_text('')       # the mask stops ignoring it: a solver's commit takes it
    assert cmd_split(workspace) == 0


def test_the_reference_solution_is_committed_as_a_solver_commits_it():
    from ingest.chain.synthesis import PROMPTS
    solve = (PROMPTS / 'synth_solve.sh').read_text()
    assert 'git add -A' in solve and 'add -f' not in solve   # no force: G6 sees what a solver's commit holds
    gate = (PROMPTS / 'synth_gate.sh').read_text()
    assert '/harness/build_tests.txt' in gate[gate.index('run r2 new'):gate.index('run_restored r2b')]   # the build's own test files run in check.sh too
