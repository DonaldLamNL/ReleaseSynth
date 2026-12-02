"""Synthesize one DeepSWE-shaped task per seed (a matched change on a built environment); gates G1-G6 accept it."""

from __future__ import annotations

import base64
import collections
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path

from ingest.chain.collect.mine import classify_path
from ingest.chain.extract import agent_failure, agent_log_path, run_extraction_agent, session_from_log
from ingest.chain.grader import (INPUTS, answer_files, delivery_errors, join_tests, known_tests,
                                 read_steps, restore_lists, settle, split_patches, task_config, write_restore_lists)
from ingest.chain.matching import USAGE_FIELDS
from ingest.scaffolds.runner import cpu_limit_args
from ingest.chain.prompts import render_template, write_system_prompt
from ingest.chain.source_files import source_path
from ingest.chain.stages import INTERRUPTED, PROVIDER_ERROR, VERIFIER_CPUS, VERIFIER_MEMORY_MB, VERIFIER_TIMEOUT, StageConfig
from ingest.chain.store import FAILED, SEED_DB, SUCCESS, ChainFiles, SeedDB
from ingest.chain.synthdb import SYNTH_DB, SynthDB
from ingest.utils.docker import remove_labeled_containers, task_container_name, task_image_name
from ingest.utils.gitmirror import git_env
from ingest.utils.jsonl import iter_jsonl

logger = logging.getLogger('ingest.pool')
PROMPTS = Path(__file__).parent / 'prompts'
SYNTH_VERSION = 'v1.5'   # generation of the prompts and gates, kept in every record
GRADER = Path(__file__).parent / 'grader.py'
LEAKSCAN = PROMPTS / 'synth_leakscan.py'   # G3's scan, run inside the gate's container
CLEAN = PROMPTS / 'synth_clean.py'         # deletes what clean.txt lists, in the gate (G1) and in the task image
IMAGE_SCRIPT = PROMPTS / 'synth_image.sh'  # the task image from the B image; environment/Dockerfile and G6 both run it
FINAL = PROMPTS / 'synth_final.sh'         # G6: the task as it ships, graded with the reference solution
# [[verifier.collect]]: the solver's committed work as model.patch (task.toml, and G6 for the reference solution)
COLLECT = ('cd /testbed && mkdir -p /logs/artifacts && git config --global --add safe.directory /testbed && '
           'git diff --binary "$(git rev-list --max-parents=0 HEAD)" HEAD > /logs/artifacts/model.patch')
CLEAN_TEMPLATE = ('# clean.txt: what the harness deletes after setup.sh and before the mask, one absolute path per line\n'
                  '# (* and ** allowed; files of the repository as /testbed/...). Empty when nothing needs to go.\n')
NUMBER, HASH = re.compile(r'#?(\d+)$'), re.compile(r'\b[0-9a-f]{7,40}\b')
DIFF_CAP = 1_500_000            # bytes of each diff handed to the agent
LOG_KEEP = 256 * 1024           # tail of check_logs.txt kept in the workspace


# ---------------- inputs ----------------

def _git(cwd: Path, *args: str, binary: bool = False, timeout: int = 1800) -> str | bytes:
    out = subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, timeout=timeout, env=git_env()).stdout
    return out if binary else out.decode('utf-8', 'replace')


def resolve_commits(mirror: Path, row: dict, change: dict) -> tuple[list[str], str | None]:
    """The commits of A..B that the change's note cites: a PR's merge commit, commits whose subject carries the PR
    number, or hashes quoted in `extend`. Returns (commits, how they were found); ([], None) when nothing resolves."""
    span = f'{row["from_sha"]}..{row["to_sha"]}'
    plain = [line.split('\x02', 1) for line in _git(mirror, 'log', '--no-merges', '--format=%H%x02%s', span).splitlines() if '\x02' in line]
    merges = [line.split('\x02', 1) for line in _git(mirror, 'log', '--merges', '--first-parent', '--format=%H%x02%s', span).splitlines() if '\x02' in line]
    by_merge, by_subject = collections.defaultdict(list), collections.defaultdict(list)
    for sha, subject in merges:
        if subject.startswith('Merge pull request #'):
            by_merge[subject.split('#', 1)[1].split()[0]].append(sha)
    for sha, subject in plain:
        for number in re.findall(r'#(\d+)', subject):
            by_subject[number].append(sha)
    refs = [m.group(1) for r in change.get('github') or [] if (m := NUMBER.search(str(r).rstrip('/')))]
    chosen, how = [], None
    for ref in refs:
        if ref in by_merge:
            chosen += by_merge[ref]; how = how or 'merge'
        elif ref in by_subject:
            chosen += by_subject[ref]; how = how or 'subject'
    if not chosen:
        cited = {c for c in HASH.findall(change.get('extend') or '') if not c.isdigit()}
        chosen = [sha for sha, _ in plain if any(sha.startswith(c) for c in cited)]
        how = 'hash' if chosen else None
    return list(dict.fromkeys(chosen)), how


def _cap(data: bytes, cap: int = DIFF_CAP) -> bytes:
    return data if len(data) <= cap else data[:cap] + b'\n\n[... truncated by the harness: the full diff is in the git history ...]\n'


