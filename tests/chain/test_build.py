import json
import logging
import subprocess
from pathlib import Path

import pytest

from ingest.chain import build, stages
from ingest.chain.build import changed_test_files, check_delivery, closest, existing_at, pick_reference, tidy
from ingest.chain.stages import StageConfig, run_stages
from ingest.chain.store import FAILED, SEED_DB, SUCCESS, ChainFiles, SeedDB

SHA = 'b' * 40


def test_the_closest_version_at_or_below_wins_and_newer_ones_are_a_fallback():
    rows = [{'version': '1.0'}, {'version': '2.1.0'}, {'version': '3.0'}, {'version': 'nightly'}]
    assert closest(rows, '2.5.0')['version'] == '2.1.0' and closest(rows, '0.9')['version'] == '1.0'
    assert closest(rows, None) is rows[-1] and closest([{'version': 'x'}], '1.0') == {'version': 'x'}


def test_an_earlier_build_of_the_repository_is_the_reference_and_only_the_dockerfile_is_handed_over():
    row = {'instance_id': 'new', 'repo': 'acme/lib', 'to_version': '2.0.0'}
    transitions = {'old': {'to_version': '1.0.0', 'to_date': '2024-05-06T00:00:00+00:00'}, 'new': row}
    chosen = pick_reference(row, [('old', 'FROM chain'), ('new', 'FROM itself')], transitions)
    assert chosen == {'source': 'chain', 'instance_id': 'old', 'dockerfile': 'FROM chain', 'version': '1.0.0', 'date': '2024-05-06'}
    assert pick_reference(row, [], transitions) is None   # no earlier build of the repository: a cold start


def test_the_test_list_is_every_changed_test_file_matched_or_not():
    matching = {'assignments': [{'id': 'change_1', 'files': ['src/a.py', 'tests/test_a.py']}],
                'unmatched': ['tests/test_b.py', 'docs/x.md', 'tests/has space.py']}
    assert changed_test_files(matching) == ['tests/test_a.py', 'tests/test_b.py'] and changed_test_files({}) == []


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / 'repo'
    (root / 'tests').mkdir(parents=True)
    (root / 'tests' / 'test_a.py').write_text('x')
    for args in (['init', '-q'], ['add', '.'], ['-c', 'user.email=a@b', '-c', 'user.name=n', 'commit', '-qm', 'one']):
        subprocess.run(['git', '-C', str(root), *args], check=True)
    revision = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
    return root, revision


def deliver(workspace, revision, status=None, log='CHAIN_TEST tests/test_a.py EXIT 0\n', files='tests/test_a.py\n',
            dockerfile='FROM ubuntu:22.04\nRUN git checkout {sha}\n', rebuild='#!/bin/bash\n', run_tests='echo "CHAIN_TEST $f EXIT $?"'):
    workspace.mkdir(exist_ok=True)
    for name, text in {'Dockerfile': dockerfile.format(sha=revision), 'run_tests.sh': run_tests,
                       'rebuild.sh': rebuild, 'test_files.txt': files, 'test_logs.txt': log,
                       'status.json': json.dumps(status or {'finished': True, 'tests_run': 1, 'tests_passed': 1, 'failed': {}})}.items():
        (workspace / name).write_text(text)
    return workspace


def test_a_consistent_delivery_is_accepted_without_running_anything(tmp_path, repo):
    root, revision = repo
    result, errors = check_delivery(deliver(tmp_path / 'w', revision), root, {'to_sha': revision}, 50)
    assert errors == [] and result['test_files'] == ['tests/test_a.py'] and result['tests'] == {'tests/test_a.py': 0}
    assert existing_at(root, revision, ['tests/test_a.py', 'tests/gone.py']) == ['tests/test_a.py']


