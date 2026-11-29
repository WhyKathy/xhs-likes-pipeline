"""SQLite 持久队列。

为什么不是内存队列：采集端「受理即返回」之后，处理进度就只剩服务端这一份记录。
进程一重启内存队列就空了，那批 note_id 在采集端已被标记为 processed，永远不会重投，
等于静默丢失。落盘是这条链路能不能自愈的前提。

为什么没有锁和超时：消费者只有一个线程（worker）。串行由「谁在消费」保证，
而不是由「谁抢到了锁」保证——后者会引入超时、503、死锁一整套问题（PRD §7.4）。
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from . import store

_STATUSES = ("queued", "processing", "done", "failed", "dead")

# 消费顺序的随机键。为什么不让它等于入库顺序：入库顺序就是「赞过」列表的
# 滚动顺序，也就是点赞时间的近似逆序。按它逐条访问，等于把「我点赞的时间线」
# 完整地按顺序念给站点听一遍——这是形态特征，不是速率问题，降速也降不掉。
# 随机键在入队时定一次，之后稳定不变，所以既打散了顺序，又不会出现
# 「同一条被反复抽中」的饥饿问题（ORDER BY RANDOM() 每次重抽，会有这个毛病）。
_RAND_SQL = "(abs(random() % 1000000) / 1000000.0)"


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

            # 老库升级：v0.1 之前没有 comments 列。重建表会丢数据，加列不会。
            cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
            if "comments" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN comments TEXT NOT NULL DEFAULT '[]'")

            # 老库升级：加 shuffle_key，并给存量行补随机键。不补的话它们的键
            # 全是默认值 0，等于整队存量仍然按老顺序排在最前面，打乱只对新入库生效。
            if "shuffle_key" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN shuffle_key REAL NOT NULL DEFAULT 0")
            # 老库升级：加 claimed_at。存量 processing 行没有认领时刻，保留 0；
            # 它们必然是旧进程中断留下的（单消费者，新进程启动时不可能有别人
            # 正在处理），reclaim_stale 会把 claimed_at=0 一并回收。
            if "claimed_at" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN claimed_at REAL NOT NULL DEFAULT 0")
            c.execute(f"UPDATE jobs SET shuffle_key = {_RAND_SQL} WHERE shuffle_key <= 0")
            # 索引必须建在加列之后：老库第一次升级时这一列还不存在
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_pick ON jobs(status, shuffle_key)")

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
                    " comments, status, attempts, last_error, shuffle_key, created_at, updated_at)"
                    f" VALUES (?,?,?,?,?,?, 'queued', 0, '', {_RAND_SQL}, ?, ?)",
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
                # 重投时用新链接覆盖旧的：token 会过期，旧链接可能已经废了。
                # 顺带换一把随机键，让它落回队列的随机位置而不是老位置。
                c.execute(
                    "UPDATE jobs SET status='queued', source_url=?, batch_id=?,"
                    " capture_via=?, comments=?, last_error='',"
                    f" shuffle_key={_RAND_SQL}, updated_at=? WHERE note_id=?",
                    (source_url, batch_id, capture_via, cjson, now, note_id),
                )
                return "queued"

            return "exists"

    # ------------------------------------------------------------ 消费

    def claim_next(self) -> dict | None:
        """原子取一条。BEGIN IMMEDIATE 让「选中 + 标记」不可被打断。

        排序键是 shuffle_key 而不是 created_at：入库时间恒等于点赞时间线上的
        位置，按它取等于按点赞顺序逐条访问（见文件头 _RAND_SQL 的说明）。
        rowid 只做兜底，防止键恰好相等时顺序不确定。
        """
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
            d = dict(row)
            d["status"] = "processing"
            d["hint"] = json.loads(d.get("hint") or "{}")
            d["comments"] = json.loads(d.get("comments") or "[]")
            return d

    def finish(self, note_id: str, attempts: int = 1) -> None:
        self._update(note_id, "done", attempts, "")

    def fail(self, note_id: str, error: str, attempts: int, dead: bool = False) -> None:
        self._update(note_id, "dead" if dead else "failed", attempts, error[:500])

    def reclaim_stale(self, max_age_s: float = 900.0, now: float | None = None) -> int:
        """启动时把超时的 processing 放回 queued，返回回收条数。

        为什么要做：消费进程被 kill -9 / 断电 / 休眠打断时，正在处理那条永远
        停在 processing。stats 看着像卡死，实际要靠手工 SQL 或 requeue 才能
        恢复。认领时记 claimed_at（epoch 秒），启动时扫描超过 max_age_s 的
        作业放回队列——attempts 不增，因为这次中断不算一次业务失败。

        claimed_at=0 的老库存量行一并回收：单消费者前提下，新进程启动时
        不可能还有别的进程正在处理它，只能是上次中断的残留。

        换随机键的理由同 requeue：留着旧键，回收的那条很可能又排到队头，
        等于把刚才中断的访问立刻重来一遍。
        """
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
        """软失败（可重试）：放回队列，等下一轮。

        换一把新随机键：留着旧键的话，一条软失败的记录很可能仍排在队头，
        下一秒又被抽中，变成「同一条连打」——这既是最像爬虫的节奏，也把
        退避时间白白浪费掉了。
        """
        with self._conn() as c:
            c.execute(
                f"UPDATE jobs SET status='queued', attempts=?, last_error=?,"
                f" shuffle_key={_RAND_SQL}, updated_at=? WHERE note_id=?",
                (attempts, error[:500], store.now_iso(), note_id),
            )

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

    def reopen(self, note_ids: list[str]) -> int:
        """把已完成的作业重新排队。用于「队列说完成了、落盘其实不完整」。

        和 revive 分开：revive 处理的是 failed/dead（请求失败），这里处理的是
        done 但缺数据（请求成功、媒体没落全）。合并成一个命令的后果是，
        一次「补缺口」会把所有失败条目也重打一遍。
        """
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
        """把 failed/dead 重新排队。人工排障后手动触发（PRD：失效条目不自动重试）。

        复活时重掷随机键：一批人工作业如果按原键排，等于又把「同一时间段的一批」
        连着打一遍，刚冷却完就重演一次同样的访问形态。
        """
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
