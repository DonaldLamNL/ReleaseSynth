"""Build one Docker environment per transition at version B: an agent builds it, the harness checks and archives it."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from packaging.version import InvalidVersion, Version

from ingest.chain.collect.mine import classify_path
from ingest.chain.extract import agent_failure, agent_log_path, run_extraction_agent, session_from_log
from ingest.chain.grader import calls_docker
from ingest.chain.matching import USAGE_FIELDS, prepare_codebase
from ingest.chain.prompts import render_template, write_system_prompt
from ingest.utils.docker import (persist_image, remove_labeled_containers, remove_untagged_leaks, task_container_name,
                                 task_image_name, task_image_reference_filters)
from ingest.utils.gitmirror import git_env

logger = logging.getLogger('ingest.pool')
DELIVERABLES = ('Dockerfile', 'run_tests.sh', 'rebuild.sh', 'test_files.txt', 'test_logs.txt', 'status.json')
MARKER = re.compile(r'^CHAIN_TEST (.+) EXIT (-?\d+)\s*$', re.M)
LOG_HEAD, LOG_TAIL = 64 * 1024, 1024 * 1024   # what is kept of test_logs.txt
_FORBIDDEN = re.compile(r'^\s*(COPY|ADD|ENTRYPOINT)\b', re.M | re.I)
_TEMPLATE = Path(__file__).parent / 'prompts' / 'build_run_tests.sh'
_INSPECT = Path(__file__).parent / 'prompts' / 'build_inspect.sh'
CONTRACT = 'deps-only'   # the image installs dependencies only; rebuild.sh builds the project offline
REBUILD = re.compile(r'^CHAIN_REBUILD EXIT (-?\d+)\s*$', re.M)
REBUILD_SCRIPT = 'cd /testbed; bash /workspace/rebuild.sh; echo "CHAIN_REBUILD EXIT $?"'
TESTS_SCRIPT = 'cd /testbed; bash /workspace/run_tests.sh "$@"'
REPLAY_TIMEOUT = 3 * 3600
KEPT = ('TASK.md', 'AGENTS.md', 'changes.jsonl', 'reference.Dockerfile', 'harness_logs.txt', 'rebuild_logs.txt', 'check.sh')


def _version(text: str | None) -> Version | None:
    try:
        return Version(text) if text else None
    except InvalidVersion:
        return None


def closest(candidates: list[dict], target: str | None) -> dict:
    """The closest version at or below `target`, else the nearest above it; unparsable versions lose to parsable ones."""
    wanted = _version(target)
    parsed = [(version, row) for row in candidates if (version := _version(row.get('version'))) is not None]
    if wanted is None or not parsed:
        return candidates[-1]
    lower = [pair for pair in parsed if pair[0] <= wanted]
    return max(lower, key=lambda pair: pair[0])[1] if lower else min(parsed, key=lambda pair: pair[0])[1]


def pick_reference(row: dict, built: list[tuple[str, str]], transitions: dict[str, dict]) -> dict | None:
    """The closest-version successful build of the same repository, or None."""
    chain = [{'instance_id': key, 'dockerfile': dockerfile, 'version': transitions[key].get('to_version'),
              'date': (transitions[key].get('to_date') or '')[:10]} for key, dockerfile in built
             if key != row['instance_id'] and key in transitions]
    if chain:
        return {'source': 'chain', **closest(chain, row.get('to_version'))}
    return None


def changed_test_files(matching: dict) -> list[str]:
    """The test files among the changed files of A..B, matched or not."""
    paths = {path for item in matching.get('assignments') or [] for path in item['files']} | set(matching.get('unmatched') or [])
    return sorted(path for path in paths if classify_path(path) == 'tests' and not any(char.isspace() for char in path))


def existing_at(mirror: Path, revision: str, paths: list[str]) -> list[str]:
    if not paths:
        return []
    listed = subprocess.run(['git', '-C', str(mirror), 'ls-tree', '-r', '-z', '--name-only', revision, '--', *paths],
                            check=True, capture_output=True, timeout=600, env=git_env()).stdout.decode('utf-8', 'replace')
    present = set(listed.split('\0'))
    return [path for path in paths if path in present]


def listed_test_files(mirror: Path, revision: str, matching: dict, cap: int) -> list[str]:
    """The changed test files that exist at B, at most `cap`, taken in turn from each change."""
    present = set(existing_at(mirror, revision, changed_test_files(matching)))
    groups = [sorted(path for path in item['files'] if path in present) for item in matching.get('assignments') or []]
    groups.append(sorted(path for path in matching.get('unmatched') or [] if path in present))
    picked: dict[str, None] = {}
    for index in range(max(map(len, groups), default=0)):
        picked.update((group[index], None) for group in groups if index < len(group))
    return sorted(list(picked)[:cap])


def check_delivery(workspace: Path, mirror: Path, row: dict, max_test_files: int, check: str | None = None) -> tuple[dict, list[str]]:
    """Check the delivered files without running anything: (result fields, errors). `check`: the harness's check.sh."""
    errors: list[str] = []
    missing = [name for name in DELIVERABLES if not (workspace / name).is_file() or (workspace / name).is_symlink()]
    if missing:
        return {}, [f'missing deliverables: {", ".join(missing)}']
    try:
        status = json.loads((workspace / 'status.json').read_text(encoding='utf-8'))
    except ValueError as error:
        return {}, [f'status.json is not valid JSON: {error}']
    if not isinstance(status, dict) or status.get('finished') is not True:
        reason = status.get('reason') if isinstance(status, dict) else ''
        return {}, [f'agent did not finish: {reason or "no reason given"}']
    if check is not None and ((workspace / 'check.sh').read_text(encoding='utf-8', errors='replace') if (workspace / 'check.sh').is_file() else None) != check:
        errors.append('check.sh was modified or removed; it is the harness\'s final check, run it as it is')
    dockerfile = (workspace / 'Dockerfile').read_text(encoding='utf-8')
    if _FORBIDDEN.search(dockerfile):
        errors.append('Dockerfile uses COPY, ADD or ENTRYPOINT')
    if row['to_sha'] not in dockerfile:
        errors.append(f'Dockerfile does not check out {row["to_sha"]}')
    run_tests = (workspace / 'run_tests.sh').read_text(encoding='utf-8')
    if 'CHAIN_TEST' not in run_tests:
        errors.append('run_tests.sh lost its CHAIN_TEST loop')
    rebuild = (workspace / 'rebuild.sh').read_text(encoding='utf-8')
    for name, script in (('run_tests.sh', run_tests), ('rebuild.sh', rebuild)):
        if calls_docker(script):
            errors.append(f'{name} calls docker; the harness runs it inside the container')
    files = [line.strip() for line in (workspace / 'test_files.txt').read_text(encoding='utf-8').splitlines() if line.strip()]
    if not files or len(files) != len(set(files)) or len(files) > max_test_files:
        errors.append(f'test_files.txt must list 1 to {max_test_files} distinct paths')
    elif absent := sorted(set(files) - set(existing_at(mirror, row['to_sha'], files))):
        errors.append(f'test_files.txt paths missing at B: {", ".join(absent[:5])}')
    log = (workspace / 'test_logs.txt').read_text(encoding='utf-8', errors='replace')
    tests = {path.strip(): int(code) for path, code in MARKER.findall(log)}
    passed = sum(code == 0 for code in tests.values())
    if set(tests) != set(files):
        errors.append(f'test_logs.txt has CHAIN_TEST lines for {len(tests)} files, test_files.txt lists {len(files)}')
    if status.get('tests_run') != len(tests) or status.get('tests_passed') != passed:
        errors.append(f'status.json reports {status.get("tests_run")} run and {status.get("tests_passed")} passed; '
                      f'test_logs.txt shows {len(tests)} and {passed}')
    if not passed:
        errors.append('no test file passed')
    return {'dockerfile': dockerfile, 'run_tests': run_tests, 'rebuild': rebuild,
            'test_files': files, 'tests': tests}, errors


