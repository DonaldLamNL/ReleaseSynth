"""Match the changed files of a transition to its extracted changes, in batches; matched files are never redone."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time

from ingest.chain.batching import batch_files, parse_diff
from ingest.chain.collect.mine import matching_scope
from ingest.chain.extract import agent_failure, run_extraction_agent, session_from_log
from ingest.chain.prompts import render_template, write_system_prompt
from ingest.chain.sizes import change_lines, file_lines
from ingest.utils.gitmirror import git_env

USAGE_FIELDS = ('input_tokens', 'cached_input_tokens', 'output_tokens')
logger = logging.getLogger('ingest.pool')


_NO_LFS = ('-c', 'filter.lfs.smudge=', '-c', 'filter.lfs.clean=', '-c', 'filter.lfs.process=', '-c', 'filter.lfs.required=false')


def _source_git(codebase: Path, *args: str) -> str:
    # LFS off: git-lfs would download the files and write into the read-only checkout
    return subprocess.run(['git', '--no-optional-locks', *_NO_LFS, '-C', str(codebase), *args],
                          check=True, capture_output=True, text=True, timeout=600, env=git_env()).stdout.strip()


_STATUS_FLAGS = ('--untracked-files=all', '--ignored', '--ignore-submodules=none')


def _baseline_path(codebase: Path) -> Path:
    return Path(codebase).parent / 'codebase.baseline.json'


def record_baseline(codebase: Path) -> None:
    """Record the status of the pristine read-only checkout."""
    from ingest.chain.extract import record_tree_baseline
    record_tree_baseline(_source_git, codebase, _baseline_path(codebase), *_STATUS_FLAGS)


def verify_codebase(codebase: Path, revision: str) -> None:
    """Raise unless the checkout is still at `revision` and unmodified."""
    from ingest.chain.extract import tree_unmodified
    if _source_git(codebase, 'rev-parse', 'HEAD') != revision or not tree_unmodified(_source_git, codebase, _baseline_path(codebase), *_STATUS_FLAGS):
        raise ValueError('matching codebase was modified')


def prepare_codebase(workspace: Path, mirror: Path, row: dict) -> Path:
    """Clone B and its history once per run, without sharing writable mirror files."""
    codebase = workspace / 'codebase'
    if not codebase.exists():
        temporary = Path(tempfile.mkdtemp(prefix='source-', dir=workspace)) / 'codebase'
        subprocess.run(['git', 'clone', '--no-hardlinks', '--no-checkout', '--', str(mirror.resolve()), str(temporary)],
                       check=True, capture_output=True, timeout=600, env=git_env())
        _source_git(temporary, 'remote', 'set-url', 'origin', f'https://github.com/{row["repo"]}.git')
        _source_git(temporary, 'checkout', '--detach', row['to_sha'])
        _source_git(temporary, 'cat-file', '-e', f'{row["from_sha"]}^{{commit}}')
        temporary.rename(codebase)
        temporary.parent.rmdir()
        fresh = True
    else:
        fresh = False
    for parent, dirs, files in os.walk(codebase, topdown=False, followlinks=False):
        for path in [*(Path(parent) / name for name in files + dirs), Path(parent)]:
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
    if fresh:
        record_baseline(codebase)   # after the chmod, so the baseline sees the tree as every later check will
    verify_codebase(codebase, row['to_sha'])
    return codebase


def validate_assignments(rows: list, change_ids: list[str], files: list[str]) -> list[dict]:
    if not isinstance(rows, list):
        raise ValueError('matching output must be JSONL objects')
    allowed, mentioned, unmatched, seen = set(files), set(), set(), set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'id', 'files'}:
            raise ValueError('each matching row requires only id and files')
        key, paths = row['id'], row['files']
        if not isinstance(key, str) or key not in [*change_ids, 'unmatched'] or key in seen:
            raise ValueError(f'unknown or repeated change id: {key!r}')
        seen.add(key)
        if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
            raise ValueError('files must be a list of paths')
        if len(paths) != len(set(paths)):
            duplicates = sorted(path for path in set(paths) if paths.count(path) > 1)
            raise ValueError(f'duplicate files in {key}: {duplicates[:20]}')
        if unknown := set(paths) - allowed:
            raise ValueError(f'unknown files in {key}: {sorted(unknown)[:20]}; use only paths in changes.diff')
        if key == 'unmatched':
            unmatched.update(paths)
        else:
            mentioned.update(paths)
    if 'unmatched' not in seen:
        raise ValueError('missing unmatched row; include it even when files is empty')
    if overlap := mentioned & unmatched:
        raise ValueError(f'files both matched and unmatched: {sorted(overlap)[:20]}')
    if missing := allowed - mentioned - unmatched:
        raise ValueError(f'{len(missing)} files not assigned: {sorted(missing)[:20]}')
    return rows


def read_assignments(path: Path, change_ids: list[str], files: list[str]) -> list[dict]:
    if not path.is_file() or path.is_symlink():
        raise ValueError('matching.jsonl is missing or is a symlink')
    rows = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as error:
            raise ValueError(f'matching.jsonl line {number}: {error.msg}; write one JSON object per line') from error
    return validate_assignments(rows, change_ids, files)


def latest_workspace(folder: Path, row: dict) -> Path | None:
    """The newest earlier run whose checkout is still at B and unmodified; a modified checkout is deleted."""
    from ingest.chain.extract import drop_codebase
    for run in sorted(folder.glob('run-*'), key=lambda path: path.stat().st_mtime, reverse=True):
        if not (run / 'codebase').is_dir():
            continue
        try:
            verify_codebase(run / 'codebase', row['to_sha'])
            return run
        except (ValueError, subprocess.CalledProcessError):
            drop_codebase(run)
    return None


def recorded_assignments(store, instance_id: str, change_ids: list[str], in_scope: set[str]):
    """What earlier runs already matched: {change_id: files}, unmatched files, usage. A stale batch is dropped and redone."""
    merged, unmatched, usage = {key: set() for key in change_ids}, set(), dict.fromkeys(USAGE_FIELDS, 0)
    for batch, entry in store.batches(instance_id).items():
        rows = entry['assignments']
        if any(item['id'] != 'unmatched' and item['id'] not in merged for item in rows):
            store.drop_batch(instance_id, batch)   # refers to a change that no longer exists
            continue
        for item in rows:
            (unmatched if item['id'] == 'unmatched' else merged[item['id']]).update(set(item['files']) & in_scope)
        for field in usage:
            usage[field] += (entry.get('usage') or {}).get(field, 0) or 0
    return merged, unmatched, usage


def match_batch(row, config, workspace: Path, codebase: Path, key: str, label: str, changes_text: str,
                group: list, change_ids: list[str], system_prompt: Path) -> tuple[list[dict], dict]:
    """One agent run over one batch of file diffs; invalid output gets corrected in the same session."""
    files, patch = [item.path for item in group], b''.join(item.content for item in group)
    run = Path(tempfile.mkdtemp(prefix=f'{key}-', dir=workspace))
    (run / 'changes.jsonl').write_text(changes_text)
    (run / 'changes.diff').write_bytes(patch)
    (run / 'codebase').symlink_to(codebase, target_is_directory=True)
    usage, rejected, session = dict.fromkeys(USAGE_FIELDS, 0), None, None
    for attempt in range(1, config.matching_attempts + 1):
        logger.debug('MATCH_BATCH %s %s attempt=%s/%s', row['instance_id'], label, attempt, config.matching_attempts)
        log = workspace / f'{run.name}.attempt-{attempt}.jsonl'
        result = run_extraction_agent(
            config.scaffold, config.endpoint, workspace_dir=str(run),
            instruction=render_template('match_task.j2', from_sha=row['from_sha'], to_sha=row['to_sha'],
                                      files=json.dumps(files), error=rejected),
            model=config.model, log_path=str(log), timeout=config.timeout,
            bash_timeout_ms=60_000, reasoning_effort=config.effort, system_prompt_path=system_prompt,
            **({'resume_session': session} if session else {}))
        session = session_from_log(log) or session
        for field in usage:
            usage[field] += result.usage.get(field, 0) or 0
        if (run / 'changes.jsonl').read_text() != changes_text or (run / 'changes.diff').read_bytes() != patch:
            raise ValueError(f'{key}: agent modified matching inputs')
        if not (run / 'codebase').is_symlink() or (run / 'codebase').resolve() != codebase.resolve():
            raise ValueError(f'{key}: agent replaced the shared codebase link')
        verify_codebase(codebase, row['to_sha'])
        try:
            if error := agent_failure(log, result.return_code):
                raise ValueError(error)
            return read_assignments(run / 'matching.jsonl', change_ids, files), usage
        except ValueError as error:
            logger.warning('MATCH_RETRY %s %s attempt=%s/%s; %s', row['instance_id'], key, attempt, config.matching_attempts, error)
            if attempt == config.matching_attempts:
                raise ValueError(f'{key}: {error}') from error
            rejected = str(error)


def plan_matching(row, mirror, config, store) -> dict:
    """What is left to match: the in-scope files of A..B that no recorded batch covers, cut into `batches` of
    (key, group). Each batch is an independent agent run."""
    changes = row['extraction']['changes']
    change_ids = [change['id'] for change in changes]
    if not change_ids or len(set(change_ids)) != len(change_ids) or 'unmatched' in change_ids:
        raise ValueError('matching requires unique extracted change IDs')
    patch = subprocess.check_output([
        'git', '-C', str(mirror), 'diff', '--no-ext-diff', '--no-textconv', '--no-color',
        '--src-prefix=a/', '--dst-prefix=b/', row['from_sha'], row['to_sha'], '--'], timeout=600, env=git_env())
    items = [item for item in parse_diff(patch) if matching_scope(item.path)]
    merged, unmatched, usage = recorded_assignments(store, row['instance_id'], change_ids, {item.path for item in items})
    matched = set().union(unmatched, *merged.values())
    remaining = [item for item in items if item.path not in matched]
    plan = {'change_ids': change_ids, 'merged': merged, 'unmatched': unmatched, 'usage': usage, 'batches': []}
    if remaining:
        folder = (config.work_dir.parent / 'matching' / row['instance_id']).resolve()
        folder.mkdir(parents=True, exist_ok=True)
        workspace = latest_workspace(folder, row) or Path(tempfile.mkdtemp(prefix='run-', dir=folder))
        taken = [int(key[6:]) for key in store.batches(row['instance_id']) if key[6:].isdigit()]
        groups = batch_files(remaining, config.matching_max_lines)
        plan.update(workspace=workspace, codebase=prepare_codebase(workspace, mirror, row),
                    changes_text=''.join(json.dumps(change, ensure_ascii=False) + '\n' for change in changes),
                    system_prompt=write_system_prompt('match_system.j2', workspace / 'AGENTS.system.md'),
                    batches=[(f'batch_{max(taken, default=0) + number:04d}', group) for number, group in enumerate(groups, 1)])
    return plan


def run_planned_batch(row, config, plan: dict, index: int, store) -> tuple[list[dict], dict]:
    """Run one batch of a plan and record its verified rows in `store`."""
    key, group = plan['batches'][index]
    rows, usage = match_batch(row, config, plan['workspace'], plan['codebase'], key, f'{index + 1}/{len(plan["batches"])}',
                              plan['changes_text'], group, plan['change_ids'], plan['system_prompt'])
    store.add_batch(row['instance_id'], key, rows, usage)
    return rows, usage


def match_seed(row, mirror, config, store):
    """Match the changed source files of A..B to the extracted changes. Files that recorded batches cover are kept;
    the rest is batched and sent to the agent, one batch after another. A success carries `file_lines` ({path: [added,
    deleted]} of the in-scope files) and each change's `lines`."""
    started = time.monotonic()
    status = {'model': config.model, 'scaffold': config.scaffold}
    usage = dict.fromkeys(USAGE_FIELDS, 0)
    try:
        plan = plan_matching(row, mirror, config, store)
        merged, unmatched, usage = plan['merged'], plan['unmatched'], plan['usage']
        for index in range(len(plan['batches'])):
            rows, batch_usage = run_planned_batch(row, config, plan, index, store)
            for field in usage:
                usage[field] += batch_usage[field]
            for item in rows:
                (unmatched if item['id'] == 'unmatched' else merged[item['id']]).update(item['files'])
        lines = {path: counts for path, counts in file_lines(mirror, row['from_sha'], row['to_sha']).items() if matching_scope(path)}
        return {'success': True, 'status': {**status, 'reason': None, 'elapsed_seconds': time.monotonic() - started, 'usage': usage},
                'assignments': change_lines([{'id': key, 'files': sorted(files)} for key, files in merged.items()], lines),
                'unmatched': sorted(unmatched), 'file_lines': lines}
    except Exception as error:
        return {'success': False, 'status': {**status, 'reason': str(error), 'elapsed_seconds': time.monotonic() - started,
                                             'usage': usage}, 'assignments': [], 'unmatched': [], 'file_lines': {}}
