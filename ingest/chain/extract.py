"""Extract a release's changes from its notes: an agent reads them beside a checkout of B, which it must not modify."""

from __future__ import annotations

import json
import logging
import multiprocessing
import os
import re
import shutil
import stat
import subprocess
import tomllib
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import requests

from ingest.chain.prompts import render_template, write_system_prompt
from ingest.scaffolds.runner import Endpoint, _terminal_error, agent_container_enabled, apply_env_overrides, run_agent
from ingest.utils import gitmirror

CHANGE_TYPES = frozenset({
    'feature', 'fix', 'performance', 'breaking', 'deprecation', 'build', 'docs', 'internal', 'unknown',
})
FIELDS = {'id', 'original', 'extend', 'github', 'type'}
logger = logging.getLogger('ingest.pool')


def read_changes(path: Path) -> tuple[list[dict], list[str]]:
    """The rows of changes.jsonl and their format errors."""
    if not path.is_file() or path.is_symlink():
        return [], ['changes.jsonl is missing or is a symlink']
    rows, errors = [], []
    for line_number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip():
            continue
        prefix = f'line {line_number}: '
        try:
            row = json.loads(line)
        except json.JSONDecodeError as error:
            errors.append(prefix + f'invalid JSON: {error.msg}')
            continue
        if not isinstance(row, dict) or set(row) != FIELDS:
            errors.append(prefix + 'expected exactly id, original, extend, github, type')
            continue
        if row['id'] != f'change_{len(rows) + 1}':
            errors.append(prefix + 'id must be sequential: change_1, change_2, ...')
        if next(iter(row)) != 'id':
            errors.append(prefix + 'id must be the first field')
        for field in ('original', 'extend'):
            if not isinstance(row[field], str) or not row[field].strip():
                errors.append(prefix + f'{field} must be a nonempty string')
        for field in ('github', 'type'):
            values = row[field]
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                errors.append(prefix + f'{field} must be a list of strings')
                continue
            if len(set(values)) != len(values):
                errors.append(prefix + f'{field} contains duplicates')
            if field == 'type' and (not values or not set(values) <= CHANGE_TYPES):
                errors.append(prefix + 'type must contain supported change types')
            if field == 'type' and 'unknown' in values and len(values) > 1:
                errors.append(prefix + 'unknown cannot accompany another type')
        rows.append(row)
    if not rows:
        errors.append('no changes extracted')
    return rows, errors


def _git(codebase: Path, *args: str) -> str:
    return subprocess.run(['git', '-C', str(codebase), *args], check=True, capture_output=True,
                          text=True, timeout=600, env=gitmirror.git_env()).stdout.strip()   # safe.directory, LFS off


def record_tree_baseline(git, codebase: Path, path: Path, *status_args: str) -> None:
    """Write to `path` what git reports as modified right after a pristine checkout, the baseline of `tree_unmodified`:
    line-ending attributes can keep files modified through no agent's doing. Every file is touched first, so that git
    reads it instead of trusting its stat data."""
    for root, dirs, files in os.walk(codebase):
        dirs[:] = [d for d in dirs if d != '.git']
        for name in files:
            try:
                os.utime(os.path.join(root, name), None, follow_symlinks=False)
            except OSError:
                pass
    lines = _status_entries(git, codebase, status_args)
    paths = [entry[1] for entry in lines if 'M' in entry[0]]
    hashes = {p: git(codebase, 'hash-object', '--no-filters', '--', p) for p in paths}
    Path(path).write_text(json.dumps({'lines': lines, 'hashes': hashes}), encoding='utf-8')


_V2_FIELDS = {'1': 8, '2': 9, 'u': 10}   # space-separated fields before the path in porcelain v2 records


def _status_entries(git, codebase: Path, status_args: tuple[str, ...]) -> list[list[str]]:
    """Sorted [status, path] entries ([status, path, source] for a rename) of `git status --porcelain=v2 -z`, with the
    statuses spelled as v1 spells them ('M', '??')."""
    fields = iter(git(codebase, 'status', '--porcelain=v2', '-z', *status_args).split('\0'))
    entries = []
    for record in fields:
        if record[:1] in ('?', '!'):
            entries.append([record[0] * 2, record[2:]])
        elif record[:1] in _V2_FIELDS:
            parts = record.split(' ', _V2_FIELDS[record[0]])
            entry = [parts[1].replace('.', ' ').strip(), parts[-1]]
            if record[0] == '2':
                entry.append(next(fields, ''))   # the rename's source is the next NUL field
            entries.append(entry)
        elif record:
            entries.append(['?', record])
    return sorted(entries)