@pytest.mark.parametrize('change, expected', [
    (dict(status={'finished': False, 'reason': 'needs a GPU'}), 'agent did not finish: needs a GPU'),
    (dict(status={'finished': True, 'tests_run': 1, 'tests_passed': 0}), 'status.json reports 1 run and 0 passed'),
    (dict(log='nothing ran\n'), 'test_logs.txt has CHAIN_TEST lines for 0 files'),
    (dict(log='CHAIN_TEST tests/test_a.py EXIT 1\n', status={'finished': True, 'tests_run': 1, 'tests_passed': 0}), 'no test file passed'),
    (dict(files='tests/test_a.py\ntests/gone.py\n'), 'paths missing at B: tests/gone.py'),
    (dict(dockerfile='FROM ubuntu:22.04\nCOPY . /testbed\nRUN git checkout {sha}\n'), 'COPY, ADD or ENTRYPOINT'),
    (dict(dockerfile='FROM ubuntu:22.04\n'), 'does not check out'),
    (dict(rebuild='#!/bin/bash\ndocker exec ingest-chain-build-x bash -c "go build ./..."\n'), 'rebuild.sh calls docker'),
    (dict(run_tests='run_one() { docker run img pytest "$1"; }\necho CHAIN_TEST\n'), 'run_tests.sh calls docker'),
])
def test_a_delivery_that_does_not_add_up_is_rejected(tmp_path, repo, change, expected):
    root, revision = repo
    _, errors = check_delivery(deliver(tmp_path / 'w', revision, **change), root, {'to_sha': revision}, 50)
    assert any(expected in error for error in errors), errors


def test_tidy_keeps_the_deliverables_and_truncates_the_log(tmp_path, repo):
    workspace = deliver(tmp_path / 'w', repo[1], log='a' * (build.LOG_HEAD + build.LOG_TAIL + 10))
    (workspace / 'scratch').mkdir()
    (workspace / 'scratch' / 'big.log').write_text('x')
    (workspace / 'codebase').symlink_to(repo[0], target_is_directory=True)
    tidy(workspace)
    assert sorted(path.name for path in workspace.iterdir()) == sorted(build.DELIVERABLES) and repo[0].is_dir()
    assert b'truncated by the harness' in (workspace / 'test_logs.txt').read_bytes()


# ---- the build stage in the shared runner ----

def matched(root, *names, repo='acme/lib', tests=('tests/test_a.py',)):
    files = ChainFiles(root)
    for name in names:
        files.append('transitions', {'instance_id': name, 'repo': repo, 'from_sha': 'a' * 40, 'to_sha': SHA, 'to_version': name,
                                     'notes_text': f'notes {name}', 'diff_stats': {'diff_loc': 10}})
    db = SeedDB(root / SEED_DB)
    db.sync(list(files.latest('transitions').values()))
    for name in names:
        db.finish('extraction', name, SUCCESS, {}, changes=[{'id': 'change_1'}])
        db.finish('matching', name, SUCCESS, {}, assignments=[{'id': 'change_1', 'files': ['src/a.py', *tests]}], unmatched=[])
    return db


@pytest.fixture(autouse=True)
def no_git(monkeypatch, tmp_path):
    monkeypatch.setattr(stages.gitmirror, 'ensure_mirror', lambda *a, **k: tmp_path)
    monkeypatch.setattr(stages.gitmirror, 'has_ref', lambda *a: True)


def built(reason=None):
    def fake(row, mirror, config, changes, matching, reference):
        fake.calls.append((row['instance_id'], reference['source'] if reference else None))
        return {'success': reason is None, 'reason': reason, 'elapsed_seconds': 1.0, 'usage': None, 'archive': '/store/x.tar.zst',
                'checks': {'verified_by': 'harness', 'contract': build.CONTRACT},
                'result': {'dockerfile': f'FROM {row["instance_id"]}', 'run_tests': '', 'rebuild': '', 'test_files': ['tests/test_a.py'],
                           'tests': {'tests/test_a.py': 0}, 'reference': None} if reason is None else {}}
    fake.calls = []
    return fake


def test_a_repositorys_first_build_is_cold_and_its_siblings_start_from_it(tmp_path, monkeypatch, caplog):
    db, fake = matched(tmp_path, '1.0', '2.0'), built()
    monkeypatch.setattr(build, 'build_environment', fake)
    with caplog.at_level(logging.INFO, logger='ingest.pool'):
        result = run_stages(('build',), StageConfig(root=tmp_path, mirror_root=tmp_path), poll_seconds=.01)
    assert result == {'build': {SUCCESS: 2}} and fake.calls == [('1.0', None), ('2.0', 'chain')]
    details = db.get('build', '2.0')['details']
    assert details['verified_by'] == 'harness' and details['contract'] == 'deps-only' and details['reference'] == 'chain'
    assert details['archive'] == '/store/x.tar.zst'
    messages = [record.message for record in caplog.records if record.name == 'ingest.pool']
    assert messages[0] == '[0/2/2] RUN BUILD 1.0 <> [1/1]'
    assert messages[2].startswith('[1/2/2] RUN BUILD 2.0 <> - chain reference [')