def inspect_image(image: str, name: str) -> list[str]:
    """What prompts/build_inspect.sh finds in `image`; untracked paths are grouped by top-level directory."""
    run = subprocess.run(['docker', 'run', '--rm', '-i', '--network', 'none', '--name', name, image, 'bash', '-s'],
                         input=_INSPECT.read_text(encoding='utf-8'), capture_output=True, text=True, errors='replace', timeout=1800)
    groups: dict[str, int] = {}
    findings = []
    for line in run.stdout.splitlines():
        kind, _, path = line.partition(' ')
        if kind == 'UNTRACKED':
            top = path.split('/', 1)[0] + '/' if '/' in path else path
            groups[top] = groups.get(top, 0) + 1
        elif kind in ('NOGIT', 'COPY', 'NODECOPY'):
            findings.append(line)
    findings += [f'UNTRACKED {top}' + (f' ({count} files)' if count > 1 else '') for top, count in groups.items()]
    return findings


def _docker(args: list[str], timeout: int = REPLAY_TIMEOUT) -> tuple[int | None, str]:
    """(exit code, log) of one docker command; None when it ran over `timeout`."""
    try:
        run = subprocess.run(['docker', *args], capture_output=True, text=True, errors='replace', timeout=timeout)
        return run.returncode, (run.stdout or '') + (run.stderr or '')
    except subprocess.TimeoutExpired as error:
        return None, f'{error.stdout or ""}\n[harness] docker {args[0]} ran over {timeout}s\n'


