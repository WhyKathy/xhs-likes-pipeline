"""HTTP 接口测试：真起一个服务，真发请求。

重点验证三条：配对鉴权、幂等（AC-3）、per-item 状态语义
（脚本只对 created/skipped/queued 写 processed，rejected 必须能区分出来）。
"""

from __future__ import annotations

import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import tmpdir  # noqa: E402

from service.config import Config  # noqa: E402
from service.httpapi import create_server, serve_in_thread  # noqa: E402
from service.queue import Queue  # noqa: E402

IMG_ID = "65f0a1c2d3e4f5a6b7c8d9e0"
VID_ID = "65f0b3e8a1b2c3d4e5f60718"
TOKEN = "test-token-abcdefghijklmnop"


def item(note_id: str, token: str = "T1") -> dict:
    q = f"?xsec_token={token}&xsec_source=pc_user" if token else ""
    return {
        "note_id": note_id,
        "source_url": f"https://www.xiaohongshu.com/explore/{note_id}{q}",
        "capture_via": "xhr",
        "hint": {"title": "hint 不是权威数据"},
    }


class ApiCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir()
        self.cfg = Config(self.tmp).ensure()
        self.cfg.token = TOKEN
        self.queue = Queue(self.cfg.queue_db)
        self.httpd = create_server(self.cfg, self.queue, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        serve_in_thread(self.httpd)
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    # ---------------------------------------------------------- helpers

    def req(self, path: str, body: dict | None = None, token: str | None = TOKEN):
        url = self.base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        r = urllib.request.Request(url, data=data, method="POST" if data else "GET")
        if data:
            r.add_header("Content-Type", "application/json")
        if token:
            r.add_header("X-Pipe-Token", token)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            payload = e.read().decode("utf-8")
            return e.code, json.loads(payload) if payload else {}

    def ingest(self, items, batch="b1", token=TOKEN):
        return self.req("/v1/ingest", {"batch_id": batch, "captured_at": "2026-11-28T21:00:00+08:00", "items": items}, token)


class TestPing(ApiCase):
    def test_ping_needs_no_token(self):
        code, body = self.req("/ping", token=None)
        self.assertEqual(code, 200)
        self.assertEqual(body["app"], "xhs-likes-pipeline")
        self.assertNotIn("token", body)
        self.assertNotIn("data_dir", body)

    def test_unknown_path_404(self):
        code, _ = self.req("/nope")
        self.assertEqual(code, 404)

    def test_json_body_must_be_an_object(self):
        code, _ = self.req("/v1/ingest", [])
        self.assertEqual(code, 400)


class TestAuth(ApiCase):
    def test_ingest_without_token_401(self):
        code, body = self.ingest([item(IMG_ID)], token=None)
        self.assertEqual(code, 401)
        self.assertIn("token", body["error"])

    def test_ingest_with_wrong_token_401(self):
        code, _ = self.ingest([item(IMG_ID)], token="wrong")
        self.assertEqual(code, 401)

    def test_jobs_requires_token(self):
        code, _ = self.req(f"/v1/jobs?batch_id=b1", token=None)
        self.assertEqual(code, 401)


class TestIngestIdempotent(ApiCase):
    def test_three_posts_same_batch(self):
        # AC-3：同一 batch_id 连投 3 次 → created / skipped / skipped
        items = [item(IMG_ID)]
        s1 = self.ingest(items)[1]["results"][0]["status"]
        s2 = self.ingest(items)[1]["results"][0]["status"]
        s3 = self.ingest(items)[1]["results"][0]["status"]
        self.assertEqual([s1, s2, s3], ["created", "skipped", "skipped"])
        self.assertEqual(self.queue.stats()["total"], 1)

    def test_returns_202(self):
        code, body = self.ingest([item(IMG_ID)])
        self.assertEqual(code, 202)
        self.assertEqual(body["batch_id"], "b1")

    def test_batch_of_many(self):
        items = [item(f"{i:024x}") for i in range(1, 21)]
        body = self.ingest(items)[1]
        self.assertEqual(len(body["results"]), 20)
        self.assertTrue(all(r["status"] == "created" for r in body["results"]))

    def test_rerecord_after_failure_requeues(self):
        self.ingest([item(IMG_ID)])
        job = self.queue.get(IMG_ID)
        self.queue.fail(IMG_ID, "HTTP 500", 1, dead=True)
        st = self.ingest([item(IMG_ID)])[1]["results"][0]["status"]
        self.assertEqual(st, "queued")


class TestPerItemStatus(ApiCase):
    def test_missing_token_url_rejected(self):
        body = self.ingest([item(IMG_ID, token="")])[1]
        r = body["results"][0]
        self.assertEqual(r["status"], "rejected")
        self.assertIn("xsec_token", r["reason"])
        # 不入队：这类条目要留在脚本侧待补采
        self.assertEqual(self.queue.stats()["total"], 0)

    def test_bad_note_id_rejected(self):
        bad = item("../etc/passwd")
        body = self.ingest([bad])[1]
        self.assertEqual(body["results"][0]["status"], "rejected")

    def test_mixed_batch_isolated(self):
        items = [item(IMG_ID), {"note_id": "zzz", "source_url": "x"}, item(VID_ID, token="")]
        results = self.ingest(items)[1]["results"]
        self.assertEqual([r["status"] for r in results], ["created", "rejected", "rejected"])

    def test_existing_dir_skipped(self):
        from service import store

        d = store.note_dir(self.cfg.raw_dir, IMG_ID)
        d.mkdir(parents=True)
        (d / "meta.json").write_text(
            json.dumps({"note_id": IMG_ID, "source_status": "ok"}), encoding="utf-8"
        )
        r = self.ingest([item(IMG_ID)])[1]["results"][0]
        self.assertEqual(r["status"], "skipped")


class TestJobsAndRevive(ApiCase):
    def test_jobs_by_batch(self):
        self.ingest([item(IMG_ID), item(VID_ID)], batch="bX")
        body = self.req("/v1/jobs?batch_id=bX")[1]
        self.assertEqual({i["note_id"] for i in body["items"]}, {IMG_ID, VID_ID})

    def test_jobs_without_batch_returns_stats(self):
        self.ingest([item(IMG_ID)])
        body = self.req("/v1/jobs")[1]
        self.assertEqual(body["stats"]["queued"], 1)

    def test_revive(self):
        self.ingest([item(IMG_ID)])
        self.queue.fail(IMG_ID, "boom", 1, dead=True)
        n = self.req("/v1/revive", {"note_ids": [IMG_ID]})[1]["revived"]
        self.assertEqual(n, 1)
        self.assertEqual(self.queue.get(IMG_ID)["status"], "queued")

    def test_dead_list(self):
        self.ingest([item(IMG_ID)])
        self.queue.fail(IMG_ID, "404", 1, dead=True)
        items = self.req("/v1/dead")[1]["items"]
        self.assertEqual(items[0]["note_id"], IMG_ID)


class TestComments(ApiCase):
    def _mk_note(self, note_id=IMG_ID):
        from service import store

        d = store.note_dir(self.cfg.raw_dir, note_id)
        d.mkdir(parents=True)
        store.write_meta(self.cfg.raw_dir, note_id, store.new_meta(note_id, "https://x?xsec_token=t"))

    def test_stashed_when_note_not_collected_yet(self):
        # 评论可能比素材先到（用户先点开笔记滑了评论区）
        code, body = self.req(
            "/v1/comments",
            {"note_id": IMG_ID, "comments": [{"text": "课代表总结在这里", "like_count": 30}]},
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["mode"], "stashed")
        from service import store

        self.assertTrue(store.comments_stash_path(self.cfg.state_dir, IMG_ID).exists())

    def test_written_when_note_exists(self):
        self._mk_note()
        code, body = self.req(
            "/v1/comments",
            {"note_id": IMG_ID, "comments": [{"text": "作者补充", "is_author": True}]},
        )
        self.assertEqual(body["mode"], "written")
        self.assertEqual(body["saved"], 1)

        from service import store

        text = (store.note_dir(self.cfg.raw_dir, IMG_ID) / "comments.md").read_text(encoding="utf-8")
        self.assertIn("作者补充", text)
        self.assertIn("（作者）", text)
        self.assertEqual(store.read_meta(self.cfg.raw_dir, IMG_ID)["comment_captured_count"], 1)

    def test_empty_text_ignored(self):
        code, body = self.req("/v1/comments", {"note_id": IMG_ID, "comments": [{"text": "   "}]})
        self.assertEqual(body["saved"], 0)
        self.assertEqual(body["mode"], "ignored")

    def test_bad_note_id_400(self):
        code, _ = self.req("/v1/comments", {"note_id": "../x", "comments": []})
        self.assertEqual(code, 400)

    def test_auth_required(self):
        code, _ = self.req("/v1/comments", {"note_id": IMG_ID, "comments": []}, token=None)
        self.assertEqual(code, 401)

    def test_caps_at_20(self):
        self._mk_note()
        many = [{"text": f"评论 {i}"} for i in range(40)]
        code, body = self.req("/v1/comments", {"note_id": IMG_ID, "comments": many})
        self.assertEqual(body["saved"], 20)


class TestBadRequests(ApiCase):
    def test_not_json(self):
        r = urllib.request.Request(self.base + "/v1/ingest", data=b"{oops", method="POST")
        r.add_header("X-Pipe-Token", TOKEN)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(r, timeout=5)
        self.assertEqual(cm.exception.code, 400)

    def test_items_not_array(self):
        code, body = self.req("/v1/ingest", {"batch_id": "b", "items": "nope"})
        self.assertEqual(code, 400)

    def test_batch_too_large(self):
        items = [item(f"{i:024x}") for i in range(301)]
        code, body = self.ingest(items)
        self.assertEqual(code, 400)
        self.assertIn("300", body["error"])

    def test_empty_body(self):
        r = urllib.request.Request(self.base + "/v1/ingest", data=b"", method="POST")
        r.add_header("X-Pipe-Token", TOKEN)
        r.add_header("Content-Length", "0")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(r, timeout=5)
        self.assertEqual(cm.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
