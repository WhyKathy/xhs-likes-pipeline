"""Persist and atomically claim note-processing jobs in SQLite."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from . import store

_STATUSES = ("queued", "processing", "done", "failed", "dead")

# Persist the ordering key so retries do not redraw every job.
_RAND_SQL = "(abs(random() % 1000000) / 1000000.0)"


def _job_row(row: sqlite3.Row) -> dict:
    """Convert a database row to a job and decode its comments."""
    d = dict(row)
    d["comments"] = json.loads(d.get("comments") or "[]")
    return d


class Queue:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @contextmanager
    def _conn(self):
        """Give each operation its own SQLite connection for cross-thread use."""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init(self) -> None:
        with self._conn() as c:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    note_id     TEXT PRIMARY KEY,
                    batch_id    TEXT NOT NULL DEFAULT '',
                    source_url  TEXT NOT NULL,
                    capture_via TEXT NOT NULL DEFAULT 'xhr',
                    hint        TEXT NOT NULL DEFAULT '{}',
                    comments    TEXT NOT NULL DEFAULT '[]',
                    status      TEXT NOT NULL DEFAULT 'queued',
                    attempts    INTEGER NOT NULL DEFAULT 0,
                    claimed_at  REAL NOT NULL DEFAULT 0,
                    last_error  TEXT NOT NULL DEFAULT '',
                    shuffle_key REAL NOT NULL DEFAULT 0,
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL
                )
                """
            )
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_batch ON jobs(batch_id)")

            # Add this column in place to preserve existing jobs.
            cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
            if "comments" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN comments TEXT NOT NULL DEFAULT '[]'")

            # Assign ordering keys to existing jobs as part of the migration.
            if "shuffle_key" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN shuffle_key REAL NOT NULL DEFAULT 0")
            # Existing claims get a zero timestamp and can be reclaimed on restart.
            if "claimed_at" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN claimed_at REAL NOT NULL DEFAULT 0")
            c.execute(f"UPDATE jobs SET shuffle_key = {_RAND_SQL} WHERE shuffle_key <= 0")
            # Create the index after adding its columns on older databases.
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_pick ON jobs(status, shuffle_key)")


    def enqueue(
        self,
        note_id: str,
        source_url: str,
        batch_id: str = "",
        capture_via: str = "xhr",
        comments: list | None = None,
    ) -> str:
        """Return created, queued, or exists for a submitted note."""
        now = store.now_iso()
        cjson = json.dumps(comments or [], ensure_ascii=False)
        with self._conn() as c:
            row = c.execute("SELECT status FROM jobs WHERE note_id = ?", (note_id,)).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO jobs (note_id, batch_id, source_url, capture_via, comments,"
                    " status, attempts, last_error, shuffle_key, created_at, updated_at)"
                    f" VALUES (?,?,?,?,?, 'queued', 0, '', {_RAND_SQL}, ?, ?)",
                    (note_id, batch_id, source_url, capture_via, cjson, now, now),
                )
                return "created"

            if row["status"] in ("failed", "dead"):
                # Replace expired links when a job is submitted again.
                c.execute(
                    "UPDATE jobs SET status='queued', source_url=?, batch_id=?,"
                    " capture_via=?, comments=?, last_error='',"
                    f" shuffle_key={_RAND_SQL}, updated_at=? WHERE note_id=?",
                    (source_url, batch_id, capture_via, cjson, now, note_id),
                )
                return "queued"

            return "exists"


    def claim_next(self) -> dict | None:
        """Claim a job in an immediate transaction before releasing the write lock."""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT * FROM jobs WHERE status='queued' ORDER BY shuffle_key, rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "UPDATE jobs SET status='processing', claimed_at=?, updated_at=? WHERE note_id=?",
                (time.time(), store.now_iso(), row["note_id"]),
            )
            d = _job_row(row)
            d["status"] = "processing"
            return d

    def finish(self, note_id: str, attempts: int) -> None:
        self._update(note_id, "done", attempts, "")

    def fail(self, note_id: str, error: str, attempts: int, dead: bool = False) -> None:
        self._update(note_id, "dead" if dead else "failed", attempts, error[:500])

    def reclaim_stale(self, max_age_s: float = 900.0, now: float | None = None) -> int:
        """Requeue jobs left claimed beyond the timeout."""
        cutoff = (time.time() if now is None else now) - max_age_s
        with self._conn() as c:
            rows = c.execute(
                "SELECT note_id FROM jobs WHERE status='processing'"
                " AND (claimed_at=0 OR claimed_at < ?)",
                (cutoff,),
            ).fetchall()
            if not rows:
                return 0
            stamp = store.now_iso()
            for r in rows:
                c.execute(
                    f"UPDATE jobs SET status='queued', shuffle_key={_RAND_SQL},"
                    " claimed_at=0, last_error='', updated_at=? WHERE note_id=?",
                    (stamp, r["note_id"]),
                )
            return len(rows)

    def requeue(self, note_id: str, error: str, attempts: int) -> None:
        """Return a retryable job to the queue."""
        with self._conn() as c:
            c.execute(
                f"UPDATE jobs SET status='queued', attempts=?, last_error=?,"
                f" shuffle_key={_RAND_SQL}, updated_at=? WHERE note_id=?",
                (attempts, error[:500], store.now_iso(), note_id),
            )

    def _update(self, note_id: str, status: str, attempts: int, error: str) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE jobs SET status=?, attempts=?, last_error=?, updated_at=? WHERE note_id=?",
                (status, attempts, error, store.now_iso(), note_id),
            )


    def get(self, note_id: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE note_id=?", (note_id,)).fetchone()
            return _job_row(row) if row else None

    def by_batch(self, batch_id: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT note_id, status, attempts, last_error FROM jobs"
                " WHERE batch_id=? ORDER BY created_at, rowid",
                (batch_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def stats(self) -> dict:
        with self._conn() as c:
            rows = c.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status").fetchall()
            out = {s: 0 for s in _STATUSES}
            for r in rows:
                out[r["status"]] = r["n"]
            out["total"] = sum(out.values())
            return out

    def list_by_status(self, status: str, limit: int = 200) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT note_id, source_url, attempts, last_error FROM jobs"
                " WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def reopen(self, note_ids: list[str]) -> int:
        """Requeue completed jobs whose archives need repair."""
        if not note_ids:
            return 0
        n = 0
        with self._conn() as c:
            for nid in note_ids:
                cur = c.execute(
                    f"UPDATE jobs SET status='queued', attempts=0, shuffle_key={_RAND_SQL},"
                    " last_error='', updated_at=? WHERE note_id=? AND status='done'",
                    (store.now_iso(), nid),
                )
                n += cur.rowcount
        return n

    def done_ids(self) -> list[str]:
        with self._conn() as c:
            return [r["note_id"] for r in c.execute("SELECT note_id FROM jobs WHERE status='done'")]

    def revive(self, note_ids: list[str] | None = None) -> int:
        """Manually requeue failed or unavailable jobs."""
        with self._conn() as c:
            if note_ids:
                q = ",".join("?" * len(note_ids))
                cur = c.execute(
                    f"UPDATE jobs SET status='queued', attempts=0, shuffle_key={_RAND_SQL},"
                    f" updated_at=? WHERE note_id IN ({q}) AND status IN ('failed','dead')",
                    (store.now_iso(), *note_ids),
                )
            else:
                cur = c.execute(
                    f"UPDATE jobs SET status='queued', attempts=0, shuffle_key={_RAND_SQL},"
                    " updated_at=? WHERE status IN ('failed','dead')",
                    (store.now_iso(),),
                )
            return cur.rowcount
