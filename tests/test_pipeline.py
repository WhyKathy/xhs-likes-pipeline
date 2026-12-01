"""pipeline 端到端测试：fixture HTML 驱动的全链路。

不联网、不登录。这正是"取数拆成浏览器旁听 + 后端解析"带来的好处：
后端所有逻辑都能离线验证，真实站点只在 M0' 验收时碰一次。
"""

from __future__ import annotations

import sys
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import tmpdir  # noqa: E402
from service import detail, downloader, ocr, pacing, store  # noqa: E402
from service.browser import BrowserFetch, _profile_lock  # noqa: E402
from service.config import Config  # noqa: E402
from service.queue import Queue  # noqa: E402
from service.worker import Pipeline, WorkerThread, session_stop_notice, token_of  # noqa: E402

class WorkerShutdownTest(unittest.TestCase):
    def test_worker_can_be_joined(self):
        pipeline = mock.Mock()
        pipeline.queue.reclaim_stale.return_value = 0
        started = threading.Event()
        pipeline.run_once.side_effect = started.set
        worker = WorkerThread(pipeline, poll_interval=0.1, log=lambda _: None)
        worker.start()
        try:
            self.assertTrue(started.wait(2))
        finally:
            worker.stop()
            worker.join(2)
        self.assertFalse(worker.is_alive())

    def test_busy_profile_leaves_jobs_queued_until_capture_closes(self):
        cfg = Config(Path(tmpdir())).ensure()
        q = Queue(cfg.queue_db)
        nid = "a" * 24
        q.enqueue(nid, f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=T")
        fetcher = BrowserFetch(cfg.data_dir / "browser-profile", lambda _: None)
        pipe = Pipeline(cfg, q, enable_llm=False, enable_ocr=False)
        blocked = threading.Event()
        closed = threading.Event()
        closing_threads = []
        session = fetcher.session

        @contextmanager
        def observe_session():
            with session() as available:
                if not available:
                    blocked.set()
                yield available

        def close():
            closing_threads.append(threading.current_thread().name)
            closed.set()

        worker = WorkerThread(pipe, poll_interval=0.01, log=lambda _: None, browser=fetcher)
        with mock.patch.object(fetcher, "session", observe_session), \
                mock.patch.object(fetcher, "close", side_effect=close), \
                mock.patch.object(pipe, "process", return_value={"status": "ok"}):
            try:
                with _profile_lock(fetcher.profile_dir) as available:
                    self.assertTrue(available)
                    worker.start()
                    self.assertTrue(blocked.wait(2))
                    self.assertEqual(q.get(nid)["status"], "queued")
                self.assertTrue(closed.wait(2))
                self.assertEqual(q.get(nid)["status"], "done")
            finally:
                if worker.ident is not None:
                    worker.stop()
                    worker.join(2)
        self.assertTrue(closing_threads)
        self.assertEqual(set(closing_threads), {worker.name})
        with _profile_lock(fetcher.profile_dir) as available:
            self.assertTrue(available)


FIX = Path(__file__).parent / "fixtures"
IMG_ID = "65f0a1c2d3e4f5a6b7c8d9e0"
VID_ID = "65f0b3e8a1b2c3d4e5f60718"


def url_for(note_id: str, token: str = "ABCdef123") -> str:
    return f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token={token}&xsec_source=pc_user"


def fake_download(url: str, dest_dir, index: int, timeout: float = 30.0) -> Path:
    """不真的下载：写一个占位文件，够验证落盘顺序与 media[] 就行。"""
    p = Path(dest_dir) / f"{index:02d}.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    return p


class PipeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir()
        self.cfg = Config(self.tmp).ensure()
        self.cfg.token = "t"
        self.queue = Queue(self.cfg.queue_db)
        self.pipe = Pipeline(
            self.cfg,
            self.queue,
            backoff=(0, 0, 0),
            enable_ocr=False,
            enable_llm=False,
            log=lambda m: None,
        )

    def fetch(self, html: str):
        return mock.patch.object(detail, "fetch_html", return_value=html)

    def download(self):
        return mock.patch.object(downloader, "download", side_effect=fake_download)


class TestImageNote(PipeCase):
    def run_ok(self):
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html), self.download():
            return self.pipe.process(IMG_ID, url_for(IMG_ID))

    def test_status_and_files(self):
        res = self.run_ok()
        self.assertEqual(res["status"], "ok")
        d = store.note_dir(self.cfg.raw_dir, IMG_ID)
        for name in ("meta.json", "raw_text.md", "detail.html.gz"):
            self.assertTrue((d / name).exists(), name)
        self.assertEqual(len(list((d / "images").glob("*.jpg"))), 3)

    def test_meta_content(self):
        self.run_ok()
        m = store.read_meta(self.cfg.raw_dir, IMG_ID)
        self.assertEqual(m["source_status"], "ok")
        self.assertEqual(m["note_type"], "image")
        self.assertEqual(m["like_count"], 12000)
        self.assertEqual(m["image_count"], 3)
        self.assertEqual(m["title"], "AI Agent 面试八股整理")
        self.assertEqual(m["review_status"], "pending")
        self.assertEqual(m["migrate_targets"], [])
        self.assertTrue(m["content_hash"].startswith("sha256:"))
        self.assertIn("ocr=none", m["pipeline_version"])

    def test_media_order_matches_files(self):
        self.run_ok()
        m = store.read_meta(self.cfg.raw_dir, IMG_ID)
        self.assertEqual([x["ocr_order"] for x in m["media"]], [1, 2, 3])
        self.assertEqual([x["file"] for x in m["media"]], ["images/01.jpg", "images/02.jpg", "images/03.jpg"])
        self.assertTrue(all(x["role"] == "image" for x in m["media"]))
        self.assertTrue(all(x["source_url"].startswith("https://") for x in m["media"]))

    def test_no_ocr_file_when_ocr_unavailable(self):
        # OCR 没装是环境问题，不该留一个空的 ocr_text.md
        self.run_ok()
        self.assertFalse((store.note_dir(self.cfg.raw_dir, IMG_ID) / "ocr_text.md").exists())

    def test_second_run_is_skipped(self):
        self.run_ok()
        with mock.patch.object(detail, "fetch_html") as f:
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "skipped")
        f.assert_not_called()  # 已存在就不该再请求，避免重复暴露风控特征

    def test_raw_text_title_first_line(self):
        self.run_ok()
        text = (store.note_dir(self.cfg.raw_dir, IMG_ID) / "raw_text.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# AI Agent 面试八股整理"))


