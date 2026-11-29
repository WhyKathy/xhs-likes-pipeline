"""队列消费顺序测试。

这套测试盯的是一件容易回归的事：消费顺序必须与入队顺序脱钩。
入队顺序恒等于「赞过」列表的滚动顺序，也就是点赞时间线的逆序；一旦
claim_next 又退回 ORDER BY created_at，访问形态立刻变回「按点赞时间念一遍」，
而且这种回归在功能上完全看不出问题——数据照样全对，只是容易被风控认出来。
"""

from __future__ import annotations

import sqlite3
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import tmpdir  # noqa: E402
from service.queue import Queue  # noqa: E402


def url_for(i: int) -> str:
    return f"https://www.xiaohongshu.com/explore/{i:024d}?xsec_token=T{i}&xsec_source=pc_user"


class QueueOrderCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tmpdir())
        self.q = Queue(self.tmp / "queue.sqlite")

    # 不写 tearDown：本机安全策略会拦 rmdir/unlink，删临时目录只会让测试
    # 在清理阶段报错（看起来像被测代码坏了）。临时目录留在 .test-tmp/ 下，
    # 与其它测试文件的做法一致。

    def _drain(self, n: int) -> list[str]:
        out = []
        for _ in range(n):
            job = self.q.claim_next()
            if job is None:
                break
            out.append(job["note_id"])
        return out

    def test_enqueue_assigns_distinct_random_keys(self):
        for i in range(8):
            self.q.enqueue(f"n{i}", url_for(i))
        keys = [self.q.get(f"n{i}")["shuffle_key"] for i in range(8)]
        self.assertEqual(len(set(keys)), 8, "每条入队都该有独立的随机键")
        for k in keys:
            self.assertGreater(k, 0.0)
            self.assertLess(k, 1.0)

    def test_claim_order_follows_shuffle_key_not_insert_order(self):
        for i in range(12):
            self.q.enqueue(f"n{i}", url_for(i))
        keys = {f"n{i}": self.q.get(f"n{i}")["shuffle_key"] for i in range(12)}
        expect = sorted(keys, key=lambda n: keys[n])
        got = self._drain(12)
        self.assertEqual(got, expect, "取用顺序应当就是 shuffle_key 升序")
        # 12 条恰好按入队顺序排出来的概率是 1/12!，可以当它不会发生
        self.assertNotEqual(got, [f"n{i}" for i in range(12)], "消费顺序与入队顺序重合了")

    def test_requeue_rerolls_key(self):
        self.q.enqueue("a", url_for(1))
        for i in range(2, 6):
            self.q.enqueue(f"n{i}", url_for(i))
        job = self.q.claim_next()
        before = self.q.get(job["note_id"])["shuffle_key"]
        self.q.requeue(job["note_id"], "软失败", 0)
        after = self.q.get(job["note_id"])["shuffle_key"]
        self.assertNotEqual(before, after, "回队该换一个键，否则很可能下一秒又被抽中")
        self.assertEqual(self.q.get(job["note_id"])["status"], "queued")

    def test_revive_rerolls_key(self):
        self.q.enqueue("dead1", url_for(1))
        self.q.fail("dead1", "失效", 1, dead=True)
        before = self.q.get("dead1")["shuffle_key"]
        self.assertEqual(self.q.revive(["dead1"]), 1)
        row = self.q.get("dead1")
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["attempts"], 0)
        self.assertNotEqual(before, row["shuffle_key"])

    def test_reopen_requeues_done_but_leaves_failed_alone(self):
        """补缺口只能重排 done，不能把 failed/dead 一起重打一遍。"""
        self.q.enqueue("d1", url_for(1))
        self.q.enqueue("f1", url_for(2))
        self.q.claim_next()
        self.q.finish("d1", 1)
        self.q.fail("f1", "失效", 1, dead=True)

        self.assertEqual(self.q.reopen(["d1", "f1"]), 1)
        self.assertEqual(self.q.get("d1")["status"], "queued")
        self.assertEqual(self.q.get("d1")["attempts"], 0)
        self.assertEqual(self.q.get("f1")["status"], "dead")
        self.assertEqual(self.q.done_ids(), [])

    def test_old_db_gets_keys_backfilled(self):
        """老库升级：存量行的键全是默认 0 的话，打乱只对新入库生效。"""
        db = self.tmp / "old.sqlite"
        conn = sqlite3.connect(str(db))
        conn.execute(
            """
            CREATE TABLE jobs (
                note_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL, capture_via TEXT NOT NULL DEFAULT 'xhr',
                hint TEXT NOT NULL DEFAULT '{}', comments TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )
            """
        )
        for i in range(6):
            conn.execute(
                "INSERT INTO jobs (note_id, source_url, status, created_at, updated_at)"
                " VALUES (?,?, 'queued', ?, ?)",
                (f"old{i}", url_for(i), f"2026-11-2{i}T10:00:00", f"2026-11-2{i}T10:00:00"),
            )
        conn.commit()
        conn.close()

        q = Queue(db)
        keys = [q.get(f"old{i}")["shuffle_key"] for i in range(6)]
        self.assertTrue(all(k > 0 for k in keys), "存量行必须补上随机键")
        self.assertEqual(len(set(keys)), 6)
        self.assertNotEqual(
            self._drain(6), [f"old{i}" for i in range(6)], "升级后存量仍按老顺序输出"
        )