def tree_unmodified(git, codebase: Path, path: Path, *status_args: str) -> bool:
    """No status entry beyond the recorded baseline, and the files the baseline listed still hold the same bytes."""
    baseline = json.loads(Path(path).read_text(encoding='utf-8')) if Path(path).is_file() else {'lines': [], 'hashes': {}}
    if _status_entries(git, codebase, status_args) != baseline['lines']:
        return False
    return all(git(codebase, 'hash-object', '--no-filters', '--', p) == digest for p, digest in baseline['hashes'].items())


def fill_workspace(codebase: Path, note_path: Path, workspace: Path,
                      ref: str = 'HEAD', from_ref: str | None = None, repository: str | None = None) -> dict:
    """Copy the notes and clone committed source/history into a fresh workspace."""
    codebase, note_path, workspace = codebase.resolve(), note_path.resolve(), workspace.resolve()
    note = note_path.read_text(encoding='utf-8')
    if not note.strip():
        raise ValueError('release note is empty')
    if workspace == codebase or codebase in workspace.parents:
        raise ValueError('workspace must be outside the input codebase')
    if workspace.exists() and any(workspace.iterdir()):
        raise ValueError('workspace must be new or empty; existing runs are never overwritten')
    revision = _git(codebase, 'rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}')
    base = _git(codebase, 'rev-parse', '--verify', '--end-of-options', f'{from_ref}^{{commit}}') if from_ref else None
    shallow = _git(codebase, 'rev-parse', '--is-shallow-repository') == 'true'
    workspace.mkdir(parents=True, exist_ok=True)
    target = workspace / 'codebase'
    subprocess.run(['git', 'clone', '--no-hardlinks', '--no-checkout', '--', str(codebase), str(target)],
                   check=True, capture_output=True, text=True, timeout=600, env=gitmirror.git_env())
    _git(target, 'checkout', '--detach', revision)
    record_tree_baseline(_git, target, workspace / 'codebase.baseline.json')
    (workspace / 'note.md').write_text(note, encoding='utf-8')
    return {'revision': revision, 'from_revision': base, 'shallow': shallow, 'repository': repository}


def drop_codebase(workspace: Path) -> None:
    """Delete the checkout under `workspace`; the read-only tree gets its write bits back first."""
    codebase = workspace / 'codebase'
    if codebase.is_symlink() or not codebase.is_dir():
        return
    for parent, _, _ in os.walk(codebase):
        os.chmod(parent, stat.S_IMODE(os.stat(parent).st_mode) | stat.S_IWUSR)
    shutil.rmtree(codebase, ignore_errors=True)


def agent_log_path(workspace: Path) -> Path:
    return workspace.parent / 'logs' / f'{workspace.name}.jsonl'


def extraction_logs(workspace):
    first = agent_log_path(workspace)
    retries = sorted(first.parent.glob(first.stem + '.attempt-*.jsonl'),
                     key=lambda p: int(p.stem.rsplit('-', 1)[1]))
    return ([first] if first.is_file() else []) + retries


def session_from_log(path):
    if path.is_file():
        for line in path.read_text().splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and (event.get('type') in ('thread.started', 'session.started')
                                            or (event.get('type') == 'system' and event.get('subtype') == 'init')):   # claude
                value = event.get('thread_id') or event.get('session_id')
                if isinstance(value, str) and value:
                    return value
    return None


def github_reference_url(reference: str, repository: str | None) -> str | None:
    if re.fullmatch(r'[1-9]\d*', reference) and repository:
        return f'https://github.com/{repository}/issues/{reference}'
    match = re.fullmatch(r'https://github\.com/([\w.-]+/[\w.-]+)/(issues|pull)/([1-9]\d*)/?(?:[?#].*)?', reference)
    return f'https://github.com/{match[1]}/{match[2]}/{match[3]}' if match else None