class TestOcrAvailable(PipeCase):
    def test_ocr_text_and_order(self):
        self.pipe.ocr_ok = True
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        blocks = [("01.jpg", "第一张的文字"), ("02.jpg", "第二张的文字"), ("03.jpg", "第三张的文字")]
        # CI 的 ubuntu job 没有 OCR 后端（backend()=none），但这里 mock 了 run，
        # 语义上就是"OCR 可用"。同时固定 backend，让 pipeline_version 的断言
        # 在本地与 CI 都成立，不依赖机器装了什么。
        with self.fetch(html), self.download(), \
             mock.patch.object(ocr, "run", return_value=(blocks, "")), \
             mock.patch.object(ocr, "backend", return_value="vision"):
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "ok")
        text = (store.note_dir(self.cfg.raw_dir, IMG_ID) / "ocr_text.md").read_text(encoding="utf-8")
        self.assertIn("[1] 01.jpg", text)
        self.assertIn("第三张的文字", text)
        m = store.read_meta(self.cfg.raw_dir, IMG_ID)
        # 不写死后端：ocr 有 vision / paddle 两条路，取决于本机装了什么。
        # 要断言的是"用了 OCR 这件事被记下来了"，不是"用的是哪一个"。
        self.assertRegex(m["pipeline_version"], r"ocr=(vision|paddle)")

    def test_partial_ocr_failure_marks_partial(self):
        self.pipe.ocr_ok = True
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html), self.download(), mock.patch.object(
            ocr, "run", return_value=([("01.jpg", "")], "部分图片 OCR 失败: 03.jpg")
        ):
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "partial")
        self.assertIn("OCR", res["reason"])


class TestVideoNote(PipeCase):
    def test_video_only_cover_and_no_ocr(self):
        html = (FIX / "detail_video.html").read_text(encoding="utf-8")
        with self.fetch(html), self.download():
            res = self.pipe.process(VID_ID, url_for(VID_ID))
        self.assertEqual(res["status"], "ok")
        m = store.read_meta(self.cfg.raw_dir, VID_ID)
        self.assertEqual(m["note_type"], "video")
        self.assertEqual(m["image_count"], 1)
        self.assertEqual(m["media"][0]["role"], "cover")
        self.assertFalse((store.note_dir(self.cfg.raw_dir, VID_ID) / "ocr_text.md").exists())


