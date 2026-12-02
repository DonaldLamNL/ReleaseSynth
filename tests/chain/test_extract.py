from pathlib import Path
import json
import subprocess

import pytest

from ingest.chain.extract import (
    extract_changes, fill_workspace, read_changes,
)
from ingest.scaffolds.runner import RunResult


def test_note_quotes_and_references(tmp_path):
    row = {'id': 'change_1', 'original': '- Fix parsing\n  for empty input. :issue:`42`',
           'extend': 'Parsing now handles empty input.', 'github': ['42'], 'type': ['fix']}
    path = tmp_path / 'changes.jsonl'
    path.write_text(json.dumps(row) + '\n')
    assert read_changes(path) == ([row], [])


@pytest.mark.parametrize('field,value,reason', [
    ('id', 'change_9', 'sequential'),
    ('github', [42], 'list of strings'),
    ('type', ['difficult'], 'supported change types'),
    ('type', ['unknown', 'fix'], 'cannot accompany'),
    ('type', [], 'supported change types'),
    ('extend', '', 'nonempty string'),
    ('files', ['src.py'], 'exactly'),
])
def test_rejects_ungrounded_or_invalid_output(tmp_path, field, value, reason):
    row = {'id': 'change_1', 'original': 'Fix parsing #42', 'extend': 'Fix parsing.', 'github': ['42'], 'type': ['fix']}
    row[field] = value
    path = tmp_path / 'changes.jsonl'
    path.write_text(json.dumps(row) + '\n')
    _, errors = read_changes(path)
    assert any(reason in error for error in errors)


def test_partial_jsonl_is_not_accepted(tmp_path):
    path = tmp_path / 'changes.jsonl'
    path.write_text('{"original":\n')
    assert read_changes(path)[1]
    path.write_text('')
    assert read_changes(path)[1] == ['no changes extracted']


@pytest.fixture
def inputs(tmp_path):
    repo = tmp_path / 'source'
    repo.mkdir()

    def git(*args):
        return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True)

    git('init')
    git('config', 'user.name', 'Test')
    git('config', 'user.email', 'test@example.invalid')
    (repo / 'lib.py').write_text('value = 1\n')
    git('add', 'lib.py')
    git('commit', '-m', 'Initial')
    git('tag', 'v1')
    (repo / 'lib.py').write_text('value = 2\n')
    git('commit', '-am', 'Fix value')
    note = tmp_path / 'input.md'
    note.write_text('Fix value.\n')
    return repo, note


def test_preparation_preserves_history_and_refuses_existing_runs(tmp_path, inputs):
    repo, note = inputs
    workspace = tmp_path / 'run'
    context = fill_workspace(repo, note, workspace, from_ref='v1')
    assert context['from_revision'] != context['revision']
    assert (workspace / 'codebase' / '.git').is_dir()
    assert (workspace / 'note.md').read_text() == note.read_text()
    assert subprocess.check_output(['git', '-C', str(workspace / 'codebase'), 'rev-list', '--count', 'HEAD'],
                                   text=True).strip() == '2'
    with pytest.raises(ValueError, match='never overwritten'):
        fill_workspace(repo, note, workspace)
    with pytest.raises(ValueError, match='outside'):
        fill_workspace(repo, note, repo / 'run')


@pytest.mark.parametrize('return_code,mutate,expected', [(0, False, True), (1, False, False), (0, True, False)])
def test_extraction_uses_own_contract_and_detects_mutation(tmp_path, inputs, monkeypatch,
                                                        return_code, mutate, expected):
    repo, note = inputs
    workspace = tmp_path / 'run'

    def run(scaffold, **kwargs):
        assert scaffold == 'codex' and kwargs['model'] == ''
        assert Path(kwargs['log_path']).parent == workspace.parent / 'logs'
        assert 'Version context' in kwargs['instruction']
        (workspace / 'changes.jsonl').write_text(json.dumps({
            'id': 'change_1', 'original': 'Fix value.', 'extend': 'Correct the value.', 'github': [], 'type': ['fix'],
        }) + '\n')
        if mutate:
            (workspace / 'codebase' / 'lib.py').write_text('changed\n')
        return RunResult(return_code=return_code,
                         usage={'input_tokens': 12, 'output_tokens': 3})

    monkeypatch.setattr('ingest.chain.extract.run_agent', run)
    report = extract_changes(repo, note, workspace)
    assert report['success'] is expected
    assert report['usage'] == {'input_tokens': 12, 'output_tokens': 3}
    assert not any((workspace / name).exists() for name in
                   ('extraction.json', 'context.json', 'history_references.json', 'agent.jsonl'))


