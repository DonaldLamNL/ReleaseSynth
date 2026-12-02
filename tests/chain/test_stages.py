import logging
import threading

import pytest

from ingest.chain import stages
from ingest.chain.stages import StageConfig, run_stages
from ingest.chain.store import FAILED, SEED_DB, SUCCESS, ChainFiles, SeedDB


def collect(root, *names, **sizes):
    files = ChainFiles(root)
    for name in names:
        files.append('transitions', {'instance_id': name, 'repo': 'acme/lib', 'from_sha': 'a' * 40, 'to_sha': 'b' * 40,
                                     'notes_text': f'notes {name}', 'diff_stats': {'diff_loc': sizes.get(name)}})
    db = SeedDB(root / SEED_DB)
    db.sync(list(files.latest('transitions').values()))   # the runner does this before any work
    return db


@pytest.fixture(autouse=True)
def no_git(monkeypatch, tmp_path):
    monkeypatch.setattr(stages.gitmirror, 'ensure_mirror', lambda *a, **k: tmp_path)
    monkeypatch.setattr(stages.gitmirror, 'has_ref', lambda *a: True)


def done(config, changes=(('id', 'change_1'),)):
    return SUCCESS, stages._details(config), {'changes': [dict(changes)]}


MATCHED = {'assignments': [{'id': 'change_1', 'files': ['a.py']}], 'unmatched': []}


def fake_matching(monkeypatch, batches=2, fail=None, log=None, barrier=None):
    """Replace the three matching steps: a plan of `batches` batches, batch runs that record themselves, and the merge."""
    log = log if log is not None else []

    def plan(row, mirror, config, db):
        recorded = db.batches(row['instance_id'])
        return {'batches': [(f'batch_{n:04d}', []) for n in range(1, batches + 1) if f'batch_{n:04d}' not in recorded]}

    def batch(row, config, plan, index, db):
        key = plan['batches'][index][0]
        log.append(('batch', row['instance_id'], key))
        if barrier is not None:
            barrier.wait()
        if fail and fail(row['instance_id'], key):
            raise ValueError(fail(row['instance_id'], key))
        db.add_batch(row['instance_id'], key, [{'id': 'change_1', 'files': ['a.py']}], None)

    def merge(row, mirror, config, db):
        assert db.get('extraction', row['instance_id'])['status'] == SUCCESS   # written before matching starts
        log.append(('merge', row['instance_id'], sorted(db.batches(row['instance_id']))))
        return SUCCESS, stages._details(config), MATCHED

    monkeypatch.setattr(stages, 'plan_transition', plan)
    monkeypatch.setattr(stages, 'batch_transition', batch)
    monkeypatch.setattr(stages, 'match_transition', merge)
    return log


def test_concurrency_is_the_number_of_agents_at_once(tmp_path, monkeypatch):
    db = collect(tmp_path, *'012345')
    active, maximum, lock, wave = [0], [0], threading.Lock(), threading.Barrier(3, timeout=15)   # passes only if 3 run together

    def fake(row, mirror, config):
        assert config.model == 'test-model'
        with lock:
            active[0] += 1
            maximum[0] = max(maximum[0], active[0])
        wave.wait()
        with lock:
            active[0] -= 1
        return FAILED, stages._details(config, 'invalid output'), {'changes': []}

    monkeypatch.setattr(stages, 'extract_transition', fake)
    config = StageConfig(root=tmp_path, mirror_root=tmp_path, model='test-model', concurrency=3)
    result = run_stages(('extraction',), config, poll_seconds=.01)
    assert result == {'extraction': {FAILED: 6}} and maximum == [3]
    assert {db.get('extraction', key)['details']['model'] for key in '012345'} == {'test-model'}