class TestFailures(PipeCase):
    def test_missing_token_rejected_without_dir(self):
        res = self.pipe.process(IMG_ID, f"https://www.xiaohongshu.com/explore/{IMG_ID}")
        self.assertEqual(res["status"], "rejected")
        self.assertFalse(store.note_dir(self.cfg.raw_dir, IMG_ID).exists())

    def test_dead_page_invalid_but_keeps_placeholder(self):
        html = "<html><body>当前笔记暂时无法浏览，请打开小红书App扫码查看</body></html>"
        with self.fetch(html):
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "invalid")
        m = store.read_meta(self.cfg.raw_dir, IMG_ID)
        # 保留占位：让"赞过但打不开"这件事本身可见，且下次不再重复请求
        self.assertEqual(m["source_status"], "invalid")
        self.assertEqual(m["source_url"], url_for(IMG_ID))

    def test_http_error_non_retryable_no_retry(self):
        with mock.patch.object(
            detail, "fetch_html", side_effect=detail.DetailError("HTTP 404", retryable=False)
        ) as f:
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "invalid")
        self.assertEqual(f.call_count, 1)

    def test_retryable_error_is_retried(self):
        calls = {"n": 0}

        def flaky(url, timeout=20.0):
            calls["n"] += 1
            if calls["n"] < 3:
                raise detail.DetailError("HTTP 429", retryable=True)
            return (FIX / "detail_image.html").read_text(encoding="utf-8")

        with mock.patch.object(detail, "fetch_html", side_effect=flaky), self.download():
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(calls["n"], 3)

    def test_image_failures_mark_partial(self):
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html), mock.patch.object(
            downloader, "download_all", return_value=([], [(1, "u", "HTTP 403")])
        ):
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "partial")
        self.assertIn("图片", res["reason"])

    def test_id_mismatch_invalid(self):
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html):
            res = self.pipe.process(VID_ID, url_for(VID_ID))
        self.assertEqual(res["status"], "invalid")
        self.assertIn("不匹配", res["reason"])

    def test_note_unavailable_does_not_stop_session(self):
        """一条 token 过期不能把整轮采集判成风控。

        这是实测踩出来的：/404?...&error_code=300031 的落地页 URL 里带
        verifyMsg 参数，被抓成「要求验证」，于是队列第一条过期笔记就让
        整个会话停机，剩下的作业再也推不动。
        """
        boom = detail.NoteUnavailable("笔记不可浏览（error_code=300031，当前笔记暂时无法浏览）")
        with mock.patch.object(detail, "fetch_html", side_effect=boom):
            for _ in range(4):
                res = self.pipe.process(IMG_ID, url_for(IMG_ID))
                self.assertEqual(res["status"], "invalid")
                self.assertNotIn("详情抓取失败", res["reason"])

    def test_three_consecutive_fetch_failures_stop_session(self):
        """连续 3 篇读不到正文 → 停机：这已经是环境在变，不是单篇的事。"""
        boom = detail.DetailError("HTTP 500", retryable=False)
        ids = [IMG_ID, VID_ID, "n3"]
        for nid in ids:
            self.pipe.queue.enqueue(nid, url_for(nid))
        with mock.patch.object(detail, "fetch_html", side_effect=boom):
            for _ in ids[:-1]:
                self.assertTrue(self.pipe.run_once())
            with self.assertRaises(detail.SiteRestricted):
                self.pipe.run_once()
        self.assertEqual(self.pipe._soft_fails, 3)

    def test_unavailable_page_counts_as_dead_not_soft_fail(self):
        """连着几条 300031 不该累加 _soft_fails（累到 3 就误判环境变了）。"""
        boom = detail.NoteUnavailable("笔记不可浏览（error_code=300031）")
        with mock.patch.object(detail, "fetch_html", side_effect=boom):
            for i in range(4):
                self.pipe.queue.enqueue(IMG_ID, url_for(IMG_ID))
                try:
                    self.pipe.run_once()
                except detail.SiteRestricted as e:
                    self.fail(f"第 {i + 1} 条 300031 被误判成风控：{e}")
        self.assertEqual(self.pipe._soft_fails, 0)