def test_recover_finished_run_but_not_partial_or_modified_output(tmp_path, inputs):
    from ingest.chain.extract import agent_log_path, recover_changes

    repo, note = inputs
    workspace = tmp_path / 'recover'
    context = fill_workspace(repo, note, workspace, from_ref='v1')
    change = {'id': 'change_1', 'original': 'Fix value.', 'extend': 'Correct value.', 'github': [], 'type': ['fix']}
    (workspace / 'changes.jsonl').write_text(json.dumps(change) + '\n')
    log = agent_log_path(workspace)
    log.parent.mkdir()
    log.write_text(json.dumps({'type': 'turn.started'}) + '\n')
    args = (workspace, note.read_text(), context['revision'])
    assert recover_changes(*args) is None
    log.write_text(json.dumps({'type': 'turn.completed', 'usage': {
        'input_tokens': 50, 'cached_input_tokens': 30, 'output_tokens': 10,
    }}) + '\n')
    recovered = recover_changes(*args)
    assert recovered['changes'] == [change] and recovered['usage']['cached_input_tokens'] == 30
    (workspace / 'codebase' / 'lib.py').write_text('changed\n')
    assert recover_changes(*args) is None


def test_startup_error_is_not_masked_by_missing_output(tmp_path, inputs, monkeypatch):
    repo, note = inputs

    def fail(scaffold, **kwargs):
        Path(kwargs['log_path']).write_text(json.dumps({'type': 'raw', 'text': 'Error: No such file or directory (os error 2)'})+'\n')
        return RunResult(return_code=1)

    monkeypatch.setattr('ingest.chain.extract.run_agent', fail)
    report = extract_changes(repo, note, tmp_path / 'failure')
    assert report['success'] is False
    assert report['errors'] == ['agent_exit:1: Error: No such file or directory (os error 2)']


def test_terminal_errors_and_timeouts_are_reported(tmp_path):
    from ingest.chain.extract import agent_failure
    log = tmp_path / 'agent.jsonl'
    log.write_text(json.dumps({'type': 'turn.failed', 'error': {'message': 'Unauthorized Bearer fake-secret'}})+'\n')
    assert agent_failure(log, 1) == 'agent_exit:1: Unauthorized Bearer [REDACTED]'
    assert agent_failure(log, -9) == 'agent_timeout'
    assert agent_failure(log, 0).startswith('agent_exit:0: Unauthorized')


