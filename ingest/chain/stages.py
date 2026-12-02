"""Run extract, match and build over the collected transitions; every result goes to chain_seed.db."""

from __future__ import annotations

import fcntl
import json
import logging
import re
import tempfile
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ingest.chain.store import FAILED, SEED_DB, SUCCESS, ChainFiles, SeedDB
from ingest.scaffolds.runner import Endpoint
from ingest.utils import gitmirror

logger = logging.getLogger('ingest.pool')
WORDS = {'extraction': 'EXTRACT', 'matching': 'MATCH', 'build': 'BUILD'}
# provider or infrastructure failures: retried, and enough of them in a row brake the pool
PROVIDER_ERROR = re.compile(r'\b(429|500|502|503|504)\b|Service Unavailable|rate.?limit|timed? ?out|Connection|Broken pipe'
                            r'|agent container failed|docker run exit|Unable to find image', re.I)
INTERRUPTED = re.compile(r'SIGINT|SIGTERM|KeyboardInterrupt')
PLANNERS = 8   # threads for matching plans and merges, which call no model


# the verifier's limits: written to task.toml, and the gates run under them
VERIFIER_CPUS = 4
VERIFIER_MEMORY_MB = 16384
VERIFIER_TIMEOUT = 3600


@dataclass(frozen=True)
class StageConfig:
    root: Path = Path('data')
    mirror_root: Path = Path(gitmirror.DEFAULT_ROOT)
    work_dir: Path = Path('outputs/chain/extract')   # matching works beside it in outputs/chain/matching
    model: str = ''                     # '' leaves the choice to the scaffold CLI
    scaffold: str = 'codex'
    endpoint: Endpoint | None = None    # the model API; None: whatever the scaffold CLI is set up with
    concurrency: int = 1                # agent sessions at once
    effort: str = 'low'
    timeout: int = 600
    matching_max_lines: int = 5_000
    matching_attempts: int = 5
    limit: int | None = None            # transitions started in this run
    only: frozenset[str] = frozenset()  # only these instance ids
    bumps: frozenset[str] = frozenset() # only these version bumps (major, minor)
    min_diff_loc: int | None = None     # bounds on diff_loc
    max_diff_loc: int | None = None
    brake_after: int = 8                # consecutive provider errors before the pool pauses
    brake_seconds: int = 300
    launch_interval: float = 0          # seconds between two worker starts
    # build only; its work_dir is outputs/chain/build
    image_store: Path = Path('data/images')
    max_test_files: int = 200           # cap on test_files.txt
    build_attempts: int = 2
    cpus: int = 4
    gate_cpus: int = VERIFIER_CPUS      # CPUs of a gate container (0: no cap)
    gate_memory: str = f'{VERIFIER_MEMORY_MB // 1024}g'   # memory of a gate container ('': no cap)
    verifier_timeout: int = VERIFIER_TIMEOUT             # G6's time limit in seconds
    # network of the gates' test phase: 'bridge' (online), 'none' (offline), None (one online container for all phases)
    gate_network: str | None = 'bridge'
    docker_platform: str = 'linux/x86_64'
    # synth only; its work_dir is outputs/chain/synth
    types: frozenset[str] = frozenset({'feature'})   # change types a seed may have
    seeds: Path | None = None                        # JSONL of {instance_id, change}: only these seeds
    synth_attempts: int = 2
    min_tests: int = 10                             # fewest fail-to-pass tests a task may have (G5)
    batch: str = ''                                 # chain_synth.db batch of the records; resume is per batch


def _details(config: StageConfig, reason: str | None = None, elapsed: float | None = None, usage: dict | None = None) -> dict:
    return {'model': config.model, 'scaffold': config.scaffold,
            'reason': reason, 'elapsed_seconds': elapsed, 'usage': usage}


def extract_transition(row: dict, mirror: Path, config: StageConfig) -> tuple[str, dict, dict]:
    """Release notes -> changes. A finished run left by an interrupted process is reused without a model call."""
    from ingest.chain.extract import drop_codebase, extract_changes, read_changes, recover_changes
    folder = (config.work_dir / row['instance_id']).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    for previous in sorted(folder.glob('run-*'), key=lambda p: p.stat().st_mtime, reverse=True)[:3]:
        recovered = recover_changes(previous, row['notes_text'], row['to_sha'], scaffold=config.scaffold, repository=row['repo'])
        if recovered:
            return SUCCESS, _details(config, usage=recovered['usage']), {'changes': recovered['changes']}
    workspace = Path(tempfile.mkdtemp(prefix='run-', dir=folder))
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', suffix='.md', dir=folder) as note:
        note.write(row['notes_text'])
        note.flush()
        report = extract_changes(mirror, Path(note.name), workspace, ref=row['to_sha'], from_ref=row['from_sha'],
                                 repository=row['repo'], model=config.model, effort=config.effort, timeout=config.timeout,
                                 scaffold=config.scaffold, endpoint=config.endpoint)
    changes, errors = read_changes(workspace / 'changes.jsonl') if report['success'] else ([], report.get('errors') or [])
    if errors or not report['success']:
        reason = '; '.join(errors) or f"agent_exit:{report.get('return_code', 'unknown')}"
        if not INTERRUPTED.search(reason):
            drop_codebase(workspace)
        return FAILED, _details(config, reason, report.get('elapsed_seconds'), report.get('usage')), {'changes': []}
    drop_codebase(workspace)
    return SUCCESS, _details(config, None, report.get('elapsed_seconds'), report.get('usage')), {'changes': changes}