class TestHumanFieldsPreserved(PipeCase):
    def test_recollect_keeps_human_decisions(self):
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html), self.download():
            self.pipe.process(IMG_ID, url_for(IMG_ID))

        # 模拟人工复核
        m = store.read_meta(self.cfg.raw_dir, IMG_ID)
        m["human_final_category"] = "AI Agent 面试"
        m["migrate_targets"] = ["面试题库/AI Agent面试题", "AI工程沉淀库"]
        m["review_status"] = "confirmed"
        m["need_further_process"] = False
        store.write_meta(self.cfg.raw_dir, IMG_ID, m)

        # 强制重采（删掉 meta 之外的判定不成立，这里直接调内部落盘路径）
        with self.fetch(html), self.download():
            (store.note_dir(self.cfg.raw_dir, IMG_ID) / "meta.json").unlink()
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "ok")

        m2 = store.read_meta(self.cfg.raw_dir, IMG_ID)
        # meta 被删后 old=None，人工字段无从恢复——这是预期：删文件等于放弃记录
        self.assertEqual(m2["human_final_category"], "")

    def test_merge_path_keeps_fields_when_meta_exists(self):
        # 不走 is_done 短路，直接验证 merge_preserving_human 在 pipeline 里被调用
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html), self.download():
            self.pipe.process(IMG_ID, url_for(IMG_ID))

        m = store.read_meta(self.cfg.raw_dir, IMG_ID)
        m["human_final_category"] = "AI Agent 面试"
        m["review_status"] = "confirmed"
        store.write_meta(self.cfg.raw_dir, IMG_ID, m)

        parsed = detail.parse_detail(html, IMG_ID)
        with self.download():
            self.pipe._persist(IMG_ID, url_for(IMG_ID), "xhr", parsed, html, None)

        m2 = store.read_meta(self.cfg.raw_dir, IMG_ID)
        self.assertEqual(m2["human_final_category"], "AI Agent 面试")
        self.assertEqual(m2["review_status"], "confirmed")


class TestComments(PipeCase):
    def test_stashed_comments_written_on_collect(self):
        # 评论先到、素材后到：worker 处理这篇时应该把暂存的一起写进去
        store.stash_comments(
            self.cfg.state_dir, IMG_ID, [{"text": "课代表总结：混合召回要调权重", "like_count": 88}]
        )
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html), self.download():
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "ok")

        text = (store.note_dir(self.cfg.raw_dir, IMG_ID) / "comments.md").read_text(encoding="utf-8")
        self.assertIn("课代表总结", text)
        m = store.read_meta(self.cfg.raw_dir, IMG_ID)
        self.assertEqual(m["comment_captured_count"], 1)
        # 取完即删，避免下次重复带入
        self.assertFalse(store.comments_stash_path(self.cfg.state_dir, IMG_ID).exists())

    def test_inline_comments_written(self):
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html), self.download():
            self.pipe.process(
                IMG_ID, url_for(IMG_ID), "xhr", [{"text": "作者补充一句", "is_author": True}]
            )
        text = (store.note_dir(self.cfg.raw_dir, IMG_ID) / "comments.md").read_text(encoding="utf-8")
        self.assertIn("作者补充一句", text)

    def test_missing_comments_does_not_mark_partial(self):
        # 评论拿不到是常态（要你自己滑到评论区），不能因此把状态打成 partial
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html), self.download():
            res = self.pipe.process(IMG_ID, url_for(IMG_ID))
        self.assertEqual(res["status"], "ok")
        self.assertFalse((store.note_dir(self.cfg.raw_dir, IMG_ID) / "comments.md").exists())

    def test_existing_comments_not_overwritten(self):
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.fetch(html), self.download():
            self.pipe.process(IMG_ID, url_for(IMG_ID), "xhr", [{"text": "第一轮的评论"}])

        parsed = detail.parse_detail(html, IMG_ID)
        with self.download():
            self.pipe._persist(IMG_ID, url_for(IMG_ID), "xhr", parsed, html, [{"text": "第二轮的评论"}])

        text = (store.note_dir(self.cfg.raw_dir, IMG_ID) / "comments.md").read_text(encoding="utf-8")
        # 重采不该用新评论覆盖旧文件：评论是逐次累积的补充信息，不是快照
        self.assertIn("第一轮的评论", text)


class TestTokenHelpers(unittest.TestCase):
    def test_token_of(self):
        self.assertEqual(token_of(url_for(IMG_ID, "T1")), "T1")
        self.assertEqual(token_of("https://x/explore/abc"), "")
        self.assertEqual(token_of("not a url"), "")