def replay(image: str, workspace: Path, files: list[str], name: str, cpus: int) -> tuple[int | None, dict[str, int], str]:
    """Run rebuild.sh in a container without network, commit it, then run run_tests.sh in the commit with network.
    Returns (rebuild.sh's exit code or None, CHAIN_TEST results, log)."""
    limit = ['--cpus', str(cpus)] if cpus else []
    built = f'{image}-replay'
    _docker(['rm', '-f', name, f'{name}-tests'], timeout=600)
    code, log = _docker(['run', '--network', 'none', '--name', name, *limit, '-v', f'{workspace}:/workspace:ro', image, 'bash', '-c', REBUILD_SCRIPT])
    found = REBUILD.findall(log)
    rebuilt = int(found[-1]) if found else None
    log = f'== rebuild.sh without network ==\n{log}\n'
    try:
        if rebuilt != 0:
            return rebuilt, {}, log
        committed, note = _docker(['commit', name, built], timeout=1800)
        if committed != 0:
            return None, {}, f'{log}[harness] docker commit failed: {note[-300:]}\n'
        _, tests_log = _docker(['run', '--rm', '--name', f'{name}-tests', *limit, '-v', f'{workspace}:/workspace:ro', built, 'bash', '-c', TESTS_SCRIPT, '_', *files])
        return 0, {path.strip(): int(c) for path, c in MARKER.findall(tests_log)}, f'{log}== run_tests.sh with the network ==\n{tests_log}'
    finally:
        _docker(['rm', '-f', name, f'{name}-tests'], timeout=600)
        _docker(['rmi', '-f', built], timeout=600)


def harness_check(image: str, workspace: Path, files: list[str], container: str, cpus: int) -> tuple[dict[str, int], dict, list[str]]:
    """Inspect the image, then replay the final check; returns (the harness's test results, what it saw, errors)."""
    findings = inspect_image(image, f'{container}-inspect')
    if findings:
        return {}, {'findings': findings}, [
            'the image holds build output or a copy of the project, which belongs to rebuild.sh, not the Dockerfile: '
            + '; '.join(findings[:12])]
    code, tests, log = replay(image, workspace, files, f'{container}-replay', cpus)
    (workspace / 'harness_logs.txt').write_text(log[:LOG_HEAD] + ('\n... [truncated] ...\n' + log[-LOG_TAIL:] if len(log) > LOG_HEAD + LOG_TAIL else log[LOG_HEAD:]),
                                               encoding='utf-8')
    if code != 0:
        return {}, {'rebuild_exit': code}, [f'the harness replay: rebuild.sh exited {code} without network; the solver builds offline (harness_logs.txt)']
    errors = []
    if missing := sorted(set(files) - set(tests)):
        errors.append(f'the harness replay: no CHAIN_TEST line for {len(missing)} file(s), e.g. {", ".join(missing[:3])} (harness_logs.txt)')
    if not any(c == 0 for c in tests.values()):
        errors.append('the harness replay: no test file passed (harness_logs.txt)')
    return tests, {'rebuild_exit': code, 'network': 'rebuild offline, tests online', 'run': len(tests), 'passed': sum(c == 0 for c in tests.values())}, errors


def _image_exists(image: str) -> bool:
    return subprocess.run(['docker', 'image', 'inspect', image], check=False, capture_output=True, timeout=120).returncode == 0


def release_docker(instance_id: str) -> None:
    """Remove this transition's containers and images, by label and exact reference only."""
    remove_labeled_containers(instance_id)
    listed = subprocess.run(['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}',
                             *(arg for value in task_image_reference_filters(instance_id, 'chain') for arg in ('--filter', value))],
                            check=False, capture_output=True, text=True, timeout=120)
    images = sorted(set((listed.stdout or '').split()))
    if images:
        subprocess.run(['docker', 'rmi', '-f', *images], check=False, capture_output=True, timeout=600)
    remove_untagged_leaks(instance_id)


def tidy(workspace: Path) -> None:
    """Keep the deliverables and prompts; truncate the test log; drop everything else the agent left."""
    log = workspace / 'test_logs.txt'
    if log.is_file() and log.stat().st_size > LOG_HEAD + LOG_TAIL:
        data = log.read_bytes()
        log.write_bytes(data[:LOG_HEAD] + b'\n... [truncated by the harness] ...\n' + data[-LOG_TAIL:])
    for path in workspace.iterdir():
        if path.name in DELIVERABLES or path.name in KEPT:
            continue
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path, ignore_errors=True)