def check_github_reference(url: str) -> str | None:
    """None when the URL or its issue/pull twin answers 200 after redirects, else the outcomes."""
    alternate = url.replace('/issues/', '/pull/') if '/issues/' in url else url.replace('/pull/', '/issues/')
    outcomes = []
    for candidate in (url, alternate):
        try:
            response = requests.get(candidate, allow_redirects=True, timeout=15)
        except requests.RequestException:
            outcomes.append('network error')
            continue
        if response.status_code == 200:
            return None
        outcomes.append(f'HTTP {response.status_code}')
    return ' / '.join(outcomes)


def filter_github_links(workspace, rows, repository):
    """Drop the references that do not resolve; True when a row changed."""
    cache_path = agent_log_path(workspace).with_suffix('.links.json')
    valid = set(json.loads(cache_path.read_text())) if cache_path.is_file() else set()
    changed = False
    checked = {}
    for row in rows:
        kept = []
        for reference in row['github']:
            url = github_reference_url(reference, repository)
            if not url:
                continue
            if url in valid:
                kept.append(reference)
                continue
            if url not in checked:
                checked[url] = check_github_reference(url)
            if checked[url] is None:
                valid.add(url)
                kept.append(reference)
        changed |= kept != row['github']
        row['github'] = kept
    if valid:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(sorted(valid)))
    return changed


def validate_workspace(workspace: Path, note: str, context: dict) -> tuple[list, list]:
    rows, errors = read_changes(workspace / 'changes.jsonl')
    if (workspace / 'note.md').read_text(encoding='utf-8') != note:
        errors.append('agent modified note.md')
    target = workspace / 'codebase'
    if _git(target, 'rev-parse', 'HEAD') != context['revision'] or not tree_unmodified(_git, target, workspace / 'codebase.baseline.json'):
        errors.append('agent modified the codebase')
    if not errors and filter_github_links(workspace, rows, context.get('repository')):
        temporary = workspace / 'changes.jsonl.tmp'
        temporary.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')
        temporary.replace(workspace / 'changes.jsonl')
    return rows, errors


def recover_changes(workspace: Path, note: str, revision: str, scaffold: str = 'codex', repository: str | None = None) -> dict | None:
    """The changes and usage of a finished Codex run in `workspace`; None unless its transcript and output validate."""
    from ingest.scaffolds.codex import transcript_usage

    if scaffold != 'codex':
        return None
    logs = extraction_logs(workspace)
    if not logs or not (workspace / 'changes.jsonl').is_file():
        return None
    try:
        events = [json.loads(line) for log in logs for line in log.read_text().splitlines() if line.strip()]
        if not events or not isinstance(events[-1], dict) or events[-1].get('type') != 'turn.completed':
            return None
        rows, errors = validate_workspace(workspace, note, {'revision': revision, 'repository': repository})
        if errors:
            return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    usage = transcript_usage(events)
    tokens = {key: usage[key] for key in ('input_tokens', 'cached_input_tokens', 'output_tokens')}
    return {'changes': rows, 'usage': tokens if any(tokens.values()) else None}


def _resolve_codex_catalog(workspace: str | None = None) -> None:
    """Resolve codex's model catalog before the scaffold replaces HOME. The agent container mounts only
    CODEX_HOME and the workspace, so a catalog kept anywhere else is copied into the workspace."""
    home = Path(os.environ.get('CODEX_HOME') or str(Path.home() / '.codex'))
    config = home / 'config.toml'
    settings = tomllib.loads(config.read_text()) if config.is_file() else {}
    overrides = json.loads(os.environ.get('CODEX_EXTRA_CONFIG') or '[]')
    catalog = settings.get('model_catalog_json')
    for override in overrides:
        if override.partition('=')[0].strip() == 'model_catalog_json':
            catalog = tomllib.loads(override).get('model_catalog_json')
    if not isinstance(catalog, str):
        return
    path = Path(catalog).expanduser()
    if agent_container_enabled() and workspace and path.is_file() and home.resolve() not in path.resolve().parents:
        path = Path(shutil.copyfile(path, Path(workspace) / '.codex-models.json'))
    if str(path) != catalog:
        overrides.append('model_catalog_json=' + json.dumps(str(path)))
        os.environ['CODEX_EXTRA_CONFIG'] = json.dumps(overrides)


HOST_AGENT = {'INGEST_AGENT_CONTAINER': '0',   # extraction and matching agents run on the host, under bubblewrap
              'INGEST_AGENT_SANDBOX': os.environ.get('INGEST_AGENT_SANDBOX', 'bwrap')}


