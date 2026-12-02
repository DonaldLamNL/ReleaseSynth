"""Pool of bare git mirrors (`<root>/<owner>_<repo>.git`): cloned once, then tags, files and diffs are read locally."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from filelock import FileLock

logger = logging.getLogger(__name__)

DEFAULT_ROOT = os.environ.get('INGEST_GIT_MIRRORS', 'data/mirrors')


class MirrorError(RuntimeError):
    pass


_GIT_CONFIG: Path | None = None


def git_env() -> dict[str, str]:
    """Environment for git on the mirror pool: the user's global config, plus `safe.directory = *` (mirrors may belong
    to another user) and the LFS filters off (a bare mirror holds no LFS objects, so a checkout would fail on them)."""
    global _GIT_CONFIG
    if _GIT_CONFIG is None or not _GIT_CONFIG.is_file():
        home = Path.home()
        user_configs = [os.environ.get('GIT_CONFIG_GLOBAL') or home / '.gitconfig',
                        Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config') / 'git' / 'config']
        includes = ''.join(f'[include]\n\tpath = {cfg}\n' for cfg in user_configs)
        path = Path(tempfile.gettempdir()) / f'ingest-mirror-git-{os.getuid()}.gitconfig'
        path.write_text(includes + '[safe]\n\tdirectory = *\n'
                        '[filter "lfs"]\n\tsmudge =\n\tclean =\n\tprocess =\n\trequired = false\n', encoding='utf-8')
        _GIT_CONFIG = path
    return {**os.environ, 'GIT_CONFIG_GLOBAL': str(_GIT_CONFIG), 'GIT_LFS_SKIP_SMUDGE': '1'}


def git(args: list[str], cwd: Path | str, timeout: int = 1800) -> str:
    result = subprocess.run(['git', *args], cwd=str(cwd), capture_output=True, text=True,
                            errors='replace', timeout=timeout, env=git_env())
    if result.returncode != 0:
        raise MirrorError(f"git {' '.join(args[:3])} failed in {cwd}: {result.stderr.strip()[-400:]}")
    return result.stdout


def mirror_path(root: Path | str, repo: str) -> Path | None:
    """Existing mirror for owner/name (case-insensitive like GitHub URLs), else None."""
    root = Path(root)
    want = f"{repo.replace('/', '_')}.git"
    if (root / want).is_dir():
        return root / want
    if root.is_dir():
        for name in os.listdir(root):
            if name.lower() == want.lower():
                return root / name
    return None


def healthy(mirror: Path) -> bool:
    """A complete bare mirror: HEAD present and git agrees it is bare (a killed clone is neither)."""
    if not (mirror / 'HEAD').is_file():
        return False
    result = subprocess.run(['git', '-C', str(mirror), 'rev-parse', '--is-bare-repository'], capture_output=True, text=True,
                            env=git_env())
    return result.returncode == 0 and result.stdout.strip() == 'true'


def _clone_mirror(root: Path, repo: str, path: Path, timeout: int) -> None:
    """Clone into <name>.partial and rename on success, so an interrupted clone never looks like a mirror."""
    partial = path.parent / f'{path.name}.partial'
    shutil.rmtree(partial, ignore_errors=True)
    logger.info('cloning mirror %s -> %s', repo, path)
    git(['clone', '--mirror', f'https://github.com/{repo}.git', partial.name], cwd=root, timeout=timeout)
    partial.rename(path)


def ensure_mirror(root: Path | str, repo: str, want_ref: str | None = None, timeout: int = 3600) -> Path:
    """Clone `--mirror` on first use, or when the directory is broken; fetch, then re-clone, when `want_ref` is
    missing. Callers for one repository take turns on a lock file."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with FileLock(str(_ensure_lock(root, repo.replace('/', '_'))), timeout=2 * timeout):
        return _ensure_mirror_locked(root, repo, want_ref, timeout)


def _ensure_lock(root: Path, stem: str) -> Path:
    return root / f'.{stem.lower()}.ensure.lock'


def _ensure_mirror_locked(root: Path, repo: str, want_ref: str | None, timeout: int) -> Path:
    path = mirror_path(root, repo) or root / f"{repo.replace('/', '_')}.git"
    if path.is_dir() and not healthy(path):
        logger.warning('mirror %s is incomplete; rebuilding', path.name)
        shutil.rmtree(path, ignore_errors=True)
    if not path.is_dir():
        _clone_mirror(root, repo, path, timeout)
    if want_ref and not has_ref(path, want_ref):
        logger.info('mirror %s lacks %s; fetching', path.name, want_ref)
        git(['fetch', '--all', '--tags', '--prune'], cwd=path, timeout=timeout)
        if not has_ref(path, want_ref):
            shutil.rmtree(path, ignore_errors=True)
            _clone_mirror(root, repo, path, timeout)
            if not has_ref(path, want_ref):
                raise MirrorError(f'{repo}: {want_ref} not found even after re-clone')
    return path


def has_ref(mirror: Path, ref: str) -> bool:
    return subprocess.run(['git', '-C', str(mirror), 'rev-parse', '--verify', '--quiet', f'{ref}^{{commit}}'],
                          capture_output=True, env=git_env()).returncode == 0


def list_tags(mirror: Path) -> list[dict[str, str]]:
    """[{tag, date, sha}] oldest first; date = tagger date for annotated tags, commit date otherwise."""
    out = git(['for-each-ref', 'refs/tags', '--sort=creatordate',
               '--format=%(refname:short)%09%(creatordate:iso-strict)%09%(*objectname)%(objectname)'], cwd=mirror)
    rows = []
    for line in out.splitlines():
        parts = line.split('\t')
        if len(parts) == 3 and parts[1]:
            rows.append({'tag': parts[0], 'date': parts[1], 'sha': parts[2][:40]})
    return rows


def ls_tree(mirror: Path, ref: str) -> list[str]:
    return git(['ls-tree', '-r', '--name-only', ref], cwd=mirror).splitlines()


def show_file(mirror: Path, ref: str, path: str, max_bytes: int = 2_000_000) -> str:
    text = git(['show', f'{ref}:{path}'], cwd=mirror)
    return text if len(text) <= max_bytes else text[:max_bytes]


def numstat(mirror: Path, a: str, b: str) -> list[tuple[int | None, int | None, str]]:
    """[(added, deleted, path)]; binary files carry None counts."""
    rows = []
    for line in git(['diff', '--numstat', f'{a}..{b}'], cwd=mirror, timeout=3600).splitlines():
        parts = line.split('\t', 2)
        if len(parts) != 3:
            continue
        added = None if parts[0] == '-' else int(parts[0])
        deleted = None if parts[1] == '-' else int(parts[1])
        rows.append((added, deleted, parts[2]))
    return rows
