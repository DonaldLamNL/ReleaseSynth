from dataclasses import replace
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from ingest.chain.batching import parse_diff
from ingest.chain import stages
from ingest.chain.matching import validate_assignments
from ingest.chain.schema import seed_row
from ingest.chain.stages import StageConfig, run_stages
from ingest.chain.store import FAILED, SEED_DB, SUCCESS, ChainFiles, SeedDB


def test_relative_multilabel_paths_and_explicit_unmatched():
    rows = [{'id': 'change_1', 'files': ['src/a.py', 'src/b.py']},
            {'id': 'change_2', 'files': ['src/b.py']},
            {'id': 'unmatched', 'files': ['docs/c.md']}]
    assert validate_assignments(rows, ['change_1', 'change_2'], ['src/a.py', 'src/b.py', 'docs/c.md']) == rows


@pytest.mark.parametrize('rows', [
    [{'id': 'change_1', 'files': ['/workspace/src/a.py']}, {'id': 'unmatched', 'files': []}],
    [{'id': 'change_1', 'files': ['a/src/a.py']}, {'id': 'unmatched', 'files': []}],
    [{'id': 'change_1', 'files': ['../src/a.py']}, {'id': 'unmatched', 'files': []}],
    [{'id': 'change_1', 'files': []}, {'id': 'unmatched', 'files': []}],
    [{'id': 'change_1', 'files': ['src/a.py']}, {'id': 'unmatched', 'files': ['src/a.py']}],
    [{'id': 'unknown', 'files': ['src/a.py']}, {'id': 'unmatched', 'files': []}],
    [{'id': 'change_1', 'files': ['src/a.py', 'src/a.py']}, {'id': 'unmatched', 'files': []}],
    [{'id': 'change_1', 'files': ['src/a.py']}],
])
def test_invalid_matching_rejected(rows):
    with pytest.raises(ValueError):
        validate_assignments(rows, ['change_1'], ['src/a.py'])


@pytest.fixture
def inputs(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args]).decode().strip()

    git('init', '-q')
    git('config', 'user.name', 'Test')
    git('config', 'user.email', 'test@example.invalid')
    (repo / 'a.py').write_text('old\n')
    (repo / 'b.py').write_text('old\n')
    git('add', '.')
    git('commit', '-qm', 'base')
    base = git('rev-parse', 'HEAD')
    (repo / 'a.py').write_text('new\n')
    (repo / 'b.py').write_text('new\n')
    git('add', '.')
    git('commit', '-qm', 'new')
    head = git('rev-parse', 'HEAD')
    row = seed_row({'repo': 'acme/lib', 'from_tag': 'v1', 'to_tag': 'v2',
                    'from_sha': base, 'to_sha': head, 'notes_text': 'Add features.'})
    root = tmp_path / 'data'
    ChainFiles(root).append('transitions', row)
    db = SeedDB(root / SEED_DB)
    db.sync([row])
    config = StageConfig(root=root, mirror_root=tmp_path, matching_max_lines=1, matching_attempts=1, work_dir=tmp_path / 'extract')
    return row, db, config, repo


CHANGES = [{'id': 'change_1', 'original': 'Add features.', 'extend': 'Add features.', 'github': [], 'type': ['feature']}]


def completed(*args):
    """A successful extraction, in the shape `stages.extract_transition` returns."""
    return SUCCESS, {'model': 'test', 'reason': None}, {'changes': CHANGES}


def both_stages(config):
    """`chain extract` then `chain match`, run back to back."""
    return (run_stages(('extraction',), config, poll_seconds=.01)['extraction'],
            run_stages(('matching',), config, poll_seconds=.01)['matching'])


def retarget(db, config, row, **fields):
    """The transition now points at other revisions: collect appends the new row, the stages restart."""
    row.update(fields)
    ChainFiles(config.root).append('transitions', row)
    db.sync([row])