class TestMediaChannel(unittest.TestCase):
    def test_capability_tag_includes_media_channel(self):
        cfg = Config(tmpdir()).ensure()
        pipe = Pipeline(cfg, Queue(cfg.queue_db), enable_ocr=False, enable_llm=False)
        self.assertIn("media=browser", pipe.capability_tag("browser"))
        self.assertIn("media=direct", pipe.capability_tag("direct"))
        self.assertIn("media=mixed", pipe.capability_tag("mixed"))
        self.assertNotIn("media=", pipe.capability_tag(""))

    def test_403_fallback_channel_recorded_in_meta(self):
        def forbidden(url, dest_dir, index, timeout=30.0):
            raise downloader.DownloadError("HTTP 403")

        cfg = Config(tmpdir()).ensure()
        q = Queue(cfg.queue_db)
        pipe = Pipeline(
            cfg, q, enable_ocr=False, enable_llm=False, log=lambda m: None,
            media_fallback=lambda url: (b"\xff\xd8\xff\xe0browser", "image/jpeg"),
        )
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.self_fetch(html), mock.patch.object(downloader, "download", side_effect=forbidden), \
             mock.patch.object(downloader.time, "sleep"):
            res = pipe.process(IMG_ID, url_for(IMG_ID), "xhr")
        self.assertEqual(res["status"], "ok")
        meta = store.read_meta(cfg.raw_dir, IMG_ID)
        self.assertIn("media=browser", meta["pipeline_version"])

    def self_fetch(self, html: str):
        return mock.patch.object(detail, "fetch_html", return_value=html)

    def test_partial_degradation_still_tagged(self):
        """2 张图：1 张降级浏览器成功、1 张两路都失败 —— media 段不能消失。

        回归：原先用集合全等判定，{"browser","none"} 谁也不等于，media= 整段被
        丢掉，而这段的存在理由正是归因 403。
        """
        def forbidden(url, dest_dir, index, timeout=30.0):
            raise downloader.DownloadError("HTTP 403")

        calls = {"n": 0}

        def flaky_browser(url):
            calls["n"] += 1
            if calls["n"] == 1:
                raise downloader.DownloadError("浏览器也 403")
            return b"\xff\xd8\xff\xe0browser", "image/jpeg"

        cfg = Config(tmpdir()).ensure()
        pipe = Pipeline(
            cfg, Queue(cfg.queue_db), enable_ocr=False, enable_llm=False,
            log=lambda m: None, media_fallback=flaky_browser,
        )
        html = (FIX / "detail_image.html").read_text(encoding="utf-8")
        with self.self_fetch(html), mock.patch.object(downloader, "download", side_effect=forbidden), \
             mock.patch.object(downloader.time, "sleep"):
            res = pipe.process(IMG_ID, url_for(IMG_ID), "xhr")
        self.assertEqual(res["status"], "partial")
        meta = store.read_meta(cfg.raw_dir, IMG_ID)
        self.assertIn("media=browser", meta["pipeline_version"])


class TestSessionStopNotice(unittest.TestCase):
    def test_notice_has_all_four_parts(self):
        text = session_stop_notice(17, {"queued": 8, "processing": 1}, 25.4, 25)
        self.assertIn("完成 17 条", text)
        self.assertIn("剩余 9 条", text)
        self.assertIn("冷却 30 分钟", text)
        self.assertIn("python3 -m service serve", text)
        self.assertIn("25 分钟", text)

    def test_notice_zero_remaining(self):
        text = session_stop_notice(5, {"queued": 0, "processing": 0}, 25, 25)
        self.assertIn("剩余 0 条", text)

    def test_worker_logs_notice_on_budget(self):
        from service.worker import WorkerThread

        cfg = Config(tmpdir()).ensure()
        q = Queue(cfg.queue_db)
        logs: list[str] = []
        pipe = Pipeline(cfg, q, log=logs.append)
        # patch run_once 让它完成一条，patch pacing 让预算到点
        w = WorkerThread(pipe, log=logs.append)
        with mock.patch.object(pipe, "run_once", return_value=True), \
             mock.patch.object(pacing, "session_budget_minutes", return_value=25), \
             mock.patch.object(pacing, "elapsed_minutes", return_value=26):
            w.run()
        joined = "\n".join(logs)
        self.assertIn("会话到点", joined)
        self.assertIn("python3 -m service serve", joined)


if __name__ == "__main__":
    unittest.main()
