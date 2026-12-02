"""Collect version transitions: candidates per repository, their release notes and diff sizes, and the gates."""

from __future__ import annotations

import hashlib
import logging
import shutil
import threading
from collections import Counter, defaultdict
from fnmatch import fnmatch
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from ingest.chain.collect.versions import (belongs_to, parse_family_tag, parse_tag, slice_changelog, tag_family,
                                           version_in_name, version_text)
from ingest.utils import gitmirror
from ingest.utils.github import GitHubTokenRejected
from packaging.version import Version
from tqdm import tqdm

from ingest.chain.collect.diffsize import diff_size
from ingest.chain.schema import seed_row, transition_id
from ingest.chain.store import ChainFiles

logger = logging.getLogger(__name__)

NOTES_MIN_CHARS = 200      # below: no notes at all
NOTES_RICH_CHARS = 1500    # below: too thin to seed a task
_NOTES_KEYWORDS = ('whatsnew', 'whatnew', 'releasenotes', 'release', 'changelog', 'changes', 'news', 'history')
_NOTES_SUFFIXES = ('.rst', '.md', '.txt', '')
DOC_DIRS = {'doc', 'docs', 'documentation', 'doc_src', 'man'}
DOC_SUFFIXES = {'.md', '.rst', '.txt', '.adoc'}
TEST_DIRS = {'test', 'tests', 'testing', 'spec', '__tests__', 'benchmark', 'benchmarks', 'bench', 'asv_bench'}
TEST_NAME_PATTERNS = ('test_*.py', '*_test.py', '*_test.go', '*_test.rs', '*_test.js', '*_test.ts', '*.spec.js', '*.spec.ts',
                      '*_spec.rb', '*.test.js', '*.test.ts', '*.test.jsx', '*.test.tsx', '*.spec.jsx', '*.spec.tsx')
VENDOR_DIRS = {'vendor', 'vendored', '_vendor', 'third_party', 'third-party', 'thirdparty', 'node_modules', 'external',
               'extern', 'generated', 'gen', 'i18n', 'locale', 'locales', 'translations'}
VENDOR_NAMES = {'package-lock.json', 'yarn.lock', 'poetry.lock', 'Cargo.lock', 'go.sum', 'pnpm-lock.yaml', 'bun.lockb', 'bun.lock',
                'npm-shrinkwrap.json', 'Gemfile.lock'}
VENDOR_SUFFIXES = {'.lock', '.snap', '.ipynb', '.svg', '.png', '.jpg', '.gif', '.ico'}
VENDOR_NAME_PATTERNS = ('*.min.js', '*.min.css', '*.pb.go')


def _notes_rank(path: str) -> int | None:
    """Rank of the first notes keyword in a normalized path (dirs count: whatsnew/v2.0.0.rst); None if none."""
    norm = path.lower().replace('-', '').replace('_', '')
    return next((rank for rank, key in enumerate(_NOTES_KEYWORDS) if key in norm), None)

TIERS = {'low': 0, 'mid': 1, 'high': 2}

@dataclass(frozen=True)
class MineConfig:
    """Collect settings. Large diffs are kept: extract and match choose their own size bounds."""
    root: Path                 # directory holding the chain_*.jsonl layers
    mirror_root: Path
    per_repo: int = 2          # kept transitions per repo and per bump kind
    bumps: tuple[str, ...] = ('major',)   # version bumps to mine (BUMPS)
    min_tier: str = 'low'
    min_code_lines: int = 300
    min_code_files: int = 5
    releases: bool = True
    limit: int | None = None   # new transitions collected in this run
    blocklist: frozenset[str] = field(default_factory=frozenset)
    workers: int = 4
    max_candidates_per_repo: int = 6  # per bump kind: stop digging into ancient releases once the recent ones all fail
    drop_unkept_mirrors: bool = False  # delete a mirror this run cloned when its repository keeps nothing
    min_free_gb: float = 0.0           # stop cloning new mirrors when the mirror disk has less free space than this


# ---------------- transitions ----------------