def test_links_only_check_accessibility_and_issue_pr_fallback(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from ingest.chain.extract import filter_github_links
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        assert kwargs['allow_redirects'] is True
        return SimpleNamespace(status_code=404 if '/issues/' in url else 200)
    monkeypatch.setattr('ingest.chain.extract.requests.get', get)
    rows = [{'id': 'change_1', 'github': ['999']}]
    assert filter_github_links(tmp_path / 'run', rows, 'owner/repo') is False
    assert calls == ['https://github.com/owner/repo/issues/999', 'https://github.com/owner/repo/pull/999']
    assert filter_github_links(tmp_path / 'run', rows, 'owner/repo') is False
    assert len(calls) == 2


def test_extraction_repairs_invalid_json_in_same_session(tmp_path, inputs, monkeypatch):
    repo, note = inputs
    calls = []
    def run(scaffold, **kwargs):
        calls.append(kwargs)
        workspace = Path(kwargs['workspace_dir'])
        if len(calls) == 1:
            Path(kwargs['log_path']).write_text('{"type":"thread.started","thread_id":"repair-session"}\n')
            (workspace / 'changes.jsonl').write_text('{broken}\n')
        else:
            assert kwargs['resume_session'] == 'repair-session'
            assert 'invalid JSON' in kwargs['instruction']
            (workspace / 'changes.jsonl').write_text(json.dumps({'id': 'change_1', 'original': 'Reformatted original',
                'extend': 'Correct value.', 'github': [], 'type': ['fix']}) + '\n')
        return RunResult(return_code=0, usage={'input_tokens': 10})
    monkeypatch.setattr('ingest.chain.extract.run_agent', run)
    result = extract_changes(repo, note, tmp_path / 'run')
    assert result['success'] and len(calls) == 2
    assert result['usage']['input_tokens'] == 20


@pytest.mark.parametrize('failure', [404, 403, 429, 'timeout'])
def test_inaccessible_ids_are_removed_without_retrying_extraction(tmp_path, inputs, monkeypatch, failure):
    from types import SimpleNamespace
    import requests
    repo, note = inputs
    workspace = tmp_path / 'run'
    changes = [
        {'id': 'change_1', 'original': 'Fix value.', 'extend': 'Correct value.',
         'github': ['10', '20', '30'], 'type': ['fix']},
        {'id': 'change_2', 'original': 'Fix value.', 'extend': 'Another detail.',
         'github': ['20'], 'type': ['fix']},
    ]
    calls = []
    def get(url, **kwargs):
        if url.endswith('/20'):
            if failure == 'timeout':
                raise requests.Timeout()
            return SimpleNamespace(status_code=failure)
        return SimpleNamespace(status_code=200)
    def run(scaffold, **kwargs):
        calls.append(kwargs)
        (workspace / 'changes.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in changes))
        return RunResult(return_code=0)
    monkeypatch.setattr('ingest.chain.extract.requests.get', get)
    monkeypatch.setattr('ingest.chain.extract.run_agent', run)
    result = extract_changes(repo, note, workspace, repository='owner/repo')
    assert result['success'] and result['errors'] == [] and len(calls) == 1
    saved, errors = read_changes(workspace / 'changes.jsonl')
    assert not errors and len(saved) == 2
    assert saved == [dict(changes[0], github=['10', '30']), dict(changes[1], github=[])]


def test_a_model_catalog_outside_codex_home_is_copied_into_the_workspace_for_container_runs(tmp_path, monkeypatch):
    """The agent container mounts only CODEX_HOME and the workspace; the catalog may be kept elsewhere, e.g. in ~/.codex."""
    import json
    from ingest.chain import extract

    home, shared, workspace = tmp_path / 'codex_home', tmp_path / 'codex_shared', tmp_path / 'run'
    for folder in (home, shared, workspace):
        folder.mkdir()
    (shared / 'codex-models.json').write_text('{"models": []}')
    (home / 'config.toml').write_text(f'model_catalog_json = "{shared}/codex-models.json"\n')
    monkeypatch.setenv('CODEX_HOME', str(home))

    for flag, expected in (('0', None), ('1', str(workspace / '.codex-models.json'))):
        monkeypatch.setenv('INGEST_AGENT_CONTAINER', flag)
        monkeypatch.delenv('CODEX_EXTRA_CONFIG', raising=False)
        extract._resolve_codex_catalog(str(workspace))
        overrides = json.loads(extract.os.environ.get('CODEX_EXTRA_CONFIG') or '[]')
        assert overrides == ([f'model_catalog_json={json.dumps(expected)}'] if expected else [])   # the host reads it in place
    assert (workspace / '.codex-models.json').read_text() == '{"models": []}'

    (home / 'codex-models.json').write_text('{}')   # a catalog inside CODEX_HOME is mounted as it is
    (home / 'config.toml').write_text(f'model_catalog_json = "{home}/codex-models.json"\n')
    monkeypatch.delenv('CODEX_EXTRA_CONFIG', raising=False)
    extract._resolve_codex_catalog(str(workspace))
    assert 'CODEX_EXTRA_CONFIG' not in extract.os.environ


def test_prepare_workspace_leaves_lfs_pointers_alone(tmp_path):
    """A bare mirror holds no LFS objects; with git-lfs on the host the smudge filter would fail the checkout."""
    import subprocess
    from ingest.chain.extract import fill_workspace
    repo = tmp_path / 'source'
    repo.mkdir()
    git = lambda *a: subprocess.run(['git', '-C', str(repo), *a], check=True, capture_output=True, text=True)
    git('init', '-q'); git('config', 'user.name', 'T'); git('config', 'user.email', 't@t')
    (repo / '.gitattributes').write_text('*.bin filter=lfs diff=lfs merge=lfs -text\n')
    pointer = 'version https://git-lfs.github.com/spec/v1\noid sha256:' + '0' * 64 + '\nsize 12\n'
    (repo / 'model.bin').write_text(pointer); (repo / 'lib.py').write_text('x = 1\n')
    git('add', '-A'); git('commit', '-q', '-m', 'v1'); git('tag', 'v1')
    sha = git('rev-parse', 'HEAD').stdout.strip()
    mirror = tmp_path / 'mirrors' / 'acme_lfs.git'
    subprocess.run(['git', 'clone', '-q', '--mirror', str(repo), str(mirror)], check=True)
    note = tmp_path / 'note.md'; note.write_text('Adds a model.\n')
    ws = tmp_path / 'ws'
    context = fill_workspace(mirror, note, ws, ref=sha)
    assert context['revision'] == sha and (ws / 'codebase' / 'lib.py').read_text() == 'x = 1\n'
    assert (ws / 'codebase' / 'model.bin').read_text() == pointer   # still a pointer, never smudged
    assert (ws / 'codebase' / '.git' / 'index').is_file()


def test_extraction_tolerates_files_git_marks_modified_at_checkout(tmp_path):
    from ingest.chain.extract import fill_workspace, validate_workspace
    from tests.chain.test_matching import _crlf_repo
    mirror, row = _crlf_repo(tmp_path)
    note = tmp_path / 'note.md'; note.write_text('Adds a doc.\n')
    ws = tmp_path / 'ws'
    context = fill_workspace(mirror, note, ws, ref=row['to_sha'])
    (ws / 'changes.jsonl').write_text('{"id": "change_1", "original": "Adds a doc.", "extend": "Adds a doc.", "github": [], "type": ["docs"]}\n')
    rows, errors = validate_workspace(ws, 'Adds a doc.\n', context)
    assert errors == [] and len(rows) == 1
    (ws / 'codebase' / 'doc.html').write_bytes(b'tampered\r\n')
    assert 'agent modified the codebase' in validate_workspace(ws, 'Adds a doc.\n', context)[1]


def test_extraction_baseline_handles_paths_git_would_quote(tmp_path):
    from ingest.chain.extract import fill_workspace, validate_workspace
    from tests.chain.test_matching import _crlf_repo
    mirror, row = _crlf_repo(tmp_path, names=('with space.txt', 'caf\u00e9.txt'))
    note = tmp_path / 'note.md'; note.write_text('Adds a doc.\n')
    ws = tmp_path / 'ws'
    context = fill_workspace(mirror, note, ws, ref=row['to_sha'])
    (ws / 'changes.jsonl').write_text('{"id": "change_1", "original": "Adds a doc.", "extend": "Adds a doc.", "github": [], "type": ["docs"]}\n')
    rows, errors = validate_workspace(ws, 'Adds a doc.\n', context)
    assert errors == [] and len(rows) == 1
    (ws / 'codebase' / 'with space.txt').write_bytes(b'tampered\r\n')
    assert 'agent modified the codebase' in validate_workspace(ws, 'Adds a doc.\n', context)[1]
