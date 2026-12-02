"""Discover: one row of facts per repository (GitHub metadata, tags with dates, build profile)."""

from __future__ import annotations

import sys
import tomllib
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ingest.utils import gitmirror
from ingest.utils.github import language_label

BUILD_FILES = {
    'pyproject.toml': 'python', 'setup.py': 'python', 'setup.cfg': 'python', 'meson.build': 'meson',
    'CMakeLists.txt': 'cmake', 'configure.ac': 'autotools', 'configure': 'autotools', 'Makefile': 'make',
    'Makefile.am': 'autotools', 'Cargo.toml': 'cargo', 'go.mod': 'go', 'package.json': 'npm',
    'build.gradle': 'gradle', 'pom.xml': 'maven', 'BUILD': 'bazel', 'WORKSPACE': 'bazel', 'SConstruct': 'scons',
    'Gemfile': 'bundler', 'Rakefile': 'rake', 'binding.gyp': 'node-gyp', 'tsconfig.json': 'tsc',
}
NATIVE_EXT = {'.c', '.cc', '.cpp', '.cxx', '.h', '.hpp', '.pyx', '.pxd', '.rs', '.f90', '.f', '.cu'}
SKIP_DIRS = ('test', 'tests', 'testing', 'vendor', 'third_party', 'node_modules', 'docs', 'doc', 'examples', 'bench')
EXT_MARKERS = ('ext_modules', 'cythonize', 'Extension(')
# package.json markers of a native addon: a compile step, like ext_modules
NODE_NATIVE_MARKERS = ('node-gyp', 'node-addon-api', '"gypfile"', 'napi', 'prebuild-install', 'cmake-js', 'neon', 'node-pre-gyp')


def _build_backend(pyproject_text: str) -> str:
    try:
        return str(tomllib.loads(pyproject_text).get('build-system', {}).get('build-backend', ''))
    except tomllib.TOMLDecodeError:
        return ''


def build_profile(mirror: Path, ref: str) -> dict[str, Any]:
    """What building this repo involves, judged from its tree at `ref`."""
    files = gitmirror.ls_tree(mirror, ref)
    top_build = sorted({BUILD_FILES[Path(f).name] for f in files
                        if '/' not in f and Path(f).name in BUILD_FILES}
                       | ({'gem'} if any('/' not in f and f.endswith('.gemspec') for f in files) else set()))
    native = sum(Path(f).suffix.lower() in NATIVE_EXT for f in files
                 if not any(part in SKIP_DIRS for part in Path(f).parts[:-1]))
    backend, ext_modules = '', False
    for name in ('pyproject.toml', 'setup.py', 'setup.cfg'):
        if name in files:
            text = gitmirror.show_file(mirror, ref, name, max_bytes=200_000)
            if name == 'pyproject.toml':
                backend = _build_backend(text) or backend
            if any(marker in text for marker in EXT_MARKERS):
                ext_modules = True
    if 'package.json' in files and any(marker in gitmirror.show_file(mirror, ref, 'package.json', max_bytes=200_000)
                                       for marker in NODE_NATIVE_MARKERS):
        ext_modules = True
    if any(f.startswith('ext/') and f.endswith('extconf.rb') for f in files):  # ruby C extension
        ext_modules = True
    return {'build_systems': top_build, 'friction_tier': friction_tier(top_build, native, ext_modules, backend)}


def friction_tier(build_systems: list[str], native_files: int, ext_modules: bool, backend: str) -> str:
    """high: a native build (a compiled-language build system, ext_modules or a native addon, or >= 20 native files);
    mid: some native code, a Makefile or Rakefile, a TypeScript compile step, or a native-capable Python backend;
    low: the rest."""
    compiled = {'cmake', 'autotools', 'meson', 'cargo', 'go', 'scons', 'bazel', 'gradle', 'maven', 'node-gyp'}
    native_backend = any(k in backend for k in ('meson', 'scikit', 'maturin', 'setuptools-rust', 'setuptools_rust'))
    if native_files >= 20 or ext_modules or set(build_systems) & compiled:
        return 'high'
    if native_files >= 5 or set(build_systems) & {'make', 'rake', 'tsc'} or native_backend:
        return 'mid'
    return 'low'