def _run_endpoint_agent(endpoint: Endpoint, scaffold: str, kwargs: dict, env: dict | None = None):
    apply_env_overrides(env or HOST_AGENT)
    apply_env_overrides(endpoint.env_overrides())
    if scaffold == 'codex':
        _resolve_codex_catalog(kwargs.get('workspace_dir'))
    return run_agent(scaffold, **kwargs)


def run_extraction_agent(scaffold: str, endpoint: Endpoint | None, *, env: dict | None = None, **kwargs):
    """One agent session. With an endpoint it runs in a child process, so that its environment overrides stay there."""
    env = env or HOST_AGENT
    if endpoint is None:
        apply_env_overrides(env)
        return run_agent(scaffold, **kwargs)
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context('spawn')) as pool:
        return pool.submit(_run_endpoint_agent, endpoint, scaffold, kwargs, env).result()


def agent_failure(log: Path, return_code: int) -> str | None:
    events = []
    if log.is_file():
        with log.open(encoding='utf-8', errors='replace') as handle:
            for line in deque(handle, maxlen=40):
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    events.append(event)
    if return_code == -9:
        return 'agent_timeout'
    detail = _terminal_error(events)
    if return_code == 0 and not detail:
        return None
    if not detail:
        detail = next((str(e.get('text', '')) for e in reversed(events) if e.get('type') == 'raw'), '')
    detail = re.sub(r'(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]+', '[REDACTED]', detail)
    detail = re.sub(r'(?i)(bearer\s+)\S+', r'\1[REDACTED]', detail)
    return f'agent_exit:{return_code}' + (f': {detail[:500]}' if detail else '')


def extract_changes(codebase: Path, note_path: Path, workspace: Path, *,
                    model: str = '', effort: str = 'low', timeout: int = 600,
                    scaffold: str = 'codex', endpoint: Endpoint | None = None,
                    ref: str = 'HEAD', from_ref: str | None = None, repository: str | None = None,
                    max_attempts: int = 5) -> dict:
    """Run the extraction agent in `workspace`, sending format errors back for correction; returns the report."""
    workspace = workspace.resolve()
    started = time.monotonic()
    note = note_path.read_text(encoding='utf-8')
    context = fill_workspace(codebase, note_path, workspace, ref, from_ref, repository)
    task = {'repository': repository or 'this repository', 'revision': context['revision'],
            'from_revision': context['from_revision'], 'shallow': context['shallow']}
    log = agent_log_path(workspace)
    log.parent.mkdir(parents=True, exist_ok=True)
    system_prompt = write_system_prompt('extract_system.j2', log.with_suffix('.system.md'))
    usage, session = {}, None
    rows, errors, return_code = [], [], 0
    for attempt in range(1, max_attempts + 1):
        attempt_log = log if attempt == 1 else log.with_name(f'{log.stem}.attempt-{attempt}.jsonl')
        logger.debug('EXTRACT_ATTEMPT %s attempt=%s/%s', workspace.parent.name, attempt, max_attempts)
        result = run_extraction_agent(
            scaffold, endpoint, instruction=render_template('extract_task.j2', **task, errors=errors),
            workspace_dir=str(workspace), model=model, log_path=str(attempt_log), timeout=timeout,
            bash_timeout_ms=60_000, reasoning_effort=effort, system_prompt_path=system_prompt,
            **({'resume_session': session} if session else {}),
        )
        return_code = result.return_code
        for key in ('input_tokens', 'cached_input_tokens', 'output_tokens'):
            if key in result.usage:
                usage[key] = usage.get(key, 0) + (result.usage[key] or 0)
        failure = agent_failure(attempt_log, return_code)
        rows, errors = ([], [failure]) if failure else validate_workspace(workspace, note, context)
        if not errors or failure or any('agent modified' in error for error in errors):
            break
        session = session_from_log(attempt_log) or session
        logger.warning('EXTRACT_RETRY %s attempt=%s/%s; %s', workspace.parent.name,
                       attempt, max_attempts, '; '.join(errors))
    return {
        'success': return_code == 0 and not errors, 'model': model, 'scaffold': scaffold,
        'return_code': return_code, 'changes': len(rows), 'errors': errors,
        'elapsed_seconds': time.monotonic() - started, 'usage': usage if any(usage.values()) else None,
    }