def test_progress_lines_use_the_pool_format(tmp_path, monkeypatch, caplog):
    collect(tmp_path, 'acme__lib_1.0.0_2.0.0')
    monkeypatch.setattr(stages, 'extract_transition', lambda row, mirror, config: done(config))
    with caplog.at_level(logging.INFO, logger='ingest.pool'):
        run_stages(('extraction',), StageConfig(root=tmp_path, mirror_root=tmp_path), poll_seconds=.01)
    messages = [record.message for record in caplog.records if record.name == 'ingest.pool']
    assert messages[0] == '[0/0/1] RUN EXTRACT acme__lib_1.0.0_2.0.0 <> [1/1]'
    assert messages[1].startswith('[1/0/1] DONE EXTRACT acme__lib_1.0.0_2.0.0 <> - 0.0s [')


def test_matching_lines_carry_the_batch_number(tmp_path, monkeypatch, caplog):
    db = collect(tmp_path, 'a')
    db.finish('extraction', 'a', SUCCESS, {}, changes=[{'id': 'change_1'}])

    fake_matching(monkeypatch, batches=2)
    with caplog.at_level(logging.INFO, logger='ingest.pool'):
        run_stages(('matching',), StageConfig(root=tmp_path, mirror_root=tmp_path), poll_seconds=.01)
    messages = [record.message for record in caplog.records if record.name == 'ingest.pool']
    assert [m.split(' a ')[0] for m in messages] == ['[1/0/1] <1/2> RUN MATCH', '[1/0/1] <2/2> RUN MATCH', '[1/1/1] <2/2> DONE MATCH']


def test_size_bounds_are_respected(tmp_path, monkeypatch):
    db = collect(tmp_path, 'huge', 'small', 'mid', huge=500_000, small=900, mid=40_000)
    order = []
    monkeypatch.setattr(stages, 'extract_transition', lambda row, mirror, config: (order.append(row['instance_id']), done(config))[1])
    run_stages(('extraction',), StageConfig(root=tmp_path, mirror_root=tmp_path, max_diff_loc=100_000), poll_seconds=.01)
    assert sorted(order) == ['mid', 'small'] and db.get('extraction', 'huge')['status'] is None


def test_matching_starts_only_after_a_successful_extraction(tmp_path, monkeypatch):
    db = collect(tmp_path, 'a', 'b')
    db.finish('extraction', 'a', SUCCESS, {}, changes=[{'id': 'change_1'}])
    log = fake_matching(monkeypatch, batches=1)
    assert run_stages(('matching',), StageConfig(root=tmp_path, mirror_root=tmp_path), poll_seconds=.01) == {'matching': {SUCCESS: 1}}
    assert {entry[1] for entry in log} == {'a'} and db.get('matching', 'a')['assignments'][0]['files'] == ['a.py']
    assert db.get('matching', 'b')['status'] is None


def test_provider_outage_brakes_the_pool_and_the_rows_are_retried(tmp_path, monkeypatch, caplog):
    db = collect(tmp_path, *'abcd')
    calls = []

    def flaky(row, mirror, config):
        calls.append(row['instance_id'])
        if len(calls) <= 2:
            return FAILED, stages._details(config, 'agent_exit:1: unexpected status 503 Service Unavailable'), {'changes': []}
        return done(config)

    monkeypatch.setattr(stages, 'extract_transition', flaky)
    with caplog.at_level(logging.WARNING, logger='ingest.pool'):
        result = run_stages(('extraction',), StageConfig(root=tmp_path, mirror_root=tmp_path, brake_after=2, brake_seconds=0), poll_seconds=.01)
    assert any('BRAKE' in record.message for record in caplog.records)
    assert result == {'extraction': {FAILED: 2, SUCCESS: 4}} and db.counts('extraction') == {SUCCESS: 4}   # the two outage victims ran again