def drop_matching_checkouts(config: StageConfig, key: str) -> None:
    """Remove the checkouts of the transition's matching runs; batch inputs and transcripts stay."""
    from ingest.chain.extract import drop_codebase
    for run in (config.work_dir.parent / 'matching' / key).resolve().glob('run-*'):
        drop_codebase(run)


def plan_transition(row: dict, mirror: Path, config: StageConfig, db: SeedDB) -> dict:
    """The matching batches still to run for this transition."""
    from ingest.chain.matching import plan_matching
    changes = db.get('extraction', row['instance_id']).get('changes') or []
    return plan_matching({**row, 'extraction': {'changes': changes}}, mirror, config, db)


def batch_transition(row: dict, config: StageConfig, plan: dict, index: int, db: SeedDB) -> None:
    """Run one matching batch and record its verified rows."""
    from ingest.chain.matching import run_planned_batch
    run_planned_batch(row, config, plan, index, db)


def match_transition(row: dict, mirror: Path, config: StageConfig, db: SeedDB) -> tuple[str, dict, dict]:
    """Changes -> files. With every batch recorded this only merges them; otherwise it runs what is left, in turn."""
    from ingest.chain.matching import match_seed
    changes = db.get('extraction', row['instance_id']).get('changes') or []
    result = match_seed({**row, 'extraction': {'changes': changes}}, mirror, config, db)
    status = result['status']
    if not INTERRUPTED.search(status.get('reason') or ''):
        drop_matching_checkouts(config, row['instance_id'])
    details = _details(config, status.get('reason'), status.get('elapsed_seconds'), status.get('usage'))
    return (SUCCESS if result['success'] else FAILED), details, {'assignments': result['assignments'], 'unmatched': result['unmatched'],
                                                                 'file_lines': result.get('file_lines') or {}}


def build_record(workspace: Path, failed: bool) -> dict:
    """Build details beside the result: the run dir, the agent's status.json and, for a failure, what it delivered."""
    def read(name: str) -> str | None:
        path = workspace / name
        return path.read_text(encoding='utf-8', errors='replace') if path.is_file() else None

    try:
        status = json.loads(read('status.json') or 'null')
    except ValueError:
        status = None
    record = {'run_dir': str(workspace), 'self_report': status if isinstance(status, dict) else None}
    if failed:
        files = [line.strip() for line in (read('test_files.txt') or '').splitlines() if line.strip()]
        record['delivered'] = {'dockerfile': read('Dockerfile'), 'run_tests': read('run_tests.sh'), 'rebuild': read('rebuild.sh'),
                               'test_files': files or None}
    return record


def build_transition(row: dict, mirror: Path, config: StageConfig, db: SeedDB, reference: dict | None) -> tuple[str, dict, dict]:
    """Matched transition -> Dockerfile, test scripts and an archived image."""
    from ingest.chain.build import build_environment
    from ingest.chain.extract import drop_codebase
    key = row['instance_id']
    report = build_environment(row, mirror, config, db.get('extraction', key).get('changes') or [], db.get('matching', key), reference)
    if not INTERRUPTED.search(report['reason'] or ''):
        drop_codebase((config.work_dir / key).resolve())
    details = {**_details(config, report['reason'], report['elapsed_seconds'], report['usage']), **report.get('checks', {}),
               'reference': reference['source'] if reference else None, 'archive': report['archive']}
    if report.get('workspace'):
        details.update(build_record(Path(report['workspace']), not report['success']))
    return (SUCCESS if report['success'] else FAILED), details, report['result']


