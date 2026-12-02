"""Chain storage: JSONL layers for discover and collect; one SQLite database for extraction, matching and build."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from filelock import FileLock

from ingest.utils.jsonl import dumps_line, iter_jsonl

DEFAULT_ROOT = Path('data')
SEED_DB = 'chain_seed.db'
FILES: dict[str, tuple[str, tuple[str, ...]]] = {   # layer -> (file, key fields)
    'repos': ('chain_repos.jsonl', ('repo',)),
    'transitions': ('chain_transitions.jsonl', ('instance_id',)),
    'dropped': ('chain_transitions_dropped.jsonl', ('repo', 'to_tag')),
}
STAGES = ('extraction', 'matching', 'build')
RESULT_FIELDS = {'extraction': ('changes',), 'matching': ('assignments', 'unmatched', 'file_lines'),
                 'build': ('dockerfile', 'run_tests', 'rebuild', 'test_files', 'tests', 'reference')}
_RESTARTS = {'extraction': ('matching', 'build'), 'matching': ('build',), 'build': ()}   # a new result voids the later stages
SIZE_FIELDS = ('diff_loc', 'lines_of_changes', 'diff_files')   # source files only, vendor excluded (the matching rule)
# status: NULL (nothing recorded), 'pending' (matching: some batches recorded), 'success' or 'failed'
SUCCESS, FAILED, PENDING = 'success', 'failed', 'pending'


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec='seconds')


def input_hash(row: dict[str, Any]) -> str:
    """Hash of what extraction reads; when it changes, every stage restarts."""
    parts = [row.get(key) for key in ('repo', 'from_sha', 'to_sha', 'notes_text')]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


class ChainFiles:
    """Append-only JSONL layers; the last line per key wins."""

    def __init__(self, root: Path | str = DEFAULT_ROOT):
        self.root = Path(root)

    def path(self, layer: str) -> Path:
        return self.root / FILES[layer][0]

    def append(self, layer: str, row: dict[str, Any]) -> None:
        missing = [field for field in FILES[layer][1] if field not in row]
        if missing:
            raise ValueError(f'{layer} row lacks {missing}')
        path = self.path(layer)
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(path) + '.lock', timeout=120), path.open('a', encoding='utf-8') as handle:
            handle.write(dumps_line(row))

    def rows(self, layer: str) -> Iterator[dict[str, Any]]:
        path = self.path(layer)
        return iter_jsonl(path) if path.is_file() else iter(())

    def latest(self, layer: str) -> dict[tuple, dict[str, Any]]:
        fields = FILES[layer][1]
        return {tuple(row.get(field) for field in fields): row for row in self.rows(layer)}


class SeedDB:
    """One row per transition in each of `extraction`, `matching` and `build`: status, details, result, finished_at.
    A row changes only when a batch or a whole stage has finished."""

    def __init__(self, path: Path | str = DEFAULT_ROOT / SEED_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('CREATE TABLE IF NOT EXISTS transitions (instance_id TEXT PRIMARY KEY, repo TEXT, language TEXT, '
                         'input_hash TEXT, ' + ', '.join(f'{name} INTEGER' for name in SIZE_FIELDS) + ')')
            for stage in STAGES:
                conn.execute(f'CREATE TABLE IF NOT EXISTS {stage} (instance_id TEXT PRIMARY KEY, status TEXT, '
                             'details TEXT, result TEXT, finished_at TEXT)')
            conn.execute('CREATE TABLE IF NOT EXISTS matching_batches (instance_id TEXT, batch TEXT, assignments TEXT NOT NULL, '
                         'usage TEXT, finished_at TEXT, PRIMARY KEY(instance_id, batch))')

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=60)
        conn.execute('PRAGMA synchronous=NORMAL')
        try:
            with conn:   # one short transaction per call
                yield conn
        finally:
            conn.close()

    def sync(self, transitions: list[dict[str, Any]]) -> dict[str, int]:
        """Register collected transitions and their diff stats (status NULL); changed inputs restart every stage."""
        added = restarted = 0
        with self._connect() as conn:
            known = dict(conn.execute('SELECT instance_id,input_hash FROM transitions'))
            for row in transitions:
                key, digest, stats = row['instance_id'], input_hash(row), row.get('diff_stats') or {}
                conn.execute('INSERT OR REPLACE INTO transitions VALUES (?,?,?,?,?,?,?)',
                             (key, row.get('repo'), row.get('language'), digest, *(stats.get(name) for name in SIZE_FIELDS)))
                if known.get(key) == digest:
                    continue
                added += key not in known
                restarted += key in known
                for stage in STAGES:
                    conn.execute(f'INSERT OR REPLACE INTO {stage}(instance_id,status) VALUES (?,NULL)', (key,))
                conn.execute('DELETE FROM matching_batches WHERE instance_id=?', (key,))
        return {'added': added, 'restarted': restarted}

    def finish(self, stage: str, instance_id: str, status: str, details: dict[str, Any], **result: Any) -> None:
        if status not in (SUCCESS, FAILED) or set(result) - set(RESULT_FIELDS[stage]):
            raise ValueError(f'{stage} finishes as success or failed with {RESULT_FIELDS[stage]}')
        with self._connect() as conn:
            conn.execute(f'INSERT INTO {stage} VALUES (?,?,?,?,?) ON CONFLICT(instance_id) DO UPDATE SET '
                         'status=excluded.status, details=excluded.details, result=excluded.result, finished_at=excluded.finished_at',
                         (instance_id, status, json.dumps(details, ensure_ascii=False), json.dumps(result, ensure_ascii=False), _now()))
            if stage == 'extraction':   # its verified batches describe the previous changes
                conn.execute('DELETE FROM matching_batches WHERE instance_id=?', (instance_id,))
            for later in _RESTARTS[stage]:
                conn.execute(f'INSERT INTO {later}(instance_id,status) VALUES (?,NULL) ON CONFLICT(instance_id) DO UPDATE SET '
                             'status=NULL, details=NULL, result=NULL, finished_at=NULL', (instance_id,))

    def built_transitions(self) -> list[tuple[str, dict, dict, dict]]:
        """(instance_id, extraction, matching, build) of every transition with an environment: the synth pool."""
        with self._connect() as conn:
            rows = conn.execute("SELECT b.instance_id, e.result, m.result, b.result, b.details FROM build b JOIN matching m USING(instance_id) "
                                "JOIN extraction e USING(instance_id) WHERE b.status IS 'success' AND m.status IS 'success'").fetchall()
        return [(key, json.loads(ext or '{}'), json.loads(mat or '{}'), {**json.loads(res or '{}'), 'details': json.loads(det or '{}')})
                for key, ext, mat, res, det in rows]

    def get(self, stage: str, instance_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(f'SELECT status,details,result,finished_at FROM {stage} WHERE instance_id=?', (instance_id,)).fetchone()
        status, details, result, finished_at = row or (None, None, None, None)
        return {'status': status, 'details': json.loads(details) if details else None, 'finished_at': finished_at,
                **(json.loads(result) if result else {})}

    def todo(self, stages: tuple[str, ...], *, min_diff_loc: int | None = None, max_diff_loc: int | None = None) -> list[str]:
        """Transitions with work left in any of `stages` (the previous stage succeeded, its own has not), within the
        diff_loc bounds. The order is a fixed shuffle (hash of the id), so whatever is finished is a fair sample."""
        wanted = {'extraction': "e.status IS NOT 'success'",
                  'matching': "e.status IS 'success' AND m.status IS NOT 'success'",
                  'build': "m.status IS 'success' AND b.status IS NOT 'success'"}
        where, values = ['(' + ' OR '.join(f'({wanted[stage]})' for stage in stages) + ')'], []
        if min_diff_loc is not None:
            where.append('t.diff_loc >= ?'); values.append(min_diff_loc)
        if max_diff_loc is not None:
            where.append('t.diff_loc < ?'); values.append(max_diff_loc)
        with self._connect() as conn:
            keys = [row[0] for row in conn.execute(
                'SELECT t.instance_id FROM transitions t JOIN extraction e USING(instance_id) JOIN matching m USING(instance_id) '
                'JOIN build b USING(instance_id) WHERE ' + ' AND '.join(where), values)]
        return sorted(keys, key=lambda key: hashlib.sha256(key.encode()).digest())

    def overview(self) -> dict[str, int]:
        """Successes per stage and the `total` of transitions."""
        with self._connect() as conn:
            return {**{stage: conn.execute(f"SELECT count(*) FROM {stage} WHERE status IS 'success'").fetchone()[0] for stage in STAGES},
                    'total': conn.execute('SELECT count(*) FROM transitions').fetchone()[0]}

    def built(self, repo: str) -> list[tuple[str, str]]:
        """(instance_id, Dockerfile) of the repository's successful builds: references for its other transitions."""
        with self._connect() as conn:
            return [(key, json.loads(result)['dockerfile']) for key, result in conn.execute(
                "SELECT b.instance_id, b.result FROM build b JOIN transitions t USING(instance_id) "
                "WHERE t.repo=? AND b.status IS 'success'", (repo,))]

    def counts(self, stage: str) -> dict[str, int]:
        with self._connect() as conn:
            return {str(status): count for status, count in conn.execute(f'SELECT status,count(*) FROM {stage} GROUP BY status')}

    def add_batch(self, instance_id: str, batch: str, assignments: list, usage: dict | None = None) -> None:
        """Record one verified batch and mark the transition's matching `pending`."""
        with self._connect() as conn:
            conn.execute('INSERT OR REPLACE INTO matching_batches VALUES (?,?,?,?,?)',
                         (instance_id, batch, json.dumps(assignments, ensure_ascii=False), json.dumps(usage), _now()))
            conn.execute("UPDATE matching SET status=? WHERE instance_id=? AND status IS NOT 'success'", (PENDING, instance_id))

    def drop_batch(self, instance_id: str, batch: str) -> None:
        with self._connect() as conn:
            conn.execute('DELETE FROM matching_batches WHERE instance_id=? AND batch=?', (instance_id, batch))

    def batches(self, instance_id: str) -> dict[str, dict]:
        """{batch: {assignments, usage}} of the batches recorded for the transition."""
        with self._connect() as conn:
            return {batch: {'assignments': json.loads(rows), 'usage': json.loads(usage) if usage else None}
                    for batch, rows, usage in conn.execute(
                        'SELECT batch,assignments,usage FROM matching_batches WHERE instance_id=? ORDER BY batch', (instance_id,))}
