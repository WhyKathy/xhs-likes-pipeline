"""SQLite 持久队列。

为什么不是内存队列：油猴脚本「受理即返回」之后，处理进度就只剩服务端这一份记录。
进程一重启内存队列就空了，那批 note_id 在脚本侧已被标记为 processed，永远不会重投，
等于静默丢失。落盘是这条链路能不能自愈的前提。

为什么没有锁和超时：消费者只有一个线程（worker）。串行由「谁在消费」保证，
而不是由「谁抢到了锁」保证——后者会引入超时、503、死锁一整套问题（PRD §7.4）。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import store

_STATUSES = ("queued", "processing", "done", "failed", "dead")


class Queue:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @contextmanager
    def _conn(self):
        """每次操作开一条连接。worker 与 HTTP 线程各自独立，避免共享连接跨线程报错。"""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")  # 读写可并发，写仍是串行的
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
                    last_error  TEXT NOT NULL DEFAULT '',
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL
                )
                """
            )
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_batch ON jobs(batch_id)")

            # 老库升级：v0.1 之前没有 comments 列。重建表会丢数据，加列不会。
            cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
            if "comments" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN comments TEXT NOT NULL DEFAULT '[]'")

    # ------------------------------------------------------------ 入队

    def enqueue(
        self,
        note_id: str,
        source_url: str,
        batch_id: str = "",
        capture_via: str = "xhr",
        hint: dict | None = None,
        comments: list | None = None,
    ) -> str:
        """返回 created / queued / exists。

        created = 全新入队；queued = 之前失败过，重新排队（允许重投补齐）；
        exists  = 已在队列或已完成，不动它。
        """
        now = store.now_iso()
        cjson = json.dumps(comments or [], ensure_ascii=False)
        with self._conn() as c:
            row = c.execute("SELECT status FROM jobs WHERE note_id = ?", (note_id,)).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO jobs (note_id, batch_id, source_url, capture_via, hint,"
                    " comments, status, attempts, last_error, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?, 'queued', 0, '', ?, ?)",
                    (
                        note_id,
                        batch_id,
                        source_url,
                        capture_via,
                        json.dumps(hint or {}, ensure_ascii=False),
                        cjson,
                        now,
                        now,
                    ),
                )
                return "created"

            if row["status"] in ("failed", "dead"):
                # 重投时用新链接覆盖旧的：token 会过期，旧链接可能已经废了
                c.execute(
                    "UPDATE jobs SET status='queued', source_url=?, batch_id=?,"
                    " capture_via=?, comments=?, last_error='', updated_at=? WHERE note_id=?",
                    (source_url, batch_id, capture_via, cjson, now, note_id),
                )
                return "queued"

            return "exists"

    # ------------------------------------------------------------ 消费

    def claim_next(self) -> dict | None:
        """原子取一条。BEGIN IMMEDIATE 让「选中 + 标记」不可被打断。"""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT * FROM jobs WHERE status='queued' ORDER BY created_at, rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "UPDATE jobs SET status='processing', updated_at=? WHERE note_id=?",
                (store.now_iso(), row["note_id"]),
            )
            d = dict(row)
            d["status"] = "processing"
            d["hint"] = json.loads(d.get("hint") or "{}")
            d["comments"] = json.loads(d.get("comments") or "[]")
            return d

    def finish(self, note_id: str, attempts: int = 1) -> None:
        self._update(note_id, "done", attempts, "")

    def fail(self, note_id: str, error: str, attempts: int, dead: bool = False) -> None:
        self._update(note_id, "dead" if dead else "failed", attempts, error[:500])

    def requeue(self, note_id: str, error: str, attempts: int) -> None:
        """软失败（可重试）：放回队列，等下一轮。"""
        self._update(note_id, "queued", attempts, error[:500])

    def _update(self, note_id: str, status: str, attempts: int, error: str) -> None:
        assert status in _STATUSES
        with self._conn() as c:
            c.execute(
                "UPDATE jobs SET status=?, attempts=?, last_error=?, updated_at=? WHERE note_id=?",
                (status, attempts, error, store.now_iso(), note_id),
            )

    # ------------------------------------------------------------ 查询

    def get(self, note_id: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE note_id=?", (note_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["hint"] = json.loads(d.get("hint") or "{}")
            d["comments"] = json.loads(d.get("comments") or "[]")
            return d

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
            out["total"] = sum(v for k, v in out.items() if k != "total")
            return out

    def list_by_status(self, status: str, limit: int = 200) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT note_id, source_url, attempts, last_error FROM jobs"
                " WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def revive(self, note_ids: list[str] | None = None) -> int:
        """把 failed/dead 重新排队。人工排障后手动触发（PRD：失效条目不自动重试）。"""
        with self._conn() as c:
            if note_ids:
                q = ",".join("?" * len(note_ids))
                cur = c.execute(
                    f"UPDATE jobs SET status='queued', attempts=0, updated_at=?"
                    f" WHERE note_id IN ({q}) AND status IN ('failed','dead')",
                    (store.now_iso(), *note_ids),
                )
            else:
                cur = c.execute(
                    "UPDATE jobs SET status='queued', attempts=0, updated_at=?"
                    " WHERE status IN ('failed','dead')",
                    (store.now_iso(),),
                )
            return cur.rowcount