def test_transitions_without_test_files_are_built_too_and_a_builder_that_gave_up_is_not_rebuilt(tmp_path, monkeypatch):
    db, fake = matched(tmp_path, 'plain', tests=()), built()
    monkeypatch.setattr(build, 'build_environment', fake)
    assert run_stages(('build',), StageConfig(root=tmp_path, mirror_root=tmp_path), poll_seconds=.01) == {'build': {SUCCESS: 1}}
    assert db.get('build', 'plain')['status'] == SUCCESS

    db, fake = matched(tmp_path / 'second', 'hard'), built('agent did not finish: install timed out')
    monkeypatch.setattr(build, 'build_environment', fake)
    assert run_stages(('build',), StageConfig(root=tmp_path / 'second', mirror_root=tmp_path), poll_seconds=.01) == {'build': {FAILED: 1}}
    assert len(fake.calls) == 1 and db.get('build', 'hard')['details']['reason'].startswith('agent did not finish')


# ---- one builder session, with the agent and docker replaced ----

class Run:
    return_code, usage = 0, {'input_tokens': 10, 'cached_input_tokens': 0, 'output_tokens': 5}


@pytest.mark.parametrize('reference', [None, {'source': 'chain', 'instance_id': 'c', 'dockerfile': 'FROM chain', 'version': '1.0', 'date': '2024-05-06'}])
def test_a_session_gets_its_inputs_runs_in_the_agent_container_and_is_archived(tmp_path, monkeypatch, repo, reference):
    root, revision = repo
    seen = {}

    def agent(scaffold, endpoint, *, env, instruction, workspace_dir, instance_id, lane, **kwargs):
        workspace = build.Path(workspace_dir)
        seen.update(env=env, instruction=instruction, lane=lane, system=build.Path(kwargs['system_prompt_path']).read_text())
        seen.setdefault('inputs', sorted(path.name for path in workspace.iterdir()))
        if len(seen.setdefault('attempts', [])) == 0:
            deliver(workspace, revision, status={'finished': True, 'tests_run': 1, 'tests_passed': 0})   # does not add up: corrected below
        else:
            deliver(workspace, revision)
        seen['attempts'].append(instruction)
        return Run()

    monkeypatch.setattr(build, 'run_extraction_agent', agent)
    monkeypatch.setattr(build, 'agent_failure', lambda log, code: None)
    monkeypatch.setattr(build, 'session_from_log', lambda log: None)
    monkeypatch.setattr(build, 'prepare_codebase', lambda shared, mirror, row: root)
    monkeypatch.setattr(build, '_image_exists', lambda image: True)
    monkeypatch.setattr(build, 'persist_image', lambda image, store: store / 'x.tar.zst')
    monkeypatch.setattr(build, 'release_docker', lambda key: seen.setdefault('released', key))
    monkeypatch.setattr(build, 'harness_check', lambda image, ws, files, container, cpus: seen.setdefault('replayed', (image, files))
                        and ({'tests/test_a.py': 0}, {'rebuild_exit': 0, 'run': 1, 'passed': 1}, []))
    row = {'instance_id': 'Acme__lib_1.0_2.0', 'repo': 'acme/lib', 'from_sha': 'a' * 40, 'to_sha': revision, 'from_tag': 'v1.0',
           'to_tag': 'v2.0', 'to_version': '2.0', 'to_date': '2025-01-02T00:00:00+00:00'}
    config = StageConfig(root=tmp_path, mirror_root=tmp_path, work_dir=tmp_path / 'build', image_store=tmp_path / 'store')
    matching = {'assignments': [{'id': 'change_1', 'files': ['tests/test_a.py', 'tests/deleted_at_b.py']}], 'unmatched': []}
    report = build.build_environment(row, root, config, [{'id': 'change_1', 'extend': 'x'}], matching, reference)

    assert report['success'] and report['archive'].endswith('x.tar.zst') and report['usage']['input_tokens'] == 20
    assert report['result']['test_files'] == ['tests/test_a.py'] and report['result']['tests'] == {'tests/test_a.py': 0}
    assert report['result']['reference'] == ({k: v for k, v in reference.items() if k != 'dockerfile'} if reference else None)
    assert seen['env']['INGEST_AGENT_CONTAINER'] == '1' and seen['lane'] == 'chain' and seen['released'] == row['instance_id']
    assert set(seen['inputs']) == {'codebase', 'changes.jsonl', 'test_files.txt', 'run_tests.sh', 'rebuild.sh', 'check.sh'} | ({'reference.Dockerfile'} if reference else set())
    assert 'ingest-chain-build:acme__lib_1.0_2.0' in seen['system'] and revision in seen['instruction']
    assert ('reference.Dockerfile' in seen['instruction']) == bool(reference)
    assert 'Correct the previous attempt' not in seen['attempts'][0] and 'status.json reports 1 run and 0 passed' in seen['attempts'][1]
    # check.sh: offline rebuild, commit, online run_tests.sh; the harness replays it on the image it archives
    check = (Path(report['workspace']) / 'check.sh').read_text()
    assert 'bash check.sh' in seen['instruction'] and 'Do not build the project in the image' in seen['system']
    assert '--network none' in check and 'docker commit' in check and 'ingest-chain-build:acme__lib_1.0_2.0-built' in check
    assert 'if ! docker commit' in check and 'CHAIN_CHECK FAILED' in check   # a failed commit says so and stops before the tests
    assert seen['replayed'] == ('ingest-chain-build:acme__lib_1.0_2.0', ['tests/test_a.py']) and report['archive'].endswith('deps-only/x.tar.zst')
    assert report['checks'] == {'verified_by': 'harness', 'contract': 'deps-only', 'rebuild_exit': 0, 'run': 1, 'passed': 1}


