"""The `ingest chain` commands."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be positive')
    return number


API_KEY_ENV = 'INGEST_API_KEY'
EFFORTS = ('low', 'medium', 'high', 'xhigh')


def _agent_options(parser):
    """Options of the model endpoint and of the agents that call it."""
    from ingest.scaffolds.runner import SCAFFOLD_CHOICES
    parser.add_argument('--base-url', required=True, help='the model API: for codex the root that serves the Responses API (e.g. '
                                                         'http://127.0.0.1:8000/v1), for claudecode the Anthropic Messages API root without /v1')
    parser.add_argument('--api-key', default=None, help=f'the API key (default: ${API_KEY_ENV})')
    parser.add_argument('--model', required=True, help='the model name the endpoint serves')
    parser.add_argument('--scaffold', choices=SCAFFOLD_CHOICES, default='codex', help='the agent CLI that talks to the endpoint')
    parser.add_argument('--concurrency', type=_positive_int, default=1, help='agent sessions at once')
    parser.add_argument('--effort', choices=EFFORTS, default='low', help='reasoning effort of the agent')
    parser.add_argument('--timeout', type=_positive_int, default=600, help='seconds per agent session')


def _agent_settings(args: argparse.Namespace) -> dict:
    """The StageConfig fields those options set; the key falls back to $INGEST_API_KEY."""
    from ingest.scaffolds.runner import Endpoint
    base_url, api_key = args.base_url.strip().rstrip('/'), (args.api_key or os.environ.get(API_KEY_ENV) or '').strip()
    if not base_url:
        raise ValueError('--base-url is empty')
    if not api_key:
        raise ValueError(f'no API key: pass --api-key or set {API_KEY_ENV} (any value for a server that checks none)')
    if args.scaffold == 'claudecode' and base_url.endswith('/v1'):
        print(f'--base-url ends with /v1, but claude appends /v1/messages itself; you probably want {base_url[:-3]}', file=sys.stderr)
    return {'endpoint': Endpoint(base_url, api_key, args.scaffold), 'scaffold': args.scaffold, 'model': args.model,
            'concurrency': args.concurrency, 'effort': args.effort, 'timeout': args.timeout}


def _shown(agent: dict) -> dict:
    """The settings as --check-config prints them: everything but the key."""
    return {'base_url': agent['endpoint'].base_url, 'api_key': 'set', **{k: v for k, v in agent.items() if k != 'endpoint'}}


def _blocklist(path: str | None) -> frozenset[str]:
    if not path or not Path(path).is_file():
        return frozenset()
    return frozenset(line.strip().lower() for line in Path(path).read_text().splitlines() if line.strip() and not line.startswith('#'))


def cmd_discover(args: argparse.Namespace) -> int:
    from ingest.chain.collect.repos import discover_repos
    from ingest.utils.gitmirror import DEFAULT_ROOT
    from ingest.utils.github import GitHubClient
    from ingest.utils.jsonl import iter_jsonl

    rows = [{'repo': r.strip()} for r in (args.repos or '').split(',') if r.strip()]
    for pool in args.pool or []:
        rows += [r for r in iter_jsonl(pool) if r.get('repo')]
    rows = list({row['repo']: row for row in rows}.values())[:args.limit]
    summary = discover_repos(rows, Path(args.mirrors or DEFAULT_ROOT), args.root, ensure=not args.no_ensure,
                             workers=args.workers, client_factory=GitHubClient)
    print(json.dumps(summary, indent=2))
    return 0 if summary['written'] or summary['already'] else 1


def cmd_collect(args: argparse.Namespace) -> int:
    from ingest.chain.collect.mine import MineConfig, mine_transitions
    from ingest.chain.store import ChainFiles
    from ingest.utils.gitmirror import DEFAULT_ROOT
    from ingest.utils.github import GitHubClient, GitHubError

    config = MineConfig(root=args.root, mirror_root=Path(args.mirrors or DEFAULT_ROOT), per_repo=args.per_repo,
                        bumps=args.bumps, min_tier=args.min_tier, min_code_lines=args.min_code_lines, limit=args.limit,
                        releases=not args.no_releases, blocklist=_blocklist(args.blocklist), workers=args.workers,
                        drop_unkept_mirrors=args.drop_unkept_mirrors, min_free_gb=args.min_free_gb)
    rows = list(ChainFiles(args.root).latest('repos').values())
    wanted = _only(args)
    if wanted:
        rows = [r for r in rows if r['repo'] in wanted]
    factory = None
    try:
        GitHubClient()   # fail fast when no token is configured
        factory = GitHubClient   # a client per repository
    except GitHubError as error:
        print(f'releases channel disabled: {error}', file=sys.stderr)
    summary = mine_transitions(rows, config, client_factory=factory)
    print(json.dumps(summary, indent=2))
    return 0 if not summary['errors'] else 1


def _run_stages(stages: tuple[str, ...], args: argparse.Namespace) -> int:
    from ingest.chain.stages import StageConfig, run_stages
    stage = '+'.join(stages)
    from ingest.utils.gitmirror import DEFAULT_ROOT

    try:
        agent = _agent_settings(args)
    except ValueError as error:
        print(f'{stage}: {error}', file=sys.stderr)
        return 2
    if args.check_config:
        print(json.dumps(_shown(agent), indent=2))
        return 0
    extra = ({'image_store': args.image_store, 'max_test_files': args.max_test_files} if stages == ('build',)
             else {'matching_max_lines': args.matching_max_lines})
    config = StageConfig(root=args.root, mirror_root=Path(args.mirrors or DEFAULT_ROOT), work_dir=args.work_dir,
                         limit=args.limit, min_diff_loc=args.min_diff_loc, max_diff_loc=args.max_diff_loc,
                         launch_interval=args.launch_interval,
                         only=_only(args), bumps=frozenset(args.bumps or ()), **agent, **extra)
    try:
        result = run_stages(stages, config, watch=not args.once, poll_seconds=args.poll_seconds)
    except RuntimeError as error:
        print(f'{stage}: {error}', file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0 if not any(counts.get('failed') for counts in result.values()) else 1


def cmd_extract(args: argparse.Namespace) -> int:
    return _run_stages(('extraction', 'matching') if args.match else ('extraction',), args)


def cmd_match(args: argparse.Namespace) -> int:
    return _run_stages(('matching',), args)


def cmd_build(args: argparse.Namespace) -> int:
    return _run_stages(('build',), args)


def _csv(text: str | None) -> frozenset[str]:
    return frozenset(item.strip() for item in (text or '').split(',') if item.strip())


def _bumps(text: str) -> tuple[str, ...]:
    """argparse type of --bumps: comma-separated bump kinds (major, minor)."""
    from ingest.chain.collect.mine import BUMPS
    bumps = tuple(dict.fromkeys(item.strip() for item in text.split(',') if item.strip()))
    unknown = [bump for bump in bumps if bump not in BUMPS]
    if unknown or not bumps:
        raise argparse.ArgumentTypeError(f'unknown bumps {unknown}; choose from {", ".join(BUMPS)}')
    return bumps


def _only(args: argparse.Namespace) -> frozenset[str]:
    """--only (comma-separated) and --only-file (one id per line) together."""
    listed = _csv(args.only)
    if args.only_file:
        listed |= frozenset(line.strip() for line in args.only_file.read_text(encoding='utf-8').splitlines() if line.strip())
    return listed


def cmd_synth_stage(args: argparse.Namespace) -> int:
    from ingest.chain.stages import StageConfig
    from ingest.chain.synthesis import run_synth
    from ingest.utils.gitmirror import DEFAULT_ROOT
    try:
        agent = _agent_settings(args)
    except ValueError as error:
        print(f'synth: {error}', file=sys.stderr)
        return 2
    if args.check_config:
        print(json.dumps(_shown(agent), indent=2))
        return 0
    config = StageConfig(root=args.root, mirror_root=Path(args.mirrors or DEFAULT_ROOT), work_dir=args.work_dir, limit=args.limit,
                         only=_csv(args.only), launch_interval=args.launch_interval,
                         types=frozenset(t.strip() for t in args.types.split(',') if t.strip()), seeds=args.seeds, synth_attempts=args.attempts,
                         image_store=args.image_store, batch=args.batch, min_tests=args.min_tests, **agent)
    result = run_synth(config, poll_seconds=args.poll_seconds)
    print(json.dumps(result, indent=2))
    return 0 if not result.get('failed') else 1


def cmd_synth_export(args: argparse.Namespace) -> int:
    from ingest.chain.synthdb import SYNTH_DB, SynthDB
    from ingest.chain.synthesis import export_tasks
    db = SynthDB(args.root / SYNTH_DB)
    if not args.batch:
        print(json.dumps(db.batches(), indent=2))
        return 0
    from ingest.chain.store import SEED_DB, SeedDB
    from ingest.chain.synthesis import read_export_keys
    only = read_export_keys(args.only_file) if args.only_file else None
    print(f'{export_tasks(db, args.batch, args.out, seeds=SeedDB(args.root / SEED_DB), only=only)} task(s) written to {args.out}')
    return 0


def register_chain(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        'chain', help='version-transition pipeline: discover repos -> collect transitions -> extract changes -> match files -> build -> synth')
    commands = parser.add_subparsers(dest='chain_command', required=True)

    from ingest.chain.batching import DEFAULT_MAX_LINES

    p_disc = commands.add_parser('discover', help='1. repo lists -> data/chain_repos.jsonl (mirror, tags and dates, build profile)')
    p_disc.add_argument('--pool', type=Path, nargs='*', help='JSONL files with a `repo` field, e.g. data/chain_pool_*.jsonl')
    p_disc.add_argument('--repos', default=None, help='comma-separated owner/name list')
    p_disc.add_argument('--root', type=Path, default=Path('data'))
    p_disc.add_argument('--mirrors', default=None, help='bare mirror pool (default: $INGEST_GIT_MIRRORS)')
    p_disc.add_argument('--no-ensure', action='store_true', help='skip repos without an existing mirror (no cloning)')
    p_disc.add_argument('--limit', type=int, default=None)
    p_disc.add_argument('--workers', type=int, default=4)
    p_disc.set_defaults(func=cmd_discover)

    p_collect = commands.add_parser('collect', help='2. data/chain_repos.jsonl -> data/chain_transitions.jsonl (+ _dropped): notes, diff size, gates; no model')
    p_collect.add_argument('--root', type=Path, default=Path('data'))
    p_collect.add_argument('--mirrors', default=None)
    p_collect.add_argument('--only', default=None, help='comma-separated repo filter')
    p_collect.add_argument('--only-file', type=Path, default=None, help='file of repos, one per line (adds to --only)')
    p_collect.add_argument('--per-repo', type=int, default=2, help='kept transitions per repo and per bump kind (newest first)')
    p_collect.add_argument('--bumps', type=_bumps, default='major', help='comma-separated version bumps to mine: major (the first final of each major '
                                                                         'vs its predecessor), minor (the first final of each X.Y vs its predecessor within X)')
    p_collect.add_argument('--min-tier', default='low', choices=('low', 'mid', 'high'), help='drop repos below this friction tier')
    p_collect.add_argument('--min-code-lines', type=int, default=300)
    p_collect.add_argument('--limit', type=int, default=None, help='stop after this many new transitions')
    p_collect.add_argument('--no-releases', action='store_true', help='skip the GitHub releases channel')
    p_collect.add_argument('--blocklist', default='ingest/chain/tb_blocklist.txt')
    p_collect.add_argument('--drop-unkept-mirrors', action='store_true', help='delete a mirror this run cloned when its repo keeps no transition '
                                                                              '(mirrors that existed before the run are never touched)')
    p_collect.add_argument('--min-free-gb', type=float, default=0.0, help='stop cloning new mirrors once the mirror disk has less than this free; '
                                                                          'repos with a mirror are still processed')
    p_collect.add_argument('--workers', type=int, default=4)
    p_collect.set_defaults(func=cmd_collect)

    for name, func, text in (('extract', cmd_extract, '3. release notes -> changes, recorded in data/chain_seed.db (--match: match each transition right after its extraction)'),
                             ('match', cmd_match, '4. changes -> files, recorded in data/chain_seed.db (every verified batch is saved)'),
                             ('build', cmd_build, '5. matched transitions -> Docker environment at B (Dockerfile + test scripts in data/chain_seed.db, image archived)')):
        p_stage = commands.add_parser(name, help=text)
        p_stage.add_argument('--root', type=Path, default=Path('data'))
        _agent_options(p_stage)
        if name == 'build':
            p_stage.add_argument('--image-store', type=Path, default=Path('data/images'), help='where the environment archives are written')
            p_stage.add_argument('--max-test-files', type=_positive_int, default=200, help='cap on test_files.txt; longer lists are trimmed, spread over the changes')
        p_stage.add_argument('--mirrors', default=None)
        p_stage.add_argument('--min-diff-loc', type=int, default=None, help='only transitions with at least this .diff LOC')
        p_stage.add_argument('--max-diff-loc', type=int, default=None, help='only transitions below this .diff LOC (source files, vendor excluded)')
        p_stage.add_argument('--limit', type=int, default=None, help='transitions started in this run')
        p_stage.add_argument('--only', default=None, help='comma-separated instance ids: the run takes just these')
        p_stage.add_argument('--only-file', type=Path, default=None, help='file of instance ids, one per line (adds to --only)')
        p_stage.add_argument('--bumps', type=_bumps, default=None, help='comma-separated version bumps the run takes (major, minor); default: all')
        p_stage.add_argument('--once', action='store_true', help='exit when the queue is empty instead of waiting for new transitions')
        p_stage.add_argument('--check-config', action='store_true', help='print the agent settings without calling a model')
        p_stage.add_argument('--work-dir', type=Path, default=Path(f'outputs/chain/{"build" if name == "build" else "extract"}'))
        if name != 'build':
            p_stage.add_argument('--matching-max-lines', type=_positive_int, default=DEFAULT_MAX_LINES)
        p_stage.add_argument('--poll-seconds', type=float, default=30)
        p_stage.add_argument('--launch-interval', type=float, default=2, help='seconds between two worker starts')
        if name == 'extract':
            p_stage.add_argument('--match', action='store_true', help='also match: each transition is matched as soon as it is extracted')
        p_stage.set_defaults(func=func, match=False)

    p_syn = commands.add_parser('synth', help='6. seeds (matched changes on built environments) -> DeepSWE-shaped tasks, recorded per seed in data/chain_synth.db')
    p_syn.add_argument('--root', type=Path, default=Path('data'))
    _agent_options(p_syn)
    p_syn.add_argument('--mirrors', default=None)
    p_syn.add_argument('--seeds', type=Path, default=None, help='JSONL of {instance_id, change}: the run takes just these seeds')
    p_syn.add_argument('--types', default='feature', help='comma-separated change types a seed may have')
    p_syn.add_argument('--only', default=None, help='comma-separated instance ids')
    p_syn.add_argument('--limit', type=int, default=None, help='seeds started in this run')
    p_syn.add_argument('--image-store', type=Path, default=Path('data/images'), help='the environment archives build wrote')
    p_syn.add_argument('--batch', required=True, help='chain_synth.db batch the records go to; a rerun skips the seeds this batch already made')
    p_syn.add_argument('--work-dir', type=Path, default=Path('outputs/chain/synth'))
    p_syn.add_argument('--attempts', type=_positive_int, default=2, help='agent attempts per seed (a rejected delivery is corrected in the same session)')
    p_syn.add_argument('--min-tests', type=_positive_int, default=10, help='floor of the fail-to-pass id count, hidden and restored B tests together')
    p_syn.add_argument('--check-config', action='store_true', help='print the agent settings without calling a model')
    p_syn.add_argument('--poll-seconds', type=float, default=30)
    p_syn.add_argument('--launch-interval', type=float, default=2)
    p_syn.set_defaults(func=cmd_synth_stage)

    p_exp = commands.add_parser('synth-export', help='write the successful records of a batch as DeepSWE-layout task directories; without --batch, list the batches')
    p_exp.add_argument('--root', type=Path, default=Path('data'))
    p_exp.add_argument('--batch', default=None)
    p_exp.add_argument('--out', type=Path, default=Path('outputs/chain/tasks'))
    p_exp.add_argument('--only-file', type=Path, help='export only these tasks: instance_id__change_id lines, or a TSV with batch, instance_id, change_id columns')
    p_exp.set_defaults(func=cmd_synth_export)
