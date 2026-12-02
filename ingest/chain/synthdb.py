"""chain_synth.db: one JSON record per synthesized task or failed attempt, keyed by (batch, instance_id, change_id)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SYNTH_DB = 'chain_synth.db'
COLUMNS = ('batch', 'instance_id', 'change_id', 'status', 'finished_at', 'repo', 'language', 'model', 'f2p', 'record')
TABLE = ('CREATE TABLE IF NOT EXISTS tasks (batch TEXT, instance_id TEXT, change_id TEXT, status TEXT, finished_at TEXT, '
         'repo TEXT, language TEXT, model TEXT, f2p INTEGER, record TEXT, PRIMARY KEY(batch, instance_id, change_id))')


def row_of(record: dict[str, Any]) -> tuple:
    """The tasks row of one record; the indexed columns are read from it."""
    source, author = record['source'], record.get('author') or {}
    return (record['batch'], source['instance_id'], source['change_id'], record['status'], record.get('finished_at'), source.get('repo'),
            source.get('language'), author.get('model'), len((record.get('task') or {}).get('f2p_node_ids') or []),
            json.dumps(record, ensure_ascii=False))


class SynthDB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute(TABLE)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=60)
        conn.execute('PRAGMA synchronous=NORMAL')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def put(self, record: dict[str, Any]) -> None:
        """Insert or replace one record."""
        with self._connect() as conn:
            conn.execute(f'INSERT OR REPLACE INTO tasks ({",".join(COLUMNS)}) VALUES ({",".join("?" * len(COLUMNS))})', row_of(record))

    def get(self, batch: str, instance_id: str, change_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute('SELECT record FROM tasks WHERE batch=? AND instance_id=? AND change_id=?', (batch, instance_id, change_id)).fetchone()
        return json.loads(row[0]) if row else None

    def records(self, batch: str | None = None, status: str | None = None) -> Iterator[dict[str, Any]]:
        query, args = 'SELECT record FROM tasks WHERE 1=1', []
        if batch:
            query, args = query + ' AND batch=?', args + [batch]
        if status:
            query, args = query + ' AND status=?', args + [status]
        with self._connect() as conn:
            rows = conn.execute(query + ' ORDER BY batch, instance_id, change_id', args).fetchall()
        for (text,) in rows:
            yield json.loads(text)

    def done(self, batch: str) -> set[tuple[str, str]]:
        """Seeds of this batch whose task was made; a rerun of the batch leaves them alone."""
        with self._connect() as conn:
            return {(k, c) for k, c in conn.execute("SELECT instance_id, change_id FROM tasks WHERE batch=? AND status='success'", (batch,))}

    def counts(self, batch: str) -> dict[str, int]:
        with self._connect() as conn:
            return {str(s): n for s, n in conn.execute('SELECT status, count(*) FROM tasks WHERE batch=? GROUP BY status', (batch,))}

    def batches(self) -> dict[str, dict[str, int]]:
        with self._connect() as conn:
            rows = conn.execute('SELECT batch, status, count(*) FROM tasks GROUP BY batch, status').fetchall()
        out: dict[str, dict[str, int]] = {}
        for batch, status, n in rows:
            out.setdefault(batch, {})[status] = n
        return out