def test_the_test_file_list_is_trimmed_over_the_changes_and_may_start_empty(repo):
    root, revision = repo
    matching = {'assignments': [{'id': 'a', 'files': ['tests/test_a.py', 'tests/deleted_at_b.py']}, {'id': 'b', 'files': ['tests/test_a.py']}],
                'unmatched': ['tests/deleted_at_b.py']}
    assert build.listed_test_files(root, revision, matching, 50) == ['tests/test_a.py']
    assert build.listed_test_files(root, revision, {'assignments': [], 'unmatched': ['tests/deleted_at_b.py']}, 50) == []
    many = {'assignments': [{'id': 'a', 'files': ['tests/test_a.py']}], 'unmatched': []}
    assert build.listed_test_files(root, revision, many, 1) == ['tests/test_a.py']


def test_only_restricts_a_run_to_the_named_transitions(tmp_path, monkeypatch):
    db, fake = matched(tmp_path, '1.0', '2.0', '3.0'), built()
    monkeypatch.setattr(build, 'build_environment', fake)
    config = StageConfig(root=tmp_path, mirror_root=tmp_path, only=frozenset({'2.0'}))
    assert run_stages(('build',), config, poll_seconds=.01) == {'build': {SUCCESS: 1}} and fake.calls == [('2.0', None)]
    assert db.get('build', '1.0')['status'] is None


# ---- the deps-only contract: the harness inspects the image and replays the check without network ----