def build_environment(row: dict, mirror: Path, config, changes: list[dict], matching: dict, reference: dict | None) -> dict:
    """Build and check the environment of one transition; returns the stage report."""
    started, key = time.monotonic(), row['instance_id']
    files = listed_test_files(mirror, row['to_sha'], matching, config.max_test_files)
    folder = (config.work_dir / key).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix='run-', dir=folder))
    (workspace / 'codebase').symlink_to(prepare_codebase(folder, mirror, row), target_is_directory=True)
    (workspace / 'changes.jsonl').write_text(''.join(json.dumps(change, ensure_ascii=False) + '\n' for change in changes), encoding='utf-8')
    (workspace / 'test_files.txt').write_text(''.join(path + '\n' for path in files), encoding='utf-8')
    shutil.copyfile(_TEMPLATE, workspace / 'run_tests.sh')
    (workspace / 'rebuild.sh').write_text('#!/bin/bash\n', encoding='utf-8')
    if reference:
        (workspace / 'reference.Dockerfile').write_text(reference['dockerfile'], encoding='utf-8')
    image, container = task_image_name(key, 'chain'), task_container_name(key, 'chain')
    names = {'image_tag': image, 'container': container, 'docker_platform': config.docker_platform}
    check = render_template('build_check.sh.j2', workspace=str(workspace), **names)
    (workspace / 'check.sh').write_text(check, encoding='utf-8')
    task = {'repository': row['repo'], 'to_version': row.get('to_version'), 'to_tag': row.get('to_tag'), 'to_sha': row['to_sha'],
            'to_date': (row.get('to_date') or '')[:10], 'from_tag': row.get('from_tag'), 'reference': reference,
            'workspace': str(workspace), 'max_test_files': config.max_test_files, 'listed': len(files), **names}
    template = f"build_task_{reference['source'] if reference else 'cold'}.j2"
    log = agent_log_path(workspace)
    system_prompt = write_system_prompt('build_system.j2', log.with_suffix('.system.md'), **names)
    env = {'INGEST_AGENT_CONTAINER': '1', 'INGEST_RUN_CPUS': str(config.cpus), 'INGEST_BUILD_CPUS': str(config.cpus)}
    usage, session, result, errors, failure, seen = dict.fromkeys(USAGE_FIELDS, 0), None, {}, [], None, {}
    try:
        for attempt in range(1, config.build_attempts + 1):
            attempt_log = log if attempt == 1 else log.with_name(f'{log.stem}.attempt-{attempt}.jsonl')
            run = run_extraction_agent(
                config.scaffold, config.endpoint, env=env, instruction=render_template(template, **task, error='; '.join(errors)),
                workspace_dir=str(workspace), model=config.model, log_path=str(attempt_log), timeout=config.timeout,
                bash_timeout_ms=3_600_000, reasoning_effort=config.effort, system_prompt_path=system_prompt,
                instance_id=key, lane='chain', **({'resume_session': session} if session else {}))
            for field in usage:
                usage[field] += run.usage.get(field, 0) or 0
            failure = agent_failure(attempt_log, run.return_code)
            if failure:
                errors = [failure]
                break
            result, errors = check_delivery(workspace, mirror, row, config.max_test_files, check)
            if not errors and not _image_exists(image):
                errors = [f'image {image} does not exist']
            if not errors:
                result['tests'], seen, errors = harness_check(image, workspace, result['test_files'], container, config.cpus)
            if not errors or (workspace / 'status.json').is_file() and 'agent did not finish' in errors[0]:
                break
            session = session_from_log(attempt_log) or session
            logger.warning('BUILD_RETRY %s attempt=%s/%s; %s', key, attempt, config.build_attempts, '; '.join(errors))
        archive = None
        if not errors:   # archives live in <image store>/<contract>/
            store = Path(config.image_store) / CONTRACT
            (store / f"{image.split(':', 1)[1]}.tar.zst").unlink(missing_ok=True)   # persist_image would keep an old one
            archive = persist_image(image, store)
            if archive is None:
                errors = ['image archive failed: docker save or zstd error']
    finally:
        release_docker(key)
        tidy(workspace)
    kept = tuple(k for k in (reference or {}) if k != 'dockerfile')
    return {'success': not errors, 'reason': '; '.join(errors) or None, 'elapsed_seconds': time.monotonic() - started,
            'usage': usage if any(usage.values()) else None, 'archive': str(archive) if not errors else None, 'workspace': str(workspace),
            'checks': {'verified_by': 'harness', 'contract': CONTRACT, **seen},
            'result': {**result, 'reference': {k: reference[k] for k in kept} if reference else None} if not errors else {}}