def split_diffs(mirror: Path, row: dict, files: list[str]) -> tuple[bytes, bytes]:
    """(code.diff, test.diff): the A..B diff of the matched files, tests apart."""
    tests = [p for p in files if classify_path(p) == 'tests']
    code = [p for p in files if p not in tests]
    diff = lambda paths: _cap(_git(mirror, 'diff', '--binary', row['from_sha'], row['to_sha'], '--', *paths, binary=True)) if paths else b''
    return diff(code), diff(tests)


def prepare_checkout(workspace: Path, mirror: Path, row: dict) -> Path:
    """A writable clone of B for the agent to edit; the patches are cut from it with git."""
    codebase = workspace / 'codebase'
    subprocess.run(['git', 'clone', '--no-hardlinks', '--no-checkout', '--', str(mirror.resolve()), str(codebase)],
                   check=True, capture_output=True, timeout=600, env=git_env())
    _git(codebase, 'remote', 'set-url', 'origin', f'https://github.com/{row["repo"]}.git')
    _git(codebase, '-c', 'filter.lfs.smudge=', '-c', 'filter.lfs.required=false', 'checkout', '--detach', row['to_sha'])
    _git(codebase, 'config', 'user.email', 'synth@ingest')
    _git(codebase, 'config', 'user.name', 'synth')
    return codebase


# ---------------- environment image ----------------

def image_loaded(image: str) -> bool:
    return subprocess.run(['docker', 'image', 'inspect', image], check=False, capture_output=True, timeout=120).returncode == 0