def test_the_harness_rejects_build_output_and_replays_without_network(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[-2:] == ['bash', '-s']:   # the inspection
            out = 'UNTRACKED dist/a.js\nUNTRACKED dist/b.js\nUNTRACKED build/x.o\nCOPY /usr/lib/python3/dist-packages/lib-1.0.dist-info\n'
            return subprocess.CompletedProcess(cmd, 0, out, '')
        raise AssertionError('no replay after a finding')

    monkeypatch.setattr(build.subprocess, 'run', fake_run)
    tests, seen, errors = build.harness_check('img', tmp_path, ['tests/test_a.py'], 'ctr', 4)
    assert tests == {} and len(calls) == 1 and calls[0][:6] == ['docker', 'run', '--rm', '-i', '--network', 'none']
    assert 'COPY /usr/lib/python3/dist-packages/lib-1.0.dist-info' in errors[0] and 'UNTRACKED dist/ (2 files)' in errors[0]
    assert seen['findings'][-1] == 'UNTRACKED build/' and 'belongs to rebuild.sh' in errors[0]


@pytest.mark.parametrize('rebuild, tests_log, expected', [
    ('CHAIN_REBUILD EXIT 0\n', 'CHAIN_TEST tests/test_a.py EXIT 0\nCHAIN_TEST tests/test_b.py EXIT 1\n', []),
    ('npm ERR! network\nCHAIN_REBUILD EXIT 1\n', None, ['rebuild.sh exited 1 without network']),
    ('CHAIN_REBUILD EXIT 0\n', 'CHAIN_TEST tests/test_a.py EXIT 1\nCHAIN_TEST tests/test_b.py EXIT 1\n', ['no test file passed']),
    ('CHAIN_REBUILD EXIT 0\n', 'CHAIN_TEST tests/test_a.py EXIT 0\n', ['no CHAIN_TEST line for 1 file(s), e.g. tests/test_b.py']),
])
def test_the_harness_replay_rebuilds_offline_commits_then_tests_online(tmp_path, monkeypatch, rebuild, tests_log, expected):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[-2:] == ['bash', '-s']:   # the inspection
            return subprocess.CompletedProcess(cmd, 0, '', '')
        if cmd[1] == 'run' and build.REBUILD_SCRIPT in cmd:
            return subprocess.CompletedProcess(cmd, 0, rebuild, '')
        if cmd[1] == 'run' and build.TESTS_SCRIPT in cmd:
            return subprocess.CompletedProcess(cmd, 0, tests_log, '')
        return subprocess.CompletedProcess(cmd, 0, '', '')

    monkeypatch.setattr(build.subprocess, 'run', fake_run)
    tests, seen, errors = build.harness_check('img', tmp_path, ['tests/test_a.py', 'tests/test_b.py'], 'ctr', 4)
    runs = [c for c in calls if c[1] == 'run']
    first = runs[1]   # after the inspection: rebuild.sh alone, without network, kept for the commit
    assert first[:5] == ['docker', 'run', '--network', 'none', '--name'] and first[5] == 'ctr-replay' and '--rm' not in first
    assert first[-3:] == ['bash', '-c', build.REBUILD_SCRIPT] and ['--cpus', '4'] == first[6:8]
    assert all(any(e in error for error in errors) for e in expected) and len(errors) == len(expected)
    assert ['docker', 'rmi', '-f', 'img-replay'] in calls and ['docker', 'rm', '-f', 'ctr-replay', 'ctr-replay-tests'] == calls[-2]   # always cleaned
    if tests_log is None:   # an offline rebuild failure ends the replay: no commit, no tests
        assert not any(c[1] == 'commit' for c in calls) and len(runs) == 2 and seen == {'rebuild_exit': 1} and tests == {}
        return
    assert ['docker', 'commit', 'ctr-replay', 'img-replay'] in calls
    second = runs[2]   # the tests, online, in a container of the committed image, without a second rebuild
    assert '--network' not in second and 'img-replay' in second and build.TESTS_SCRIPT in second and second[-2:] == ['tests/test_a.py', 'tests/test_b.py']
    assert (tmp_path / 'harness_logs.txt').read_text() == f'== rebuild.sh without network ==\n{rebuild}\n== run_tests.sh with the network ==\n{tests_log}'
    if not expected:
        assert tests == {'tests/test_a.py': 0, 'tests/test_b.py': 1}
        assert seen == {'rebuild_exit': 0, 'network': 'rebuild offline, tests online', 'run': 2, 'passed': 1}


def test_a_build_that_crashes_is_recorded_as_failed(tmp_path, monkeypatch):
    db = matched(tmp_path, '1.0', '2.0')

    def crash(*args):
        raise RuntimeError('mirror fetch failed')

    monkeypatch.setattr(build, 'build_environment', crash)
    config = StageConfig(root=tmp_path, mirror_root=tmp_path, only=frozenset({'2.0'}))
    assert run_stages(('build',), config, poll_seconds=.01) == {'build': {FAILED: 1}}
    assert db.get('build', '2.0')['status'] == FAILED