def test_matching_records_each_verified_batch_and_a_rerun_repeats_only_the_failed_one(inputs, monkeypatch):
    row, db, config, repo = inputs
    key = row['instance_id']
    extraction_calls, matching_calls, shared_sources, fail = [], [], set(), [True]
    monkeypatch.setattr(stages.gitmirror, 'ensure_mirror', lambda *a, **kw: repo)

    def extract(*args):
        extraction_calls.append(True)
        return completed()

    def agent(scaffold, endpoint, **kwargs):
        assert db.get('extraction', key)['status'] == SUCCESS
        workspace = Path(kwargs['workspace_dir'])
        source = workspace / 'codebase'
        assert source.is_symlink() and (source / '.git').is_dir()
        shared_sources.add(source.resolve())
        assert subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD']).decode().strip() == row['to_sha']
        assert subprocess.check_output(['git', '-C', str(source), 'show', f'{row["from_sha"]}:a.py']) == b'old\n'
        assert (source / 'a.py').read_text() == 'new\n'
        assert not (source / 'a.py').stat().st_mode & 0o222
        assert not (source / '.git').stat().st_mode & 0o222
        assert (source / 'a.py').stat().st_ino != (repo / 'a.py').stat().st_ino
        assert row['from_sha'] in kwargs['instruction'] and row['to_sha'] in kwargs['instruction']
        assert not (workspace / 'batch.diff').exists()
        paths = [item.path for item in parse_diff((workspace / 'changes.diff').read_bytes())]
        matching_calls.extend(paths)
        assert json.loads((workspace / 'changes.jsonl').read_text())['id'] == 'change_1'
        if paths == ['b.py'] and fail[0]:
            Path(kwargs['log_path']).write_text(json.dumps({'type': 'raw', 'text': 'startup failed'}) + '\n')
            return SimpleNamespace(return_code=1, usage={})
        rows = [{'id': 'change_1', 'files': paths}, {'id': 'unmatched', 'files': []}]
        (workspace / 'matching.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
        return SimpleNamespace(return_code=0, usage={'input_tokens': 10})

    monkeypatch.setattr(stages, 'extract_transition', extract)
    monkeypatch.setattr('ingest.chain.matching.run_extraction_agent', agent)
    assert both_stages(config) == ({SUCCESS: 1}, {FAILED: 1})
    assert db.get('matching', key)['status'] == FAILED and matching_calls == ['a.py', 'b.py']
    assert [entry['assignments'][0]['files'] for entry in db.batches(key).values()] == [['a.py']]   # the matched half is recorded
    runs = list((config.work_dir.parent / 'matching' / key).glob('run-*'))
    assert runs and not any((run / 'codebase').exists() for run in runs)   # the checkout went with the result
    assert any(run.glob('batch_*.attempt-1.jsonl') for run in runs if list(run.glob('batch_*.attempt-1.jsonl')))   # the transcripts stayed
    fail[0] = False
    assert both_stages(config) == ({}, {SUCCESS: 1}) and len(extraction_calls) == 1
    assert matching_calls == ['a.py', 'b.py', 'b.py'] and len(shared_sources) == 2   # the rerun cloned its own checkout
    saved = db.get('matching', key)
    assert saved['assignments'] == [{'id': 'change_1', 'files': ['a.py', 'b.py'], 'lines': {
        'files': 2, 'added': 2, 'deleted': 2, 'code_files': 2, 'code_added': 2, 'code_deleted': 2, 'shared_files': 0, 'binary_files': 0,
        'code_added_split': 2}}]
    assert saved['file_lines'] == {'a.py': [1, 1], 'b.py': [1, 1]}   # the same counts as transitions.lines_of_changes
    assert saved['details']['usage']['input_tokens'] == 20 and saved['details']['reason'] is None
    assert sorted(db.batches(key)) == ['batch_0001', 'batch_0002'] and db.todo(('matching',)) == []


def test_extraction_failure_does_not_start_matching(inputs, monkeypatch):
    row, db, config, repo = inputs
    monkeypatch.setattr(stages.gitmirror, 'ensure_mirror', lambda *a, **kw: repo)
    monkeypatch.setattr(stages, 'extract_transition', lambda *a: (FAILED, {'reason': 'invalid output'}, {'changes': []}))
    monkeypatch.setattr('ingest.chain.matching.run_extraction_agent', lambda *a, **kw: pytest.fail('no matching'))
    assert both_stages(config) == ({FAILED: 1}, {})
    assert db.get('matching', row['instance_id'])['status'] is None


def test_the_extract_stage_never_matches_and_skips_finished_extractions(inputs, monkeypatch):
    row, db, config, repo = inputs
    db.finish('extraction', row['instance_id'], *completed()[:2], changes=CHANGES)
    monkeypatch.setattr(stages, 'extract_transition', lambda *a: pytest.fail('already extracted'))
    monkeypatch.setattr('ingest.chain.matching.run_extraction_agent', lambda *a, **kw: pytest.fail('no matching'))
    assert run_stages(('extraction',), config) == {'extraction': {}}


def test_modified_shared_codebase_rejects_matching(inputs, monkeypatch):
    row, db, config, repo = inputs
    monkeypatch.setattr(stages.gitmirror, 'ensure_mirror', lambda *a, **kw: repo)
    monkeypatch.setattr(stages, 'extract_transition', completed)

    def agent(scaffold, endpoint, **kwargs):
        workspace = Path(kwargs['workspace_dir'])
        source = workspace / 'codebase' / 'a.py'
        source.chmod(0o644)
        source.write_text('modified by agent\n')
        rows = [{'id': 'change_1', 'files': ['a.py', 'b.py']}, {'id': 'unmatched', 'files': []}]
        (workspace / 'matching.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
        return SimpleNamespace(return_code=0, usage={})

    monkeypatch.setattr('ingest.chain.matching.run_extraction_agent', agent)
    assert both_stages(replace(config, matching_max_lines=5000)) == ({SUCCESS: 1}, {FAILED: 1})
    saved = db.get('matching', row['instance_id'])
    assert saved['status'] == FAILED and 'codebase was modified' in saved['details']['reason']
    assert (repo / 'a.py').read_text() == 'new\n'


@pytest.mark.parametrize('invented_path', [None, 'README.md', 'does-not-exist.py'])
def test_real_changed_file_whitelist_includes_tests_and_rejects_hallucinations(inputs, monkeypatch, invented_path):
    row, db, config, repo = inputs

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args]).decode().strip()

    tests = ['test/test_api.py', 'tests/test_parser.py', 'spec/parser.spec.js', '__tests__/parser.test.ts']
    for name in ['README.md', *tests]:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('original\n')
    git('add', '.')
    git('commit', '-qm', 'test baseline')
    base = git('rev-parse', 'HEAD')
    for name in ['a.py', *tests[:-1]]:
        (repo / name).write_text('updated\n')
    (repo / tests[-1]).unlink()
    git('add', '.')
    git('commit', '-qm', 'change implementation and tests')
    retarget(db, config, row, from_sha=base, to_sha=git('rev-parse', 'HEAD'))
    observed = []

    def agent(scaffold, endpoint, **kwargs):
        workspace = Path(kwargs['workspace_dir'])
        changed = [item.path for item in parse_diff((workspace / 'changes.diff').read_bytes())]
        observed.extend(changed)
        rows = [{'id': 'change_1', 'files': changed + ([invented_path] if invented_path else [])},
                {'id': 'unmatched', 'files': []}]
        (workspace / 'matching.jsonl').write_text(''.join(json.dumps(item) + '\n' for item in rows))
        return SimpleNamespace(return_code=0, usage={})

    monkeypatch.setattr(stages.gitmirror, 'ensure_mirror', lambda *a, **kw: repo)
    monkeypatch.setattr(stages, 'extract_transition', completed)
    monkeypatch.setattr('ingest.chain.matching.run_extraction_agent', agent)
    _, result = both_stages(replace(config, matching_max_lines=5000))
    assert set(observed) == {'a.py', *tests}
    assert (repo / 'README.md').is_file() and not (repo / 'does-not-exist.py').exists()
    saved = db.get('matching', row['instance_id'])
    assert db.get('extraction', row['instance_id'])['status'] == SUCCESS
    if invented_path:
        assert result == {FAILED: 1} and 'unknown file' in saved['details']['reason'] and saved['assignments'] == []
    else:
        assert result == {SUCCESS: 1} and set(saved['assignments'][0]['files']) == {'a.py', *tests}