def run_stages(stages: tuple[str, ...], config: StageConfig, *, watch: bool = False,
               poll_seconds: float = 30) -> dict[str, dict[str, int]]:
    """Run `stages` over the transitions on `config.concurrency` agent slots; returns the status counts per stage.
    A slot runs one agent: an extraction, one matching batch or a build. Planned batches go before new extractions;
    planning and merging call no model and hold no slot. While a repository's first build runs, its other transitions
    wait, so that they can start from its Dockerfile."""
    files, db = ChainFiles(config.root), SeedDB(config.root / SEED_DB)
    locks = []
    for stage in stages:
        handle = (config.root / f'{SEED_DB}.{stage}.lock').open('a')
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f'another {stage} run already holds {handle.name}') from None
        locks.append(handle)
    capacity = max(1, config.concurrency)
    summary = {stage: Counter() for stage in stages}
    running, attempts, retired, begun, active, busy, planning = {}, Counter(), set(), set(), set(), 0, 0
    ready, finishing, matching = deque(), deque(), {}   # planned batches (key, index); transitions to merge; key -> open matching
    transitions, synced_at, provider_errors, resume_at, pause = {}, None, 0, 0.0, config.brake_seconds
    building, plans, cold = stages == ('build',), {}, Counter()   # plans: key -> reference; cold: repos building without one
    if building:
        from ingest.chain.build import pick_reference

    def sync() -> None:
        nonlocal transitions, synced_at
        path = files.path('transitions')
        stamp = path.stat().st_mtime if path.is_file() else None
        if stamp != synced_at:
            transitions = {key[0]: row for key, row in files.latest('transitions').items()}
            db.sync(list(transitions.values()))
            synced_at = stamp

    def report(word: str, stage: str, key: str, message: str = '', batch: tuple[int, int] | None = None) -> None:
        """Log `[extracted or built/matched/total] <batch/batches> WORD STAGE id <model> - message [busy/slots]`."""
        seen = db.overview()
        note = ' '.join(str(message).split())
        logger.info('[%s/%s/%s]%s %s %s %s <%s>%s [%s/%s]', seen['build' if building else 'extraction'],
                    seen['matching'], seen['total'],
                    f' <{batch[0]}/{batch[1]}>' if batch else '', word, WORDS[stage], key, config.model,
                    f' - {note[:100]}{"..." if len(note) > 100 else ""}' if note else '', busy, capacity)

    def work(kind: str, key: str, index: int | None) -> tuple[str | None, str, Any]:
        """One unit of work: (status, reason, plan). 'planned' carries the batches to run; None: the run was stopped."""
        row, began = transitions[key], time.monotonic()
        stage = kind if kind in ('extraction', 'build') else 'matching'
        entry = matching.get(key)
        total = len(entry['plan']['batches']) if entry else 0
        try:
            if kind == 'batch':
                report('RUN', stage, key, batch=(index + 1, total))
                batch_transition(row, config, entry['plan'], index, db)
                return SUCCESS, '', None
            if kind in ('extraction', 'build'):
                report('RUN', stage, key, plans[key]['source'] + ' reference' if plans.get(key) else '')
            mirror = gitmirror.ensure_mirror(config.mirror_root, row['repo'], want_ref=row['to_sha'])
            if not gitmirror.has_ref(mirror, row['from_sha']):
                mirror = gitmirror.ensure_mirror(config.mirror_root, row['repo'], want_ref=row['from_sha'])
            if kind == 'plan':
                plan = plan_transition(row, mirror, config, db)
                if plan['batches']:
                    return 'planned', '', plan
            status, details, result = (extract_transition(row, mirror, config) if kind == 'extraction'
                                       else build_transition(row, mirror, config, db, plans.get(key)) if kind == 'build'
                                       else match_transition(row, mirror, config, db))   # plan with nothing left, or finish: merge
            if entry and status == SUCCESS:
                details['elapsed_seconds'] = time.monotonic() - entry['began']   # the whole matching, not just the merge
        except Exception as error:   # a crashed worker is a failed attempt, not a dead pool
            if kind == 'batch':
                return FAILED, str(error), None
            status, details, result = FAILED, _details(config, str(error)), {}
        reason = details.get('reason') or ''
        if status == FAILED and INTERRUPTED.search(reason):
            return None, '', None   # stopped, not failed: nothing to record
        db.finish(stage, key, status, details, **result)
        summary[stage][status] += 1
        report('DONE' if status == SUCCESS else 'FAIL', stage, key,
               f'{details.get("elapsed_seconds") or time.monotonic() - began:.1f}s' + (f'; {reason}' if reason else ''),
               batch=(total, total) if total else None)
        return status, reason, None

    def eligible(key: str) -> bool:
        if key in active or key in retired or key not in transitions or (config.only and key not in config.only):
            return False
        if config.bumps and (transitions[key].get('bump') or 'major') not in config.bumps:
            return False
        if config.limit is not None and key not in begun and len(begun) >= config.limit:
            return False
        if building:
            row = transitions[key]
            plans[key] = pick_reference(row, db.built(row['repo']), transitions)
            if plans[key] is None and cold[row['repo']]:
                return False   # a sibling is building this repository's first environment
            cold[row['repo']] += plans[key] is None
        return True

    def settle(key: str, status: str | None, reason: str) -> None:
        """A transition left the run: count outages, brake, and decide whether this run may take it again."""
        nonlocal provider_errors, resume_at, pause
        active.discard(key)
        matching.pop(key, None)
        if building and plans.pop(key, None) is None:
            cold[transitions[key]['repo']] -= 1
        outage = status == FAILED and bool(PROVIDER_ERROR.search(reason))
        if building and not reason.startswith('agent_exit'):
            outage = False   # a builder that gave up or timed out is a result, not an outage
        provider_errors = provider_errors + 1 if outage else 0
        if status is None or (status == FAILED and (not outage or attempts[key] >= 3)):
            retired.add(key)   # left for the next run
        if not outage:
            pause = config.brake_seconds
        if provider_errors >= config.brake_after:
            resume_at, provider_errors = time.monotonic() + pause, 0
            logger.warning('BRAKE %s consecutive provider errors; no new work for %ss', config.brake_after, pause)
            pause = min(pause * 2, 1800)

    def take(queue) -> tuple[str, str] | None:
        """Claim the next (kind, key) of `queue` that this run may start."""
        picked = next(((kind, key) for kind, key in queue if eligible(key)), None)
        if picked is not None:
            attempts[picked[1]] += 1
            begun.add(picked[1])
            active.add(picked[1])
        return picked

    with ThreadPoolExecutor(max_workers=capacity) as pool, ThreadPoolExecutor(max_workers=PLANNERS) as side:
        while True:
            sync()
            bounds = dict(min_diff_loc=config.min_diff_loc, max_diff_loc=config.max_diff_loc)
            while finishing:   # every batch is recorded: merge them
                key = finishing.popleft()
                running[side.submit(work, 'finish', key, None)] = ('finish', key, False)
            if 'matching' in stages and planning < PLANNERS and len(ready) < capacity:
                queue = iter([('plan', key) for key in db.todo(('matching',), **bounds)])
                while planning < PLANNERS and (picked := take(queue)) is not None:
                    planning += 1
                    running[side.submit(work, 'plan', picked[1], None)] = ('plan', picked[1], False)
            queue = None
            while busy < capacity and time.monotonic() >= resume_at:
                if ready:
                    kind, (key, index) = 'batch', ready.popleft()
                    matching[key]['inflight'] += 1
                elif planning:
                    break   # batches are coming, and they go before new extractions
                else:
                    if queue is None:
                        queue = iter([(stage, key) for stage in stages if stage != 'matching' for key in db.todo((stage,), **bounds)])
                    if (picked := take(queue)) is None:
                        break
                    (kind, key), index = picked, None
                busy += 1
                running[pool.submit(work, kind, key, index)] = (kind, key, True)
                time.sleep(config.launch_interval)
            if not running:
                if (ready or finishing) and time.monotonic() < resume_at:
                    time.sleep(min(poll_seconds, max(0.0, resume_at - time.monotonic())))   # braked with planned work waiting
                    continue
                if not watch or (config.limit is not None and len(begun) >= config.limit):
                    return {stage: dict(counts) for stage, counts in summary.items()}
                time.sleep(poll_seconds)
                continue
            finished, _ = wait(running, timeout=poll_seconds, return_when=FIRST_COMPLETED)
            for future in finished:
                kind, key, held_slot = running.pop(future)
                if held_slot:   # plans and merges held none
                    busy -= 1
                planning -= kind == 'plan'
                status, reason, plan = future.result()
                if status == 'planned':
                    matching[key] = {'plan': plan, 'inflight': 0, 'failed': None, 'began': time.monotonic()}
                    ready.extend((key, index) for index in range(len(plan['batches'])))
                    continue
                if kind != 'batch':
                    settle(key, status, reason)
                    continue
                entry = matching[key]
                entry['inflight'] -= 1
                if status == FAILED and entry['failed'] is None:
                    entry['failed'] = reason
                    for item in [item for item in ready if item[0] == key]:
                        ready.remove(item)   # batches in flight still finish and stay recorded
                if status == FAILED and PROVIDER_ERROR.search(reason):
                    provider_errors += 1   # failed batches count towards the brake too
                if entry['inflight'] or any(item[0] == key for item in ready):
                    continue
                if entry['failed'] is None:
                    finishing.append(key)
                    continue
                failure, total = entry['failed'], len(entry['plan']['batches'])
                if not INTERRUPTED.search(failure):
                    db.finish('matching', key, FAILED, _details(config, failure, time.monotonic() - entry['began']),
                              assignments=[], unmatched=[])
                    summary['matching'][FAILED] += 1
                    report('FAIL', 'matching', key, failure, batch=(len(db.batches(key)), total))
                    drop_matching_checkouts(config, key)
                settle(key, FAILED if not INTERRUPTED.search(failure) else None, failure)