def finals(tags: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Final releases with their `Version`, sorted; pre-releases and bare majors ('7') are left out. Tags that only
    parse behind a repo-wide prefix (rel_2_0_50) are read through that prefix."""
    parsed = [(row, parse_tag(row['tag'])) for row in tags]
    if tags and sum(v is not None for _, v in parsed) < len(tags) / 2:
        family = tag_family([row['tag'] for row in tags])
        if family is not None:
            parsed = [(row, parse_family_tag(row['tag'], family)) for row in tags]
    rows = [{**row, 'version': version} for row, version in parsed
            if version is not None and not version.is_prerelease and len(version.release) >= 2]
    return sorted(rows, key=lambda r: r['version'])


def predecessor(rows: list[dict[str, Any]], b: dict[str, Any]) -> dict[str, Any] | None:
    """Latest final below b by version whose tag date is also earlier (skips backports)."""
    for r in sorted(rows, key=lambda r: r['version'], reverse=True):
        if r['version'] < b['version'] and r['date'] < b['date']:
            return r
    return None


BUMPS = ('major', 'minor')


def select_transitions(tags: list[dict[str, str]], bumps: tuple[str, ...] = ('major',)) -> list[dict[str, Any]]:
    """Candidates of `bumps`, newest first by the target's tag date; `versions_in_range` = the finals in (a, b].
    `major`: the first final of each major (2.0.0, 2025.1.0) against its predecessor.
    `minor`: the first final of each X.Y against its predecessor, when both are in the same major."""
    unknown = set(bumps) - set(BUMPS)
    if unknown:
        raise ValueError(f'unknown bumps {sorted(unknown)}; choose from {BUMPS}')
    rows = finals(tags)
    out = []
    if 'major' in bumps:
        majors: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            majors[r['version'].major].append(r)
        for group in majors.values():
            b = min(group, key=lambda r: r['version'])
            out.append(_candidate(rows, predecessor(rows, b), b, 'major'))
    if 'minor' in bumps:
        minors: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            minors[(r['version'].major, r['version'].minor)].append(r)
        for group in minors.values():
            b = min(group, key=lambda r: r['version'])
            a = predecessor(rows, b)
            if a is not None and a['version'].major == b['version'].major:
                out.append(_candidate(rows, a, b, 'minor'))
    out.sort(key=lambda t: t['to_date'], reverse=True)
    return out


def _candidate(rows: list[dict[str, Any]], a: dict[str, Any] | None, b: dict[str, Any], bump: str) -> dict[str, Any]:
    in_range = [r for r in rows
                if (a is None or (r['version'] > a['version'] and r['date'] > a['date']))
                and r['version'] <= b['version'] and r['date'] <= b['date']]
    return {'from_tag': a['tag'] if a else None, 'to_tag': b['tag'], 'bump': bump,
            'from_version': version_text(a['version']) if a else None, 'to_version': version_text(b['version']),
            'from_sha': a.get('sha') if a else None, 'to_sha': b.get('sha'),
            'from_date': a['date'] if a else None, 'to_date': b['date'],
            'versions_in_range': [version_text(r['version']) for r in in_range],
            'reason': None if a else 'no_predecessor'}


# ---------------- notes ----------------


def docs_tree_notes(mirror: Path, tag: str, versions: list[str], max_files: int = 3) -> list[tuple[str, str]]:
    """[(source, text)] from files in the tree at `tag` documenting the canonical `versions`:
    version-named files whole, cumulative files sliced per version. Whats-new beats changelog."""
    wanted = [Version(v) for v in versions]
    paths = sorted((p for p in gitmirror.ls_tree(mirror, tag)
                    if Path(p).suffix.lower() in _NOTES_SUFFIXES and _notes_rank(p) is not None
                    and classify_path(p) != 'tests'),
                   key=_notes_rank)
    found: list[tuple[str, str]] = []
    cumulative: list[str] = []
    for path in paths:
        named = version_in_name(Path(path).name)
        if named is not None and named in wanted:  # whatsnew/v1.0.rst == 1.0.0 by PEP 440 equality
            text = gitmirror.show_file(mirror, tag, path)
            if len(text) >= NOTES_MIN_CHARS:
                found.append((f'docs-tree:{path}', text))
        else:
            cumulative.append(path)
        if len(found) >= max_files:
            break
    if not found:
        for path in cumulative:
            text = gitmirror.show_file(mirror, tag, path)
            sections = [slice_changelog(text, v) for v in versions]
            body = '\n\n'.join(sec for sec in sections if sec)
            if len(body) >= NOTES_MIN_CHARS:
                found.append((f'docs-tree:{path}', body))
                if len(found) >= max_files:
                    break
    return found


def list_releases(client: Any, repo: str, max_pages: int = 5) -> list[dict[str, Any]]:
    """All GitHub releases of a repo (newest first, up to 500); [] without a client or on API errors."""
    if client is None:
        return []
    out: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        try:
            batch = client.rest_json(f'/repos/{repo}/releases', params={'per_page': 100, 'page': page})
        except GitHubTokenRejected:
            raise   # not a degraded channel: [] would drop every candidate as no_notes/thin_notes for good
        except Exception as error:  # noqa: BLE001 - notes channels degrade, never abort the mine
            logger.warning('[%s] releases page %d failed: %s', repo, page, error)
            break
        if not isinstance(batch, list) or not batch:
            break
        out += batch
        if len(batch) < 100:
            break
    return out


def release_notes(releases: list[dict[str, Any]], version: str) -> list[tuple[str, str]]:
    """Release bodies of `version` and of its pre-releases (2.0b3, 2.0rc1 -> 2.0.0), oldest first,
    line-deduplicated. Post releases are later versions and stay out."""
    target = Version(version)
    matched = []
    for rel in releases:
        parsed = parse_tag(rel.get('tag_name') or '')
        if parsed is not None and belongs_to(parsed, target):
            matched.append(rel)
    matched.sort(key=lambda r: r.get('published_at') or r.get('created_at') or '')
    seen: set[str] = set()
    out = []
    for rel in matched:
        lines = []
        for line in (rel.get('body') or '').splitlines():
            key = ' '.join(line.split()).lower()
            if key and key not in seen:
                seen.add(key)
                lines.append(line)
        if lines:
            out.append((f"release:{rel.get('tag_name')}", '\n'.join(lines).strip()))
    return out


def assemble_notes(mirror: Path, repo: str, tag: str, client: Any, cap: int | None,
                   versions: list[str], *, releases: list[dict[str, Any]] | None = None) -> tuple[str, list[str]]:
    """Notes for the canonical `versions` (all released in (a, b]), read from the tree at `tag` (= b).
    `releases`: the repo's GitHub releases when the caller has listed them; else listed through `client`."""
    parts = docs_tree_notes(mirror, tag, versions)
    if releases is None:
        releases = list_releases(client, repo)  # filtered per version below
    for v in versions:
        parts += release_notes(releases, v)
    text = '\n\n'.join(f'## {source}\n{body}' for source, body in parts)
    return text[:cap], [source for source, _ in parts]


# ---------------- diff stats ----------------


def classify_path(path: str) -> str:
    parts = PurePosixPath(path)
    dirs = {part.lower() for part in parts.parts[:-1]}
    name, suffix = parts.name, parts.suffix.lower()
    lower = name.lower()
    if dirs & VENDOR_DIRS or name in VENDOR_NAMES or suffix in VENDOR_SUFFIXES or any(fnmatch(lower, p) for p in VENDOR_NAME_PATTERNS):
        return 'vendor'
    if dirs & TEST_DIRS or any(fnmatch(lower, p) for p in TEST_NAME_PATTERNS):
        return 'tests'
    if dirs & DOC_DIRS or suffix in DOC_SUFFIXES:
        return 'docs'
    return 'code'


def diff_stats(mirror: Path, a: str, b: str) -> dict[str, Any]:
    lines: Counter[str] = Counter()
    files: Counter[str] = Counter()
    binary = 0
    for added, deleted, path in gitmirror.numstat(mirror, a, b):
        kind = classify_path(path)
        files[kind] += 1
        if added is None or deleted is None:
            binary += 1
            continue
        lines[kind] += added + deleted
    try:
        commits = int(gitmirror.git(['rev-list', '--count', f'{a}..{b}'], cwd=mirror).strip())
    except gitmirror.MirrorError:
        commits = None
    return {'commits': commits, 'files': sum(files.values()), 'binary_files': binary,
            'lines': dict(lines), 'files_by_kind': dict(files), 'code_lines': lines['code'],
            **diff_size(mirror, a, b, matching_scope)}


def matching_scope(path: str) -> bool:
    """Files matching reads: source files outside vendored trees."""
    from ingest.chain.source_files import source_path
    return source_path(path) and classify_path(path) != 'vendor'


# ---------------- gates + driver ----------------


def gate(repo_row: dict[str, Any], transition: dict[str, Any], stats: dict[str, Any] | None,
         notes_chars: int, config: MineConfig) -> list[str]:
    reasons = []
    profile = repo_row.get('profile') or {}
    if repo_row['repo'].lower() in config.blocklist:
        reasons.append('blocklisted')
    if 'awesome' in repo_row['repo'].split('/')[-1].lower():
        reasons.append('list_repo')
    if not profile.get('build_systems'):
        reasons.append('no_build_files')
    if TIERS.get(profile.get('friction_tier', 'low'), 0) < TIERS.get(config.min_tier, 0):
        reasons.append('tier_below_min')
    if transition.get('reason'):  # structural (no predecessor): nothing below was computed
        return reasons + [transition['reason']]
    if notes_chars < NOTES_MIN_CHARS:
        reasons.append('no_notes')
    elif notes_chars < NOTES_RICH_CHARS:
        reasons.append('thin_notes')
    if stats:
        if stats['code_lines'] < config.min_code_lines or stats['files_by_kind'].get('code', 0) < config.min_code_files:
            reasons.append('diff_too_small')
    return reasons


def _notes_key(notes: str) -> str:
    return hashlib.sha1(' '.join((notes or '')[:5000].split()).encode()).hexdigest()


def _low_disk(config: MineConfig) -> bool:
    if config.min_free_gb <= 0:
        return False
    root = Path(config.mirror_root)
    root.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(root).free < config.min_free_gb * 1024 ** 3


def mine_transitions(repo_rows: list[dict[str, Any]], config: MineConfig, client: Any = None,
                     client_factory: Any = None) -> dict[str, Any]:
    """Collect: pick transitions per repo, read notes, measure the diff, gate; kept and dropped rows go to their JSONL layers."""
    from ingest.chain.collect.repos import build_profile, ensure_metadata

    files = ChainFiles(config.root)
    kept = {key[0]: row for key, row in files.latest('transitions').items()}
    by_repo: dict[str, list[dict]] = defaultdict(list)
    for row in kept.values():
        by_repo[row['repo']].append(row)
    done = {(r['repo'], r.get('to_tag')) for r in files.rows('dropped')}
    seen_notes = {_notes_key(r['notes_text']): r['repo'] for r in kept.values()}
    summary = {'repos': len(repo_rows), 'candidates': 0, 'kept': 0, 'already': 0, 'dropped': Counter(), 'errors': [],
               'mirrors_cloned': 0, 'mirrors_dropped': 0, 'skipped_low_disk': 0}
    lock = threading.Lock()
    low_disk = threading.Event()   # set once the mirror disk runs low: repos without a mirror are skipped from then on
    progress = tqdm(total=len(repo_rows), desc='collect', unit='repo', dynamic_ncols=True, mininterval=1)

    def drop(raw: dict, reasons: list[str]) -> None:
        files.append('dropped', {**raw, 'link': f"https://github.com/{raw['repo']}", 'gates': {'kept': False, 'reasons': reasons}})
        with lock:
            summary['dropped'].update(reasons)

    def process(repo_row: dict) -> None:
        repo = repo_row['repo']
        gh = client_factory() if client_factory else client
        if (repo, None) in done:
            return
        reasons = [r for r in gate(repo_row, {}, None, NOTES_RICH_CHARS, config) if r in ('blocklisted', 'list_repo')]
        if reasons:
            return drop({'repo': repo, 'to_tag': None}, reasons)
        if repo_row.get('tags') and not pending(repo_row):
            return   # every candidate is kept or recorded as dropped: nothing to clone or read
        metadata = ensure_metadata(repo_row, gh)
        existed = gitmirror.mirror_path(config.mirror_root, repo) is not None
        if not existed:
            if low_disk.is_set() or _low_disk(config):
                if not low_disk.is_set():
                    logger.warning('mirror disk below %.0f GB free: no more clones this run', config.min_free_gb)
                low_disk.set()
                with lock:
                    summary['skipped_low_disk'] += 1
                return
        mirror = gitmirror.ensure_mirror(config.mirror_root, repo)
        if not existed:
            with lock:
                summary['mirrors_cloned'] += 1
        kept_new = 0
        try:
            kept_new = mine_repo(repo_row, repo, gh, metadata, mirror)
        finally:
            if config.drop_unkept_mirrors and not existed and not kept_new:
                shutil.rmtree(mirror, ignore_errors=True)
                with lock:
                    summary['mirrors_dropped'] += 1

    def pending(repo_row: dict) -> bool:
        """Whether the stored tags still yield a candidate to evaluate. Decided before the mirror is touched, so a
        finished repo costs no clone on a rerun."""
        repo = repo_row['repo']
        kept_here = Counter(row.get('bump') or 'major' for row in by_repo[repo])
        open_kinds = {kind for kind in config.bumps if kept_here[kind] < config.per_repo}
        left, already = False, 0
        for transition in select_transitions(repo_row['tags'], config.bumps):
            known = transition.get('from_version') and transition_id(repo, transition['from_version'], transition['to_version']) in kept
            if known or (repo, transition['to_tag']) in done:
                already += 1
            elif transition['bump'] in open_kinds:
                left = True
        if not left:
            with lock:
                summary['already'] += already
        return left

    def mine_repo(repo_row: dict, repo: str, gh: Any, metadata: dict, mirror: Path) -> int:
        """Evaluate the repo's candidates; returns how many transitions this call kept."""
        kept_new = 0
        kept_here = Counter(row.get('bump') or 'major' for row in by_repo[repo])   # the caps count per bump kind
        evaluated: Counter[str] = Counter()
        releases: list[dict[str, Any]] | None = None if config.releases and gh is not None else []   # once per repo

        def capped(bump: str) -> bool:
            return kept_here[bump] >= config.per_repo or evaluated[bump] >= config.max_candidates_per_repo

        for transition in select_transitions(repo_row.get('tags') or gitmirror.list_tags(mirror), config.bumps):
            bump = transition['bump']
            known = transition.get('from_version') and transition_id(repo, transition['from_version'], transition['to_version']) in kept
            if known or (repo, transition['to_tag']) in done:
                with lock:
                    summary['already'] += 1
                continue
            if capped(bump):
                if all(capped(kind) for kind in config.bumps):
                    break
                continue
            with lock:
                if config.limit is not None and summary['kept'] >= config.limit:
                    break
                summary['candidates'] += 1
            evaluated[bump] += 1
            raw = {'repo': repo, **transition, 'profile': metadata.get('profile', {})}
            stats, notes, sources = None, '', []
            if transition['from_tag']:
                raw['profile'] = build_profile(mirror, transition['to_tag'])
                stats = diff_stats(mirror, transition['from_tag'], transition['to_tag'])
                if releases is None:
                    releases = list_releases(gh, repo)
                notes, sources = assemble_notes(mirror, repo, transition['to_tag'], None, None,
                                                versions=transition['versions_in_range'], releases=releases)
            reasons = gate(raw, transition, stats, len(notes), config)
            with lock:
                note_key = _notes_key(notes)
                if not reasons and seen_notes.get(note_key, repo) != repo:
                    reasons = [f'duplicate_of:{seen_notes[note_key]}']
                elif not reasons:
                    seen_notes[note_key] = repo
            raw.update(notes_text=notes, notes_sources=sources, diff_stats=stats)
            if reasons:
                drop(raw, reasons)
                continue
            row = seed_row(raw, metadata)
            for side in ('from', 'to'):
                ref = row.get(f'{side}_sha') or row[f'{side}_tag']
                if not gitmirror.has_ref(mirror, ref):
                    mirror = gitmirror.ensure_mirror(config.mirror_root, repo, want_ref=ref)
                row[f'{side}_sha'] = gitmirror.git(['rev-parse', '--verify', f'{ref}^{{commit}}'], cwd=mirror).strip()
            files.append('transitions', row)
            with lock:
                kept[row['instance_id']] = row
                summary['kept'] += 1
            kept_here[bump] += 1
            kept_new += 1
            progress.write(f"collected {row['instance_id']}")
        return kept_new

    rejected: list[GitHubTokenRejected] = []   # the token was rejected: later repos are skipped, the run raises

    def run_repo(row: dict) -> None:
        try:
            if not rejected:
                process(row)
        except GitHubTokenRejected as error:
            rejected.append(error)
        except Exception as error:
            with lock:
                summary['errors'].append({'repo': row['repo'], 'error': str(error)})
        finally:
            with lock:
                progress.set_postfix(kept=summary['kept'], already=summary['already'],
                                     dropped=sum(summary['dropped'].values()), errors=len(summary['errors']), refresh=False)
                progress.update(1)

    with ThreadPoolExecutor(max_workers=max(1, config.workers)) as pool:
        list(pool.map(run_repo, repo_rows))
    progress.close()
    if rejected:
        raise rejected[0]
    summary['dropped'] = dict(summary['dropped'])
    summary.update(transitions=str(files.path('transitions')))
    return summary