def test_invalid_output_is_corrected_locally_and_counts_retry_usage(inputs, monkeypatch):
    row, db, config, repo = inputs
    calls = []
    monkeypatch.setattr(stages.gitmirror, 'ensure_mirror', lambda *a, **kw: repo)
    monkeypatch.setattr(stages, 'extract_transition', completed)

    def agent(*args, **kwargs):
        run = Path(kwargs['workspace_dir'])
        paths = [f.path for f in parse_diff((run / 'changes.diff').read_bytes())]
        calls.append(paths)
        if len(calls) == 1:
            Path(kwargs['log_path']).write_text('{"type":"thread.started","thread_id":"test-session"}\n')
            (run / 'matching.jsonl').write_text('{bad json}\n')
        else:
            if len(calls) == 2:
                assert kwargs['resume_session'] == 'test-session'
                assert 'matching.jsonl line 1' in kwargs['instruction']
                assert (run / 'matching.jsonl').read_text() == '{bad json}\n'
            rows = [{'id': 'change_1', 'files': paths}, {'id': 'unmatched', 'files': []}]
            (run / 'matching.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
        return SimpleNamespace(return_code=0, usage={'input_tokens': 10})

    monkeypatch.setattr('ingest.chain.matching.run_extraction_agent', agent)
    assert both_stages(replace(config, matching_attempts=3)) == ({SUCCESS: 1}, {SUCCESS: 1})
    assert calls == [['a.py'], ['a.py'], ['b.py']]
    assert db.get('matching', row['instance_id'])['details']['usage']['input_tokens'] == 30


def test_an_interrupted_run_is_finished_from_the_recorded_batches_whatever_model_runs_next(inputs, monkeypatch):
    from ingest.chain.matching import match_seed
    row, db, config, repo = inputs
    row = {**row, 'extraction': {'changes': CHANGES}}

    def agent(*args, **kwargs):
        run = Path(kwargs['workspace_dir'])
        paths = [f.path for f in parse_diff((run / 'changes.diff').read_bytes())]
        (run / 'matching.jsonl').write_text(json.dumps({'id': 'change_1', 'files': paths}) + '\n{"id":"unmatched","files":[]}\n')
        return SimpleNamespace(return_code=0, usage={'input_tokens': 20})

    monkeypatch.setattr('ingest.chain.matching.run_extraction_agent', agent)
    assert match_seed(row, repo, config, db)['success'] is True   # the process dies before the result is recorded
    monkeypatch.setattr('ingest.chain.matching.run_extraction_agent', lambda *a, **kw: pytest.fail('every file is already matched'))
    other = replace(config, model='another-model', matching_max_lines=5000)   # other settings do not void the work
    result = match_seed(row, repo, other, db)
    assert result['success'] is True and result['status']['usage']['input_tokens'] == 40
    assert [{k: a[k] for k in ('id', 'files')} for a in result['assignments']] == [{'id': 'change_1', 'files': ['a.py', 'b.py']}]


def test_only_unmatched_files_are_sent_and_recorded_files_outside_the_scope_are_ignored(inputs, monkeypatch):
    row, db, config, repo = inputs
    excluded = ['docs/guide.md', 'README.md', 'vendor/lib.c', 'node_modules/lib/index.js', 'package-lock.json',
                'tests/file.eml', 'tests/data.json', 'templates/a.j2']
    for name in excluded:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('excluded content\n')
    subprocess.run(['git', '-C', str(repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'docs and vendor'], check=True)
    sha = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD']).decode().strip()
    retarget(db, config, row, to_sha=sha)
    key = row['instance_id']
    db.finish('extraction', key, SUCCESS, {}, changes=CHANGES)
    db.add_batch(key, 'batch_0001', [{'id': 'change_1', 'files': ['a.py', 'docs/guide.md']}, {'id': 'unmatched', 'files': []}])
    db.add_batch(key, 'batch_0007', [{'id': 'change_9', 'files': ['b.py']}, {'id': 'unmatched', 'files': []}])   # a change that is gone
    observed = []

    def agent(*args, **kwargs):
        run = Path(kwargs['workspace_dir'])
        paths = [f.path for f in parse_diff((run / 'changes.diff').read_bytes())]
        observed.extend(paths)
        assert all(name not in kwargs['instruction'] for name in excluded)
        (run / 'matching.jsonl').write_text('{"id":"change_1","files":["b.py"]}\n{"id":"unmatched","files":[]}\n')
        return SimpleNamespace(return_code=0, usage={})

    monkeypatch.setattr(stages.gitmirror, 'ensure_mirror', lambda *a, **kw: repo)
    monkeypatch.setattr(stages, 'extract_transition', lambda *a: pytest.fail('do not repeat extraction'))
    monkeypatch.setattr('ingest.chain.matching.run_extraction_agent', agent)
    assert both_stages(config) == ({}, {SUCCESS: 1})
    assert observed == ['b.py']   # a.py was already matched; docs and vendor never reach the agent
    assert [{k: a[k] for k in ('id', 'files')} for a in db.get('matching', key)['assignments']] == [{'id': 'change_1', 'files': ['a.py', 'b.py']}]
    assert 'batch_0007' not in db.batches(key)


def test_latest_workspace_drops_a_modified_checkout_instead_of_reusing_it(tmp_path):
    import subprocess
    from ingest.chain.matching import latest_workspace, prepare_codebase
    source = tmp_path / 'source'
    source.mkdir()
    git = lambda *a: subprocess.run(['git', '-C', str(source), *a], check=True, capture_output=True, text=True)
    git('init', '-q'); git('config', 'user.name', 'T'); git('config', 'user.email', 't@t')
    (source / 'lib.py').write_text('x = 1\n'); git('add', '-A'); git('commit', '-q', '-m', 'a')
    from_sha = git('rev-parse', 'HEAD').stdout.strip()
    (source / 'lib.py').write_text('x = 2\n'); git('commit', '-qam', 'b')
    to_sha = git('rev-parse', 'HEAD').stdout.strip()
    mirror = tmp_path / 'mirrors' / 'acme_lib.git'
    subprocess.run(['git', 'clone', '-q', '--mirror', str(source), str(mirror)], check=True)
    row = {'repo': 'acme/lib', 'from_sha': from_sha, 'to_sha': to_sha}
    folder = tmp_path / 'matching' / 'acme__lib_1_2'
    clean = folder / 'run-clean'; clean.mkdir(parents=True)
    prepare_codebase(clean, mirror, row)
    assert latest_workspace(folder, row) == clean   # untouched: reused
    import os, stat as st, time
    time.sleep(0.05)
    dirty = folder / 'run-dirty'; dirty.mkdir()
    prepare_codebase(dirty, mirror, row)
    target = dirty / 'codebase' / 'lib.py'
    target.chmod(target.stat().st_mode | st.S_IWUSR); target.write_text('x = 3\n')   # an agent wrote into the read-only tree
    os.utime(dirty, None)
    assert latest_workspace(folder, row) == clean   # the newer dirty run is skipped...
    assert not (dirty / 'codebase').exists() and (clean / 'codebase').is_dir()   # ...and its checkout is gone


def _crlf_repo(tmp_path, names=('doc.html',)):
    """A repo whose .gitattributes normalizes line endings while a committed blob still carries CRLF: git reports the
    file as modified right after a clean checkout."""
    import subprocess
    source = tmp_path / 'crlf-source'
    source.mkdir()
    git = lambda *a: subprocess.run(['git', '-C', str(source), '-c', 'core.autocrlf=false', *a], check=True, capture_output=True, text=True)
    git('init', '-q'); git('config', 'user.name', 'T'); git('config', 'user.email', 't@t')
    (source / 'lib.py').write_text('x = 1\n')
    for name in names:
        (source / name).write_bytes(b'<p>a</p>\r\n<p>b</p>\r\n')
    git('add', '-A'); git('commit', '-q', '-m', 'crlf blob')
    (source / '.gitattributes').write_text('* text=auto\n*.html text eol=lf\n*.txt text eol=lf\n')
    git('add', '.gitattributes'); git('commit', '-q', '-m', 'attrs')
    from_sha = git('rev-parse', 'HEAD~1').stdout.strip(); to_sha = git('rev-parse', 'HEAD').stdout.strip()
    mirror = tmp_path / 'crlf-mirrors' / 'acme_crlf.git'
    subprocess.run(['git', 'clone', '-q', '--mirror', str(source), str(mirror)], check=True)
    return mirror, {'repo': 'acme/crlf', 'from_sha': from_sha, 'to_sha': to_sha}


def test_files_git_marks_modified_at_checkout_do_not_fail_verification(tmp_path):
    import stat as st
    from ingest.chain.matching import prepare_codebase, verify_codebase, _source_git
    mirror, row = _crlf_repo(tmp_path)
    ws = tmp_path / 'ws'; ws.mkdir()
    codebase = prepare_codebase(ws, mirror, row)
    assert 'doc.html' in _source_git(codebase, 'status', '--porcelain')   # git's own eol complaint...
    verify_codebase(codebase, row['to_sha'])                               # ...is not an agent modification
    doc = codebase / 'doc.html'
    doc.chmod(doc.stat().st_mode | st.S_IWUSR); doc.write_bytes(b'<p>changed</p>\r\n')   # the agent edits that very file
    with pytest.raises(ValueError, match='was modified'):
        verify_codebase(codebase, row['to_sha'])


def test_paths_git_would_quote_do_not_break_the_baseline(tmp_path):
    """Porcelain v1 quotes a name with a space or a non-ASCII character; the baseline must hash the file itself."""
    import stat as st
    from ingest.chain.matching import prepare_codebase, verify_codebase, _source_git
    mirror, row = _crlf_repo(tmp_path, names=('with space.txt', 'caf\u00e9.txt'))
    ws = tmp_path / 'ws'; ws.mkdir()
    codebase = prepare_codebase(ws, mirror, row)
    assert '"with space.txt"' in _source_git(codebase, 'status', '--porcelain')   # quoted by v1
    verify_codebase(codebase, row['to_sha'])
    doc = codebase / 'caf\u00e9.txt'
    doc.chmod(doc.stat().st_mode | st.S_IWUSR); doc.write_bytes(b'<p>changed</p>\r\n')
    with pytest.raises(ValueError, match='was modified'):
        verify_codebase(codebase, row['to_sha'])