def image_user(image: str) -> str:
    """The user an image's containers run as by default ('' for root)."""
    try:
        run = subprocess.run(['docker', 'image', 'inspect', '-f', '{{.Config.User}}', image], check=False, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return run.stdout.strip() if run.returncode == 0 else ''


def archive_location(archive: str, config: StageConfig) -> Path:
    """Where a build's archive lies under `config.image_store`, by the name it was recorded with."""
    from ingest.chain.build import CONTRACT
    return Path(config.image_store) / CONTRACT / archive.rstrip('/').rsplit('/', 1)[-1]


def ensure_image(archive: str, image: str, config: StageConfig) -> str:
    """Make the B image available as `image`, loading its archive when it is not. Returns the name the archive carries,
    which an exported task starts FROM; that name is untagged here, out of reach of the build stage's cleanup."""
    path = archive_location(archive, config)
    note = path.with_name(path.name + '.from')
    if image_loaded(image) and note.is_file():
        return note.read_text(encoding='utf-8').strip()
    if not path.is_file():
        raise RuntimeError(f'environment archive missing: {path}')
    with path.open('rb') as source:
        unzstd = subprocess.Popen(['zstd', '-dc'], stdin=source, stdout=subprocess.PIPE)
        load = subprocess.run(['docker', 'load'], stdin=unzstd.stdout, capture_output=True, text=True, timeout=3600)
        unzstd.stdout.close()
        unzstd.wait(timeout=60)
    loaded = re.findall(r'Loaded image: (\S+)', load.stdout)
    if load.returncode or not loaded:
        raise RuntimeError(f'docker load failed for {path.name}: {(load.stderr or load.stdout)[-300:]}')
    source = loaded[0]
    if source != image:
        subprocess.run(['docker', 'tag', source, image], check=True, capture_output=True, timeout=120)
        subprocess.run(['docker', 'rmi', source], check=False, capture_output=True, timeout=120)   # untags only: `image` holds it
    note.write_text(source, encoding='utf-8')
    return source


# ---------------- delivery and gates ----------------

def read_status(workspace: Path) -> dict | str:
    """status.json as a dict, or the reason it is unusable."""
    path = workspace / 'status.json'
    if not path.is_file():
        return 'no status.json'
    try:
        status = json.loads(path.read_text(encoding='utf-8'))
    except ValueError as error:
        return f'status.json is not valid JSON: {error}'
    return status if isinstance(status, dict) else 'status.json is not an object'


def check_delivery(workspace: Path, harness: Path) -> list[str]:
    """Checks before any container runs: the agent finished, the deliverables are there, the inputs are untouched."""
    status = read_status(workspace)
    if isinstance(status, str):
        return [f'agent did not finish: {status}']
    if status.get('finished') is not True:
        return [f'agent did not finish: {status.get("reason") or "no reason given"}']
    return delivery_errors(workspace, harness)


def run_gate(workspace: Path, harness: Path, out: Path, image: str, container: str, cpus: int = 0, timeout: int = 7200,
             network: str | None = 'bridge', answers: str | None = None, repo: str | None = None, memory: str = '') -> int:
    """Run gates G1-G5; steps.txt, logs and reports land in `out`. `gate.sh setup` runs online in a container of the B
    image, which is then committed as the task image is; `gate.sh rest` runs in the commit on `network`. With
    `network=None` both phases run in one container. Without `answers` (`answer_text`), G3's scan is skipped."""
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    out.chmod(0o777)   # an image whose default user is not root still writes its steps and reports
    if answers:
        (out / 'answers.json').write_text(answers, encoding='utf-8')
    if repo:
        (out / 'repo.txt').write_text(repo + '\n', encoding='utf-8')
    limit, limit_env = cpu_limit_args(str(cpus))
    common = [*limit, *(f'--env={k}={v}' for k, v in limit_env.items()), *(['--memory', memory, '--memory-swap', memory] if memory else []),
              '-v', f'{workspace}:/workspace:ro', '-v', f'{harness}:/harness:ro', '-v', f'{out}:/out']
    log: list[str] = []

    def docker(*args: str, phase_timeout: int) -> int:
        try:
            run = subprocess.run(['docker', *args], check=False, capture_output=True, text=True, errors='replace', timeout=phase_timeout)
        except subprocess.TimeoutExpired:
            subprocess.run(['docker', 'rm', '-f', container, f'{container}-setup'], check=False, capture_output=True, timeout=600)
            log.append(f'[harness] {args[0]} {args[1] if len(args) > 1 else ""} ran over {phase_timeout}s\n')
            with (out / 'steps.txt').open('a', encoding='utf-8') as handle:
                handle.write(f'TIMEOUT FAIL the replay ran over {phase_timeout}s ({"setup" if "setup" in args else "rest"} phase)\n')
            return 124
        log.append(run.stdout + run.stderr)
        return run.returncode

    if network is None:
        code = docker('run', '--rm', '--name', container, *common, image, 'bash', '/harness/gate.sh', phase_timeout=timeout)
    else:
        staged = f'{image}-gate-{hashlib.sha1(container.encode()).hexdigest()[:10]}'
        subprocess.run(['docker', 'rm', '-f', f'{container}-setup'], check=False, capture_output=True, timeout=600)
        code = docker('run', '--name', f'{container}-setup', *common, image, 'bash', '/harness/gate.sh', 'setup', phase_timeout=timeout)
        try:
            steps = (out / 'steps.txt').read_text(encoding='utf-8', errors='replace') if (out / 'steps.txt').is_file() else ''
            if code == 0 and 'G1.setup PASS' in steps and 'G1.clean FAIL' not in steps:
                if docker('commit', f'{container}-setup', staged, phase_timeout=1800) == 0:
                    code = docker('run', '--rm', '--network', network, '--name', container, *common, staged, 'bash', '/harness/gate.sh', 'rest',
                                  phase_timeout=timeout)
                else:
                    with (out / 'steps.txt').open('a', encoding='utf-8') as handle:
                        handle.write(f'G1.setup FAIL the harness could not commit the set-up container: {" ".join(log[-1][-300:].split())}\n')
                    code = 1
        finally:
            subprocess.run(['docker', 'rm', '-f', f'{container}-setup'], check=False, capture_output=True, timeout=600)
            subprocess.run(['docker', 'rmi', '-f', staged], check=False, capture_output=True, timeout=600)
    (out / 'container.log').write_text(''.join(log), encoding='utf-8')
    if code and not (out / 'steps.txt').is_file():
        (out / 'steps.txt').write_text(f'G1.setup FAIL the replay container exited {code}: {" ".join(("".join(log))[-300:].split())}\n', encoding='utf-8')
    return code


def run_final(workspace: Path, harness: Path, out: Path, image: str, name: str, config: StageConfig) -> tuple[str, str]:
    """G6 (synth_final.sh): the task as it ships, graded by its own verifier with the reference solution. Returns
    ('PASS' | 'FAIL', reason); the package and logs land in out/final/."""
    limit, limit_env = cpu_limit_args(str(config.gate_cpus))
    limits = [*limit, *(f'--env={k}={v}' for k, v in limit_env.items()), *(['--memory', config.gate_memory, '--memory-swap', config.gate_memory] if config.gate_memory else [])]
    tag = f'{image}-final-{hashlib.sha1(name.encode()).hexdigest()[:10]}'
    env = {**os.environ, 'WS': str(workspace), 'H': str(harness), 'OUT': str(out), 'IMAGE': image, 'NAME': name, 'TAG': tag,
           'GRADER': str(harness / 'grader.py'), 'MIN_TESTS': str(config.min_tests), 'LIMITS': ' '.join(limits), 'TIMEOUT': str(config.verifier_timeout)}
    try:
        subprocess.run(['bash', str(harness / 'final.sh')], env=env, check=False, capture_output=True, timeout=config.verifier_timeout + 3600)
    except subprocess.TimeoutExpired:
        subprocess.run(['docker', 'rm', '-f', f'{name}-img', f'{name}-sol', f'{name}-ver'], check=False, capture_output=True, timeout=600)
        subprocess.run(['docker', 'rmi', '-f', tag], check=False, capture_output=True, timeout=600)
        return 'FAIL', f'the last step ran over {config.verifier_timeout + 3600}s'
    return read_steps(out / 'final').get('G6', ('FAIL', 'the last step wrote no verdict'))


def patch_record(data: bytes) -> tuple[str, str | None]:
    """(text, base64 of the bytes or None): the base64 copy exists only for non-UTF-8 bytes, whose text is lossy."""
    try:
        return data.decode('utf-8'), None
    except UnicodeDecodeError:
        return data.decode('utf-8', 'replace'), base64.b64encode(data).decode('ascii')


def patch_bytes(task: dict, field: str) -> bytes:
    """A record's patch as the gate applied it: the base64 copy when there is one, else the text."""
    raw = (task.get('patches_b64') or {}).get(field)
    return base64.b64decode(raw) if raw else (task.get(field) or '').encode('utf-8')


def answer_text(mask: bytes, mirror: Path, from_sha: str | None, to_sha: str | None) -> str:
    """G3's answers.json: per masked file, the removed lines with their weights and B's sha256 of the file. When they
    cannot be listed, {"error": ...}, so that G3 fails instead of passing blind."""
    try:
        return json.dumps(answer_files(mask.decode('utf-8', 'replace'), mirror, from_sha or '', to_sha or ''))
    except Exception as error:
        logger.warning('G3 answers failed for %s at %s..%s: %s', mirror, from_sha, to_sha, error)
        return json.dumps({'error': f'{type(error).__name__}: {error}'[:500]})


def mask_stats(mask: bytes) -> dict:
    files, added, deleted = set(), 0, 0
    for line in mask.decode('utf-8', 'replace').splitlines():
        if line.startswith('diff --git '):
            files.add(line.split(' b/', 1)[-1])
        elif line.startswith('+') and not line.startswith('+++'):
            added += 1
        elif line.startswith('-') and not line.startswith('---'):
            deleted += 1
    return {'files': len(files), 'added': added, 'deleted': deleted, 'bytes': len(mask)}


# ---------------- records and task packages ----------------

def _text(path: Path) -> str | None:
    return path.read_text(encoding='utf-8', errors='replace') if path.is_file() else None


def change_source(change: dict) -> dict:
    """The seed's change as a record keeps it."""
    return {k: change.get(k) for k in ('type', 'original', 'extend', 'github')}


def build_record(config: StageConfig, row: dict, change: dict, task: dict, workspace: Path, harness: Path, *, status: str, reason: str | None,
                 elapsed: float, usage: dict | None, gates: dict, patches: dict[str, bytes], ids: dict, p2p_files: list[str], image: str,
                 existed: bytes = b'', restored: tuple[list[str], list[str]] = ([], []), final: tuple[str, str] | None = None,
                 environment: dict | None = None) -> dict:
    """The chain_synth.db record of one attempt: the seed, the author run, the gates, the stats and the whole task.
    The shipped test.patch is the hidden tests plus the patch that restores the B tests the mask touched (`existed`)."""
    status_json = read_status(workspace)
    instruction = _text(workspace / 'instruction.md')
    fields, raw = {}, {}
    parts = {'mask_patch': patches.get('mask.patch'), 'hidden_test_patch': patches.get('test.patch'), 'solution_patch': patches.get('solution.patch')}
    if patches:
        parts.update(existed_tests_patch=existed, test_patch=join_tests(patches.get('test.patch', b''), existed))
    for field, data in parts.items():
        if data is None:
            fields[field] = None
            continue
        fields[field], b64 = patch_record(data)
        if b64:
            raw[field] = b64
    tests = ids.get('restored_files') or {}
    return {
        'batch': config.batch, 'version': SYNTH_VERSION, 'status': status, 'reason': reason,
        'finished_at': datetime.now(UTC).isoformat(timespec='seconds'),
        'source': {'instance_id': row['instance_id'], 'change_id': change['id'], 'repo': row.get('repo'), 'language': row.get('language'),
                   'from_tag': row.get('from_tag'), 'to_tag': row.get('to_tag'), 'to_sha': row.get('to_sha'),
                   'change': change_source(change),
                   'matched_files': task['source_files'] + task['test_files'], 'commits': task['commits']},
        'author': {'model': config.model, 'scaffold': config.scaffold,
                   'effort': config.effort, 'elapsed_seconds': round(elapsed), 'usage': usage, 'workspace': str(workspace), 'harness': str(harness),
                   'trajectory': str(agent_log_path(workspace))},
        'gates': gates,
        'final': {'verdict': final[0], 'reason': final[1]} if final else None,
        'environment': environment,
        'stats': {'mask': mask_stats(patches.get('mask.patch', b'')),
                  'tests': {'f2p': len(ids['f2p']), 'p2p': len(ids['p2p']), 'p2p_new': ids.get('p2p_new', 0), 'p2p_dropped': ids.get('p2p_dropped', 0),
                            'f2p_b': len(ids.get('f2p_b') or []), 'p2p_b': len(ids.get('p2p_b') or []), 'b_dropped': ids.get('b_dropped', 0),
                            'b_files_run': ids.get('b_files_run', 0), 'b_unrun': len(ids.get('b_unrun') or []), 'need': config.min_tests, 'format': ids.get('format')},
                  'instruction_chars': len(instruction or '')},
        'task': {'instruction': instruction, 'setup_sh': _text(workspace / 'setup.sh'), 'clean_txt': _text(workspace / 'clean.txt'), **fields,
                 **({'patches_b64': raw} if raw else {}),
                 'f2p_node_ids': ids['f2p'], 'p2p_node_ids': ids['p2p'], 'hidden_node_ids': ids.get('hidden') or [],
                 'f2p_b_node_ids': ids.get('f2p_b') or [], 'p2p_b_node_ids': ids.get('p2p_b') or [],
                 'p2p_files': p2p_files, 'restored_test_files': restored[0], 'restored_run_files': restored[1],
                 'restored_graded_files': ids.get('restored_graded') or [], 'restored_outcomes': tests,
                 'report_format': ids.get('format'), 'image': image},
        'coverage': status_json.get('coverage') if isinstance(status_json, dict) else None,
        'env_scan': ids.get('env_scan'),   # G3: the files holding the removed code, and those env_leaks explains
        'env_leaks': status_json.get('env_leaks') if isinstance(status_json, dict) else None,
    }


def legacy_p2p_files(task: dict) -> list[str]:
    """`test.sh base`'s files for a record without `restored_graded_files`: B's surviving tests and every runnable restored file."""
    restored = list(task.get('restored_test_files') or [])
    runnable = set(restore_lists(task['mask_patch'])[1]) if task.get('mask_patch') else set()
    return list(dict.fromkeys(list(task['p2p_files'] or []) + [p for p in restored if p in runnable]))


def export_task(record: dict, target: Path, rebuild: str | None = None) -> Path:
    """Write a record as a DeepSWE-layout task directory: instruction.md, environment/, tests/, solution/, task.toml."""
    task, source = record['task'], record['source']
    if target.exists():
        shutil.rmtree(target)
    (target / 'environment').mkdir(parents=True)
    (target / 'tests').mkdir()
    (target / 'solution').mkdir()
    write = lambda path, text: path.write_text(text or '', encoding='utf-8')
    write(target / 'instruction.md', task['instruction'])
    write(target / 'environment' / 'setup.sh', task['setup_sh'])
    write(target / 'environment' / 'clean.txt', task.get('clean_txt') or '')
    shutil.copyfile(CLEAN, target / 'environment' / 'clean.py')
    shutil.copyfile(IMAGE_SCRIPT, target / 'environment' / 'build_task_image.sh')
    (target / 'environment' / 'mask.patch').write_bytes(patch_bytes(task, 'mask_patch'))
    write(target / 'environment' / 'Dockerfile', render_template('synth_dockerfile.j2', image=task['image']))
    (target / 'tests' / 'test.patch').write_bytes(patch_bytes(task, 'test_patch'))
    write(target / 'tests' / 'test.sh', (PROMPTS / 'synth_test.sh').read_text(encoding='utf-8'))
    if rebuild:
        write(target / 'tests' / 'rebuild.sh', rebuild)
    if 'restored_graded_files' in task:   # as G6 graded it
        config = task_config(p2p_files=task.get('p2p_files') or [], restored_graded=task['restored_graded_files'], f2p=task['f2p_node_ids'],
                             p2p=task['p2p_node_ids'], hidden=task.get('hidden_node_ids') or [], f2p_b=task.get('f2p_b_node_ids') or [],
                             p2p_b=task.get('p2p_b_node_ids') or [], restored=task.get('restored_test_files') or [],
                             solution_patch=task.get('solution_patch') or '', report_format=task['report_format'])
    else:
        config = {'base_commit': 'HEAD', 'p2p_files': legacy_p2p_files(task), 'p2p_node_ids': task['p2p_node_ids'], 'f2p_node_ids': task['f2p_node_ids'],
                  'restored_files': list(task.get('restored_test_files') or []), 'f2p_b_node_ids': task.get('f2p_b_node_ids') or [],
                  'p2p_b_node_ids': task.get('p2p_b_node_ids') or [], 'grade': {'format': task['report_format']}}
    write(target / 'tests' / 'config.json', json.dumps(config, indent=1))
    shutil.copyfile(GRADER, target / 'tests' / 'grader.py')
    (target / 'solution' / 'solution.patch').write_bytes(patch_bytes(task, 'solution_patch'))
    write(target / 'solution' / 'solve.sh', (PROMPTS / 'synth_solve.sh').read_text(encoding='utf-8'))
    write(target / 'task.toml', render_template('synth_task_toml.j2', task_name=target.name, repository=source['repo'], language=source.get('language') or '',
                                              to_sha=source['to_sha'], change_id=source['change_id'], instance_id=source['instance_id'],
                                              collect=json.dumps(COLLECT), cpus=VERIFIER_CPUS, memory_mb=VERIFIER_MEMORY_MB, verifier_timeout=VERIFIER_TIMEOUT))
    return target


def export_tasks(db: SynthDB, batch: str, out: Path, seeds: SeedDB | None = None, only: dict[str, set[tuple[str, str]]] | None = None) -> int:
    """Export the successful records of the comma-separated batches as <out>/<instance_id>__<change_id>/, each key once
    (from the first batch that has it). With `seeds`, a task ships its environment's rebuild.sh; `only` maps a batch
    name ('' for any) to the keys to export."""
    count, written = 0, set()
    for name in [b.strip() for b in batch.split(',') if b.strip()]:
        wanted = None if only is None else (only.get(name, set()) | only.get('', set()))
        for record in db.records(batch=name, status=SUCCESS):
            key = (record['source']['instance_id'], record['source']['change_id'])
            if key in written or (wanted is not None and key not in wanted) or not (record.get('task') or {}).get('test_patch'):
                continue
            rebuild = seeds.get('build', key[0]).get('rebuild') if seeds else None
            export_task(record, Path(out) / f"{key[0]}__{key[1]}", rebuild=rebuild)
            written.add(key)
            count += 1
    return count


def read_export_keys(path: Path) -> dict[str, set[tuple[str, str]]]:
    """Keys to export: `instance_id__change_id` lines (any batch), or a TSV whose header names batch, instance_id and
    change_id. Blank lines and # lines are skipped."""
    keys: dict[str, set[tuple[str, str]]] = {}
    lines = [l.rstrip('\n') for l in Path(path).read_text(encoding='utf-8').splitlines() if l.strip() and not l.startswith('#')]
    if lines and '\t' in lines[0] and 'instance_id' in lines[0].split('\t'):
        header = lines[0].split('\t'); ib, ii, ic = (header.index(c) if c in header else None for c in ('batch', 'instance_id', 'change_id'))
        for line in lines[1:]:
            cols = line.split('\t')
            keys.setdefault(cols[ib] if ib is not None else '', set()).add((cols[ii], cols[ic]))
        return keys
    for line in lines:
        instance, _, change = line.strip().rpartition('__')
        keys.setdefault('', set()).add((instance, change))
    return keys


# ---------------- one seed ----------------

def write_harness(harness: Path) -> None:
    """The harness's own scripts: the gate, G3's scan, clean.py, and what G6 ships and runs."""
    for source, name in ((PROMPTS / 'synth_gate.sh', 'gate.sh'), (LEAKSCAN, 'leakscan.py'), (CLEAN, 'clean.py'), (FINAL, 'final.sh'),
                         (IMAGE_SCRIPT, 'build_task_image.sh'), (PROMPTS / 'synth_test.sh', 'verify.sh'), (PROMPTS / 'synth_solve.sh', 'solve.sh'),
                         (GRADER, 'grader.py')):
        shutil.copyfile(source, harness / name)
    (harness / 'collect.sh').write_text(COLLECT, encoding='utf-8')


def check_kit(rebuild: str | None) -> dict[str, str]:
    """What check.sh embeds besides the grader: G6's scripts as write_harness copies them, and rebuild.sh (the agent's
    container sees only the workspace, not the harness directory)."""
    def read(path: Path) -> str:
        return path.read_text(encoding='utf-8')
    return {'final_source': read(FINAL), 'image_source': read(IMAGE_SCRIPT), 'verify_source': read(PROMPTS / 'synth_test.sh'),
            'solve_source': read(PROMPTS / 'synth_solve.sh'), 'clean_source': read(CLEAN), 'collect_source': COLLECT,
            'rebuild_source': rebuild or '#!/bin/bash\n'}


def fill_workspace(folder: Path, row: dict, change: dict, matched_files: list[str], build: dict, mirror: Path, config: StageConfig,
                      image: str, container: str) -> tuple[Path, Path, dict]:
    """The agent's workspace and, beside it, the harness directory (gate script, pass-to-pass list, copies of the inputs)."""
    workspace = Path(tempfile.mkdtemp(prefix='run-', dir=folder))
    harness = workspace.with_name('harness-' + workspace.name[4:])
    harness.mkdir()
    commits, _ = resolve_commits(mirror, row, change)
    source = [p for p in matched_files if classify_path(p) == 'code' and source_path(p)]
    tests = [p for p in matched_files if classify_path(p) == 'tests']
    p2p = sorted(path for path, code in (build.get('tests') or {}).items() if code == 0)
    prepare_checkout(workspace, mirror, row)
    code_diff, test_diff = split_diffs(mirror, row, source + tests)
    (workspace / 'code.diff').write_bytes(code_diff)
    (workspace / 'test.diff').write_bytes(test_diff)
    (workspace / 'reference').mkdir()
    (workspace / 'reference' / 'run_tests.sh').write_text(build['run_tests'], encoding='utf-8')
    (workspace / 'reference' / 'rebuild.sh').write_text(build['rebuild'], encoding='utf-8')
    shutil.copyfile(PROMPTS / 'synth_setup.sh', workspace / 'setup.sh')
    (workspace / 'clean.txt').write_text(CLEAN_TEMPLATE, encoding='utf-8')
    names = {'image_tag': image, 'container': container, 'workspace': str(workspace), 'harness': str(harness), 'min_tests': config.min_tests}
    (workspace / 'check.sh').write_text(render_template('synth_check.sh.j2', grader_source=GRADER.read_text(encoding='utf-8'), from_sha=row.get('from_sha') or '',
                                                      to_sha=row.get('to_sha') or '', repository=row['repo'], memory=config.gate_memory or '0',
                                                      verifier_timeout=config.verifier_timeout, **check_kit(build['rebuild']), **names), encoding='utf-8')
    write_harness(harness)
    (harness / 'p2p.txt').write_text(''.join(p + '\n' for p in p2p), encoding='utf-8')
    (harness / 'build_tests.txt').write_text(''.join(p + '\n' for p in sorted(build.get('tests') or {})), encoding='utf-8')
    (harness / 'rebuild.sh').write_text(build['rebuild'] or '#!/bin/bash\n', encoding='utf-8')   # the gate rebuilds the project with it
    for name in INPUTS:
        (harness / 'inputs' / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(workspace / name, harness / 'inputs' / name)
    task = {'repository': row['repo'], 'to_tag': row.get('to_tag'), 'to_sha': row['to_sha'],
            'from_tag': row.get('from_tag'), 'change': change, 'source_files': source, 'test_files': tests, 'commits': commits,
            'build_run': len(build.get('tests') or {}), 'build_passed': len(p2p), **names}
    return workspace, harness, task


def synthesize_seed(row: dict, change: dict, matched_files: list[str], build: dict, mirror: Path, config: StageConfig) -> dict:
    """Run the synth agent for one seed, then the gates on what it delivers; returns the report. A rejected delivery
    goes back to the same session with the reason, up to `synth_attempts` times."""
    started, key = time.monotonic(), row['instance_id']
    folder = (config.work_dir / key / change['id']).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    image, container = task_image_name(key, 'synth'), task_container_name(key, 'synth')
    source = task_image_name(key, 'chain')   # the archive's own name, replaced by what ensure_image reports
    workspace, harness, task = fill_workspace(folder, row, change, matched_files, build, mirror, config, image, container)
    log = agent_log_path(workspace)
    system_prompt = write_system_prompt('synth_system.j2', log.with_suffix('.system.md'), image_tag=image, container=container,
                                        workspace=str(workspace), min_tests=config.min_tests)
    env = {'INGEST_AGENT_CONTAINER': '1', 'INGEST_RUN_CPUS': str(config.cpus), 'INGEST_BUILD_CPUS': str(config.cpus)}
    usage, session, errors, gates, patches, ids = dict.fromkeys(USAGE_FIELDS, 0), None, [], {}, {}, {'p2p': [], 'f2p': [], 'format': None, 'p2p_dropped': 0, 'p2p_new': 0}
    existed, restored, final = b'', ([], []), None
    archive = (build.get('details') or {}).get('archive')
    try:
        source = ensure_image(archive, image, config)
        user = image_user(image)
        if user not in ('', 'root', '0') and not user.startswith(('0:', 'root:')):   # before the agent spends a session on it
            raise RuntimeError(f'the B image runs as user {user}: its task image cannot be built (environment/Dockerfile runs as that user)')
        for attempt in range(1, config.synth_attempts + 1):
            attempt_log = log if attempt == 1 else log.with_name(f'{log.stem}.attempt-{attempt}.jsonl')
            prompt = render_template('synth_task.j2', **task, error='; '.join(errors))
            run = run_extraction_agent(
                config.scaffold, config.endpoint, env=env, instruction=prompt, workspace_dir=str(workspace), model=config.model,
                log_path=str(attempt_log), timeout=config.timeout, bash_timeout_ms=3_600_000, reasoning_effort=config.effort,
                system_prompt_path=system_prompt, instance_id=key, lane='synth', **({'resume_session': session} if session else {}))
            for field in usage:
                usage[field] += run.usage.get(field, 0) or 0
            failure = agent_failure(attempt_log, run.return_code)
            if failure:
                errors = [failure]
                break
            gates, final, existed, errors = {}, None, b'', check_delivery(workspace, harness)
            if not errors:
                tests = [str(t) for t in read_status(workspace)['tests']]
                patches, errors = split_patches(workspace / 'codebase', tests, _text(workspace / 'clean.txt') or '')
                for name, data in patches.items():
                    (workspace / name).write_bytes(data)
                if patches:   # B's tests the mask touched: graded too
                    restored = write_restore_lists(patches.get('mask.patch', b'').decode('utf-8', 'replace'), harness, known_tests(harness))
            if not errors:
                out = harness / f'out-{attempt}'
                run_gate(workspace, harness, out, image, f'{container}-harness-{workspace.name[4:]}-{attempt}', config.gate_cpus,   # unique across concurrent runs
                         network=config.gate_network, answers=answer_text(patches['mask.patch'], mirror, row.get('from_sha'), row.get('to_sha')), repo=row['repo'],
                         memory=config.gate_memory)
                gates, errors, ids = settle(workspace, out, config.min_tests)
                if not errors:
                    final = run_final(workspace, harness, out, image, f'{container}-final-{workspace.name[4:]}-{attempt}', config)
                    gates['G6'] = final[0].lower()
                    if final[0] != 'PASS':
                        errors = [f'G6: {final[1]}']
                existed = (out / 'existed_tests.patch').read_bytes() if (out / 'existed_tests.patch').is_file() else b''
                (workspace / 'check_logs.txt').write_text(json.dumps({'gates': gates, 'errors': errors, **ids}, indent=1), encoding='utf-8')
            for name in ('restored.txt', 'restored_run.txt'):   # gate.sh reads these before check.sh's own lists
                (harness / name).unlink(missing_ok=True)
            if not errors or 'agent did not finish' in errors[0]:
                break
            session = session_from_log(attempt_log) or session
            logger.warning('SYNTH_RETRY %s#%s attempt=%s/%s; %s', key, change['id'], attempt, config.synth_attempts, '; '.join(errors))
    finally:
        remove_labeled_containers(key)
        tidy(workspace)
    reason = '; '.join(errors) or None
    record = build_record(config, row, change, task, workspace, harness, status=FAILED if errors else SUCCESS, reason=reason,
                          elapsed=time.monotonic() - started, usage=usage if any(usage.values()) else None, gates=gates, patches=patches,
                          ids=ids, p2p_files=ids.get('p2p_files') or [], image=source, existed=existed, restored=restored, final=final,
                          environment={'archive': archive, 'image': source})
    return {'success': not errors, 'reason': reason, 'elapsed_seconds': time.monotonic() - started, 'record': record}


def tidy(workspace: Path) -> None:
    """Truncate check_logs.txt; delete the checkout and the self-check output."""
    log = workspace / 'check_logs.txt'
    if log.is_file() and log.stat().st_size > LOG_KEEP:
        log.write_bytes(log.read_bytes()[-LOG_KEEP:])
    for path in (workspace / 'codebase', workspace / 'check'):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)


# ---------------- the pool of seeds ----------------

def read_seed_list(path: Path) -> set[tuple[str, str]]:
    """The (instance id, change id) seeds a `--seeds` file lists."""
    return {(row['instance_id'], row['change']) for row in iter_jsonl(Path(path))}


def synth_todo(db: SeedDB, synth_db: SynthDB, config: StageConfig) -> list[tuple[str, str, dict, list[str], dict]]:
    """(instance_id, change_id, change, matched files, build) of every seed still to do: a change of an allowed type
    with a matched source file on a built environment, not yet made in this batch, and in `config.seeds` when given."""
    wanted = read_seed_list(config.seeds) if config.seeds else None
    done, items = synth_db.done(config.batch), []
    for key, extraction, matching, build in db.built_transitions():
        if config.only and key not in config.only:
            continue
        files = {a['id']: a['files'] for a in matching.get('assignments') or []}
        for change in extraction.get('changes') or []:
            seed = (key, change['id'])
            if seed in done or (wanted is not None and seed not in wanted) or not (config.types & set(change.get('type') or [])):
                continue
            if not any(classify_path(p) == 'code' and source_path(p) for p in files.get(change['id'], [])):
                continue
            items.append((key, change['id'], change, files[change['id']], build))
    return sorted(items, key=lambda item: hashlib.sha256(f'{item[0]}#{item[1]}'.encode()).digest())


def crash_record(config: StageConfig, row: dict, change: dict, reason: str) -> dict:
    """The record of an attempt that ended in an exception (mirror, image or harness error)."""
    return {'batch': config.batch, 'version': SYNTH_VERSION, 'status': FAILED, 'reason': reason, 'finished_at': datetime.now(UTC).isoformat(timespec='seconds'),
            'source': {'instance_id': row['instance_id'], 'change_id': change['id'], 'repo': row.get('repo'), 'language': row.get('language'),
                       'from_tag': row.get('from_tag'), 'to_tag': row.get('to_tag'), 'to_sha': row.get('to_sha'),
                       'change': change_source(change)},
            'author': {'model': config.model, 'scaffold': config.scaffold, 'effort': config.effort},
            'gates': {}, 'stats': {}, 'task': {}, 'coverage': None}


def run_synth(config: StageConfig, *, poll_seconds: float = 30) -> dict[str, int]:
    """Run the seeds on `config.concurrency` agent slots; returns the status counts. Seeds of one transition run one
    after another, since they share the B image and its containers' labels."""
    if not config.batch:
        raise ValueError('synth needs a batch label (--batch)')
    from ingest.utils import gitmirror
    files, db, synth_db = ChainFiles(config.root), SeedDB(config.root / SEED_DB), SynthDB(config.root / SYNTH_DB)
    transitions = {key[0]: row for key, row in files.latest('transitions').items()}
    queue = [item for item in synth_todo(db, synth_db, config) if item[0] in transitions]
    if config.limit is not None:
        queue = queue[:config.limit]
    capacity = max(1, config.concurrency)
    busy, summary, running, active, total = 0, collections.Counter(), {}, set(), len(queue)
    provider_errors, resume_at, pause = 0, 0.0, config.brake_seconds
    logger.info('SYNTH batch %s: %s seeds to do (%s already made)', config.batch, total, len(synth_db.done(config.batch)))

    def report(word: str, key: str, change: str, message: str = '') -> None:
        counts = synth_db.counts(config.batch)
        note = ' '.join(str(message).split())
        logger.info('[%s/%s/%s] %s SYNTH %s#%s <%s>%s [%s/%s]', counts.get(SUCCESS, 0), counts.get(FAILED, 0), total, word,
                    key, change, config.model, f' - {note[:120]}{"..." if len(note) > 120 else ""}' if note else '', busy, capacity)

    def work(item):
        key, change_id, change, matched, build = item
        report('RUN', key, change_id)
        row = transitions[key]
        try:
            mirror = gitmirror.ensure_mirror(config.mirror_root, row['repo'], want_ref=row['to_sha'])
            outcome = synthesize_seed(row, change, matched, build, mirror, config)
        except Exception as error:   # a crashed worker is a failed seed, not a dead pool
            outcome = {'success': False, 'reason': str(error), 'elapsed_seconds': None, 'record': None}
        reason = outcome['reason'] or ''
        if INTERRUPTED.search(reason):
            return None, reason
        status = SUCCESS if outcome['success'] else FAILED
        synth_db.put(outcome['record'] or crash_record(config, row, change, reason))
        summary[status] += 1
        report('DONE' if status == SUCCESS else 'FAIL', key, change_id, f'{outcome["elapsed_seconds"] or 0:.0f}s' + (f'; {reason}' if reason else ''))
        return status, reason

    with ThreadPoolExecutor(max_workers=capacity) as pool:
        while queue or running:
            while busy < capacity and queue and time.monotonic() >= resume_at:
                item = next((item for item in queue if item[0] not in active), None)
                if item is None:
                    break
                queue.remove(item)
                active.add(item[0])
                busy += 1
                running[pool.submit(work, item)] = item
                time.sleep(config.launch_interval)
            if not running:
                time.sleep(min(poll_seconds, max(0.0, resume_at - time.monotonic())))
                continue
            finished, _ = wait(running, timeout=poll_seconds, return_when=FIRST_COMPLETED)
            for future in finished:
                item = running.pop(future)
                busy -= 1
                active.discard(item[0])
                status, reason = future.result()
                outage = status == FAILED and bool(PROVIDER_ERROR.search(reason)) and reason.startswith('agent_exit')
                provider_errors = provider_errors + 1 if outage else 0
                if not outage:
                    pause = config.brake_seconds
                if provider_errors >= config.brake_after:
                    resume_at, provider_errors = time.monotonic() + pause, 0
                    logger.warning('BRAKE %s consecutive provider errors; no new work for %ss', config.brake_after, pause)
                    pause = min(pause * 2, 1800)
    return dict(summary)