def github_metadata(client: Any, repo: str) -> dict[str, Any] | None:
    """`topics`, `stars`, `license`, `pushed_at` and `language` from `GET /repos/{repo}`; None when GitHub does not
    know the repository."""
    data = client.rest_json(f'/repos/{repo}')
    if not data:
        return None
    return {'topics': list(data.get('topics') or []), 'stars': data.get('stargazers_count'),
            'license': (data.get('license') or {}).get('key', ''), 'pushed_at': data.get('pushed_at'),
            'language': language_label(data.get('language'))}   # GitHub's own name: 'TypeScript' -> 'typescript'


def ensure_metadata(src: dict[str, Any], github: Any = None) -> dict[str, Any]:
    """Fill missing GitHub facts once per repo; never substitute zero for unknown stars."""
    from ingest.chain.schema import portable_repo

    row = portable_repo(src)
    if row.get('language') and row.get('stars') is not None and isinstance(row.get('topics'), list):
        return row
    if github is None:
        raise ValueError(f'{row["repo"]}: missing language/stars/topics; GitHub metadata is required')
    metadata = github_metadata(github, row['repo'])
    if not metadata or not metadata.get('language') or metadata.get('stars') is None:
        raise ValueError(f'{row["repo"]}: GitHub metadata is incomplete')
    return {**row, **metadata}


def _discover_one(src: dict[str, Any], mirror_root: Path, ensure: bool, github: Any = None) -> dict[str, Any] | None:
    src = ensure_metadata(src, github)
    repo = src['repo']
    mirror = gitmirror.ensure_mirror(mirror_root, repo) if ensure else gitmirror.mirror_path(mirror_root, repo)
    if not mirror:
        return None
    tags = gitmirror.list_tags(mirror)
    head = tags[-1]['tag'] if tags else 'HEAD'
    return {'repo': repo, 'language': src.get('language', ''), 'stars': src.get('stars'),
            'license': src.get('license'), 'pushed_at': src.get('pushed_at'), 'topics': src.get('topics', []),
            'link': f'https://github.com/{repo}', 'tags': tags, 'profile': build_profile(mirror, head)}


def _save_repo(files, known: dict[str, dict], repo: str, fields: dict[str, Any]) -> None:
    """Append the merged repo row; the last line per repo wins."""
    from ingest.chain.schema import portable_repo
    known[repo] = portable_repo({**known.get(repo, {}), **fields, 'repo': repo})
    files.append('repos', known[repo])


def discover_repos(repo_rows: list[dict[str, Any]], mirror_root: Path, root: Path,
                   ensure: bool = True, workers: int = 4, client_factory: Any = None) -> dict[str, Any]:
    """One row per repo, appended to chain_repos.jsonl as each finishes (resumable: known repos are skipped).
    Missing mirrors are cloned when `ensure`; otherwise the repo is skipped."""
    from ingest.chain.store import ChainFiles

    files = ChainFiles(root)
    known = {key[0]: row for key, row in files.latest('repos').items()}
    existing = set(known)
    todo = [r for r in repo_rows if r['repo'] not in existing]
    summary: dict[str, Any] = {'repos': len(repo_rows), 'already': len(existing & {r['repo'] for r in repo_rows}),
                               'written': 0, 'skipped': 0, 'errors': []}
    lock = threading.Lock()

    def run(src: dict[str, Any]) -> None:
        try:
            row = _discover_one(src, mirror_root, ensure, client_factory() if client_factory else None)
        except Exception as error:  # noqa: BLE001 - one bad repo must not stop the sweep
            with lock:
                summary['errors'].append({'repo': src['repo'], 'error': repr(error)[:300]})
            print(f"[{src['repo']}] discover failed: {repr(error)[:160]}", file=sys.stderr, flush=True)
            return
        with lock:
            if row is None:
                summary['skipped'] += 1
                return
            _save_repo(files, known, row['repo'], row)
            summary['written'] += 1
        print(f"[{src['repo']}] {len(row['tags'])} tags, tier={row['profile']['friction_tier']}, "
              f"build={row['profile']['build_systems']}", file=sys.stderr, flush=True)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(run, todo))
    summary['out'] = str(files.path('repos'))
    return summary