def test_a_second_runner_of_the_same_stage_is_refused(tmp_path):
    collect(tmp_path, 'a')
    import fcntl
    with (tmp_path / f'{SEED_DB}.extraction.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match='another extraction run'):
            run_stages(('extraction',), StageConfig(root=tmp_path, mirror_root=tmp_path))


def test_extract_then_match_prefers_matching_and_resumes_either(tmp_path, monkeypatch):
    db = collect(tmp_path, 'a', 'b')
    db.finish('extraction', 'b', SUCCESS, {}, changes=[{'id': 'change_1'}])   # b only needs matching
    order = fake_matching(monkeypatch, batches=2)
    monkeypatch.setattr(stages, 'extract_transition', lambda row, mirror, config: (order.append(('extract', row['instance_id'])), done(config))[1])
    result = run_stages(('extraction', 'matching'), StageConfig(root=tmp_path, mirror_root=tmp_path), poll_seconds=.01)
    assert result == {'extraction': {SUCCESS: 1}, 'matching': {SUCCESS: 2}}
    steps = [(entry[0], entry[1]) for entry in order]
    # one slot: b's batches go before a's extraction opens, then a is matched (merges run beside the slot, at any moment after their batches)
    assert [step for step in steps if step[0] != 'merge'] == [('batch', 'b'), ('batch', 'b'), ('extract', 'a'), ('batch', 'a'), ('batch', 'a')]
    assert all(steps.index(('merge', key)) > max(i for i, step in enumerate(steps) if step == ('batch', key)) for key in 'ab')
    assert run_stages(('extraction', 'matching'), StageConfig(root=tmp_path, mirror_root=tmp_path)) == {'extraction': {}, 'matching': {}}


def test_the_batches_of_one_transition_run_in_parallel_on_every_slot(tmp_path, monkeypatch):
    db = collect(tmp_path, 'a')
    db.finish('extraction', 'a', SUCCESS, {}, changes=[{'id': 'change_1'}])
    log = fake_matching(monkeypatch, batches=4, barrier=threading.Barrier(4, timeout=15))   # passes only if 4 batches overlap
    result = run_stages(('matching',), StageConfig(root=tmp_path, mirror_root=tmp_path, concurrency=4), poll_seconds=.01)
    assert result == {'matching': {SUCCESS: 1}} and db.get('matching', 'a')['status'] == SUCCESS
    assert log[-1] == ('merge', 'a', ['batch_0001', 'batch_0002', 'batch_0003', 'batch_0004'])


def test_a_failed_batch_fails_the_transition_keeps_the_finished_batches_and_the_next_run_does_the_rest(tmp_path, monkeypatch, caplog):
    db = collect(tmp_path, 'a')
    db.finish('extraction', 'a', SUCCESS, {}, changes=[{'id': 'change_1'}])
    fake_matching(monkeypatch, batches=3, fail=lambda key, batch: 'agent_exit:1: invalid output' if batch == 'batch_0002' else None)
    checkout = tmp_path / 'matching' / 'a' / 'run-x' / 'codebase'
    checkout.mkdir(parents=True)
    with caplog.at_level(logging.INFO, logger='ingest.pool'):
        assert run_stages(('matching',), StageConfig(root=tmp_path, mirror_root=tmp_path, work_dir=tmp_path / 'extract'), poll_seconds=.01) == {'matching': {FAILED: 1}}
    row = db.get('matching', 'a')
    assert row['status'] == FAILED and 'invalid output' in row['details']['reason'] and sorted(db.batches('a')) == ['batch_0001']
    assert not checkout.exists() and checkout.parent.is_dir()   # the failed transition's checkout went, its run dir stayed
    assert any(' <1/3> FAIL MATCH a ' in record.message for record in caplog.records)   # batch 3 was never started

    log = fake_matching(monkeypatch, batches=3)
    assert run_stages(('matching',), StageConfig(root=tmp_path, mirror_root=tmp_path), poll_seconds=.01) == {'matching': {SUCCESS: 1}}
    assert [entry[2] for entry in log if entry[0] == 'batch'] == ['batch_0002', 'batch_0003'] and db.get('matching', 'a')['status'] == SUCCESS


def test_a_finished_stage_drops_its_checkout_and_an_interrupted_one_keeps_it(tmp_path, monkeypatch):
    """The checkout is a clone of the mirror, not a record: it goes with the result; transcripts and deliverables stay."""
    db = collect(tmp_path, 'a')
    row = {'instance_id': 'a', 'repo': 'acme/lib', 'from_sha': 'a' * 40, 'to_sha': 'b' * 40, 'notes_text': 'notes a'}

    def checkout(folder):   # read-only, as prepare_codebase / fill_workspace leave it
        (folder / 'codebase' / 'sub').mkdir(parents=True)
        (folder / 'codebase' / 'sub' / 'f.py').write_text('x')
        for path in (folder / 'codebase' / 'sub', folder / 'codebase'):
            path.chmod(0o555)

    # extraction: run-*/codebase
    config = StageConfig(root=tmp_path, mirror_root=tmp_path, work_dir=tmp_path / 'extract')
    outcomes, seen = iter([(0, []), (1, ['agent_exit:1: bad output']), (1, ['agent_exit:-2: died with <Signals.SIGINT: 2>'])]), []

    def extract(mirror, note, workspace, **kwargs):
        code, errors = next(outcomes)
        checkout(workspace)
        (workspace / 'changes.jsonl').write_text('{"id": "change_1"}\n')
        (workspace.parent / 'logs').mkdir(exist_ok=True)
        (workspace.parent / 'logs' / f'{workspace.name}.jsonl').write_text('{}\n')
        seen.append(workspace)
        return {'success': code == 0, 'return_code': code, 'errors': errors, 'elapsed_seconds': 1, 'usage': None}

    monkeypatch.setattr('ingest.chain.extract.extract_changes', extract)
    monkeypatch.setattr('ingest.chain.extract.read_changes', lambda path: ([{'id': 'change_1'}], []))
    monkeypatch.setattr('ingest.chain.extract.recover_changes', lambda *args, **kwargs: None)
    for expected, kept in ((SUCCESS, False), (FAILED, False), (FAILED, True)):
        assert stages.extract_transition(row, tmp_path, config)[0] == expected
        run = seen[-1]
        assert (run / 'codebase').exists() is kept and (run / 'changes.jsonl').is_file() and (run.parent / 'logs' / f'{run.name}.jsonl').is_file()

    # matching: every run-*/codebase of the transition, once its result is recorded
    results = iter([{'success': True, 'status': {'reason': None}, 'assignments': [], 'unmatched': []},
                    {'success': False, 'status': {'reason': 'batch_0002: KeyboardInterrupt'}, 'assignments': [], 'unmatched': []}])
    monkeypatch.setattr('ingest.chain.matching.match_seed', lambda *args, **kwargs: next(results))
    for kept in (False, True):
        run = tmp_path / 'matching' / 'a' / f'run-{int(kept)}'
        checkout(run)
        (run / 'batch_0001-x.attempt-1.jsonl').write_text('{}\n')
        stages.match_transition(row, tmp_path, config, db)
        assert (run / 'codebase').exists() is kept and (run / 'batch_0001-x.attempt-1.jsonl').is_file()

    # build: <instance_id>/codebase, shared by the attempts; an interrupted run keeps it
    config = StageConfig(root=tmp_path, mirror_root=tmp_path, work_dir=tmp_path / 'build')
    reports = iter([{'success': True, 'reason': None, 'elapsed_seconds': 1, 'usage': None, 'archive': None, 'result': {}},
                    {'success': False, 'reason': 'agent_exit:-15: SIGTERM', 'elapsed_seconds': 1, 'usage': None, 'archive': None, 'result': {}}])

    def build(row, mirror, config, changes, matching, reference):
        folder = config.work_dir / row['instance_id']
        (folder / 'logs').mkdir(parents=True, exist_ok=True)
        (folder / 'logs' / 'run-x.jsonl').write_text('{}\n')
        if not (folder / 'codebase').exists():
            checkout(folder)
        return next(reports)

    monkeypatch.setattr('ingest.chain.build.build_environment', build)
    for kept in (False, True):
        stages.build_transition(row, tmp_path, config, db, None)
        assert (tmp_path / 'build' / 'a' / 'codebase').exists() is kept and (tmp_path / 'build' / 'a' / 'logs' / 'run-x.jsonl').is_file()


def test_container_failures_brake_like_provider_errors_and_an_interrupt_records_nothing(tmp_path, monkeypatch, caplog):
    db = collect(tmp_path, 'a', 'b', 'c')
    first, second, third = db.todo(('extraction',))   # the run's (shuffled) order
    reasons = iter(['agent container failed (docker run exit 125)', "died with <Signals.SIGINT: 2>", None])

    def flaky(row, mirror, config):
        reason = next(reasons)
        return (FAILED, stages._details(config, reason), {'changes': []}) if reason else done(config)

    monkeypatch.setattr(stages, 'extract_transition', flaky)
    with caplog.at_level(logging.WARNING, logger='ingest.pool'):
        run_stages(('extraction',), StageConfig(root=tmp_path, mirror_root=tmp_path, brake_after=1, brake_seconds=0, limit=2), poll_seconds=.01)
    assert any('BRAKE' in record.message for record in caplog.records)
    # the first fails on the container, is retried and interrupted (nothing recorded for that try), then the second succeeds
    assert 'agent container failed' in db.get('extraction', first)['details']['reason']
    assert db.get('extraction', second)['status'] == SUCCESS and db.get('extraction', third)['status'] is None


def test_planning_and_merging_hold_no_slot_so_the_counter_shows_running_agents(tmp_path, monkeypatch, caplog):
    db = collect(tmp_path, 'a', 'b')
    for key in 'ab':
        db.finish('extraction', key, SUCCESS, {}, changes=[{'id': 'change_1'}])
    first, second = db.todo(('matching',))
    fake_matching(monkeypatch, batches=2)
    plan, batch, started = stages.plan_transition, stages.batch_transition, threading.Event()

    def slow_plan(row, mirror, config, database):
        if row['instance_id'] == first:
            assert started.wait(10), 'the only slot was held by a plan'   # waits for a batch of the other transition
        return plan(row, mirror, config, database)

    monkeypatch.setattr(stages, 'plan_transition', slow_plan)
    monkeypatch.setattr(stages, 'batch_transition', lambda *args: (started.set(), batch(*args))[1])
    with caplog.at_level(logging.INFO, logger='ingest.pool'):
        result = run_stages(('matching',), StageConfig(root=tmp_path, mirror_root=tmp_path), poll_seconds=.01)   # one slot
    assert result == {'matching': {SUCCESS: 2}}
    runs = [record.message for record in caplog.records if ' RUN MATCH ' in record.message]
    assert len(runs) == 4 and all(message.endswith('[1/1]') for message in runs)   # plans and merges are never counted


def test_build_record_keeps_the_self_report_and_failed_deliverables(tmp_path):
    """Beside the result: the run dir, the agent's status.json and a failure's deliverables."""
    import json
    from ingest.chain.stages import build_record
    run = tmp_path / 'run-abc'
    run.mkdir()
    (run / 'status.json').write_text(json.dumps({'finished': False, 'reason': 'npm install fails'}))
    (run / 'Dockerfile').write_text('FROM x')
    (run / 'test_files.txt').write_text('a_test.py\n\nb_test.py\n')
    failed = build_record(run, failed=True)
    assert failed['run_dir'] == str(run) and failed['self_report'] == {'finished': False, 'reason': 'npm install fails'}
    assert not [key for key in failed if 'sha' in key]
    assert failed['delivered'] == {'dockerfile': 'FROM x', 'run_tests': None, 'rebuild': None, 'test_files': ['a_test.py', 'b_test.py']}
    assert 'delivered' not in build_record(run, failed=False)
    (run / 'status.json').write_text('{broken')
    assert build_record(run, failed=True)['self_report'] is None