class TestProcessingReclaim(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tmpdir())
        self.q = Queue(self.tmp / "queue.sqlite")

    def _processing(self, note_id: str, age_s: float) -> None:
        self.q.enqueue(note_id, url_for(1))
        job = self.q.claim_next()
        self.assertEqual(job["note_id"], note_id)
        with sqlite3.connect(str(self.q.db_path)) as c:
            c.execute(
                "UPDATE jobs SET claimed_at=?, attempts=2 WHERE note_id=?",
                (time.time() - age_s, note_id),
            )

    def test_reclaims_stale_processing_without_bumping_attempts(self):
        self._processing("stale", 1800)
        n = self.q.reclaim_stale(max_age_s=900)
        self.assertEqual(n, 1)
        row = self.q.get("stale")
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["attempts"], 2, "中断不是业务失败，attempts 不增")
        self.assertEqual(row["claimed_at"], 0)
        self.assertEqual(self.q.claim_next()["note_id"], "stale")

    def test_keeps_fresh_processing(self):
        self._processing("fresh", 60)
        self.assertEqual(self.q.reclaim_stale(max_age_s=900), 0)
        self.assertEqual(self.q.get("fresh")["status"], "processing")

    def test_reclaims_legacy_zero_claimed_at(self):
        self._processing("legacy", 0)
        with sqlite3.connect(str(self.q.db_path)) as c:
            c.execute("UPDATE jobs SET claimed_at=0 WHERE note_id='legacy'")
        self.assertEqual(self.q.reclaim_stale(max_age_s=900), 1)
        self.assertEqual(self.q.get("legacy")["status"], "queued")

    def test_injectable_now(self):
        self._processing("stale", 1800)
        # 注入 now 让判据可复现：把 now 设为认领时刻，反而不到阈值
        now = time.time() - 1200
        self.assertEqual(self.q.reclaim_stale(max_age_s=900, now=now), 0)

    def test_old_db_processing_is_reclaimed(self):
        """升级前的 processing 残留：claimed_at=0，新进程启动该直接回收。"""
        db = self.tmp / "old.sqlite"
        conn = sqlite3.connect(str(db))
        conn.execute(
            """CREATE TABLE jobs (
                note_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL, capture_via TEXT NOT NULL DEFAULT 'xhr',
                hint TEXT NOT NULL DEFAULT '{}', comments TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                shuffle_key REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"""
        )
        conn.execute(
            "INSERT INTO jobs (note_id, source_url, status, attempts, created_at, updated_at)"
            " VALUES ('oldstale', ?, 'processing', 3, '2026-11-20T10:00:00', '2026-11-20T10:00:00')",
            (url_for(1),),
        )
        conn.commit()
        conn.close()
        q = Queue(db)
        self.assertEqual(q.reclaim_stale(max_age_s=900), 1)
        self.assertEqual(q.get("oldstale")["status"], "queued")
        self.assertEqual(q.get("oldstale")["attempts"], 3)

    def test_worker_reclaims_on_startup(self):
        from service.worker import Pipeline, WorkerThread

        self._processing("stale", 1800)
        logs: list[str] = []
        pipe = Pipeline(self._config(), self.q, log=logs.append)
        w = WorkerThread(pipe, log=logs.append)
        # 先设停机信号，run() 开头仍会执行一次回收，然后循环立即退出
        w.stop()
        w.run()
        self.assertEqual(self.q.get("stale")["status"], "queued")
        self.assertTrue(any("回收" in line for line in logs), logs)

    def _config(self):
        from service.config import Config

        return Config(self.tmp).ensure()


if __name__ == "__main__":
    unittest.main()
