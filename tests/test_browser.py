"""浏览器采集层的纯函数测试：响应挖掘。

真跑浏览器不现实（要扫码登录），但挖掘逻辑是纯函数，可以完全离线验证——
而它恰恰是最容易出错、且错了最难发现的一环：少挖一个字段，表现是
"采集条数偏少"，不会报错。
"""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service import browser as browser_mod  # noqa: E402
from service.browser import BrowserFetch, classify_guard  # noqa: E402
from service.capture import Capturer, IngestClient, harvest
from service.detail import build_url  # noqa: E402
from service.config import Config  # noqa: E402
from tests import tmpdir  # noqa: E402

IMG_ID = "65f0a1c2d3e4f5a6b7c8d9e0"


class TestHarvest(unittest.TestCase):
    def test_flat(self):
        data = {"data": {"notes": [{"note_id": IMG_ID, "xsec_token": "TOK1"}]}}
        self.assertEqual(harvest(data), {IMG_ID: "TOK1"})

    def test_nested_deep(self):
        data = {"a": {"b": {"c": {"d": [{"noteCard": {"noteId": IMG_ID, "xsecToken": "TOK2"}}]}}}}
        self.assertEqual(harvest(data), {IMG_ID: "TOK2"})

    def test_id_without_token_ignored(self):
        """只有 id 没有 token 的层级不能算命中，否则会把裸 id 送进队列被拒。"""
        self.assertEqual(harvest({"notes": [{"note_id": IMG_ID}]}), {})

    def test_non_hex_id_ignored(self):
        self.assertEqual(harvest({"note_id": "not-a-hex-id", "xsec_token": "T"}), {})

    def test_dedup_keeps_one(self):
        data = {"list": [{"note_id": IMG_ID, "xsec_token": "OLD"}, {"note_id": IMG_ID, "xsec_token": "NEW"}]}
        got = harvest(data)
        self.assertEqual(len(got), 1)
        self.assertIn(got[IMG_ID], ("OLD", "NEW"))

    def test_array_root(self):
        self.assertEqual(harvest([{"note_id": IMG_ID, "xsec_token": "T"}]), {IMG_ID: "T"})

    def test_cycle_safe(self):
        """接口响应偶尔有自引用，递归实现会爆栈。"""
        d: dict = {"note_id": IMG_ID, "xsec_token": "T"}
        d["self"] = d
        self.assertEqual(harvest(d), {IMG_ID: "T"})

    def test_empty(self):
        self.assertEqual(harvest({}), {})
        self.assertEqual(harvest([]), {})


class TestCaptureDelivery(unittest.TestCase):
    def test_capture_only_opens_chrome_once_the_profile_is_free(self):
        capture = Capturer(Config(Path(tmpdir())), lambda _: None)
        with mock.patch.object(IngestClient, "discover", return_value=True), \
                mock.patch.object(capture, "_run_browser", return_value=0) as run_browser:
            self.assertEqual(capture.run(), 0)
            with browser_mod.profile_lock(capture.profile_dir) as available:
                self.assertTrue(available)
                self.assertEqual(capture.run(), 1)
                run_browser.assert_called_once()
            self.assertEqual(capture.run(), 0)
            self.assertEqual(run_browser.call_count, 2)

    def test_account_notice_stops_capture_before_scroll_or_ingest(self):
        capture = Capturer(Config(Path(tmpdir())), lambda _: None, max_rounds=1)
        page = mock.Mock()
        page.is_closed.return_value = False
        page.url = "https://www.xiaohongshu.com/explore"
        page.evaluate.return_value = "账号异常提醒"
        cdp = mock.Mock()
        with self.assertRaises(browser_mod.detail.SiteRestricted):
            capture._scroll_loop(page, cdp)
        page.mouse.wheel.assert_not_called()
        cdp.send.assert_not_called()

    def test_429_from_likes_endpoint_stops_before_scroll_or_ingest(self):
        capture = Capturer(Config(Path(tmpdir())), lambda _: None, max_rounds=1)
        capture.client = mock.Mock()
        capture._on_response({
            "type": "XHR",
            "response": {
                "url": "https://edith.xiaohongshu.com/api/sns/web/v1/note/like/page",
                "status": 429,
            },
        })
        page = mock.Mock()
        page.is_closed.return_value = False
        cdp = mock.Mock()
        with self.assertRaisesRegex(browser_mod.detail.SiteRestricted, "429"):
            capture._scroll_loop(page, cdp)
        with self.assertRaisesRegex(browser_mod.detail.SiteRestricted, "429"):
            capture._drain(cdp)
        page.mouse.wheel.assert_not_called()
        capture.client.send.assert_not_called()

    def test_only_likes_are_retried_until_acknowledged(self):
        cfg = Config(Path(tmpdir()))
        capture = Capturer(cfg, lambda _: None, max_rounds=0)
        capture.client = mock.Mock()
        capture.client.send.side_effect = [
            {"error": "temporary failure"},
            {"results": [{"note_id": IMG_ID, "status": "queued"}]},
        ]
        cdp = mock.Mock()
        cdp.send.return_value = {"body": json.dumps({"noteId": IMG_ID, "xsecToken": "fixture"})}
        for rid, path in (("unrelated", "/api/sns/web/v1/homefeed"),
                          ("liked", "/api/sns/web/v1/note/like/page")):
            capture._on_response({
                "type": "XHR", "requestId": rid,
                "response": {"url": "https://edith.xiaohongshu.com" + path},
            })

        self.assertEqual(capture._drain(cdp), 1)
        cdp.send.assert_called_once_with("Network.getResponseBody", {"requestId": "liked"})
        self.assertEqual(capture.seen, set())
        self.assertEqual(capture._scroll_loop(None, cdp), 1)
        self.assertEqual(capture._drain(cdp), 0)
        self.assertEqual(capture.seen, {IMG_ID})
        self.assertEqual(capture.new_count, 1)
        self.assertEqual(capture._scroll_loop(None, cdp), 0)


class TestSourceUrl(unittest.TestCase):
    def test_has_token_and_source(self):
        u = build_url(IMG_ID, "A B")
        self.assertIn(f"/explore/{IMG_ID}", u)
        self.assertIn("xsec_token=A%20B", u)  # token 里可能有 + / =，必须编码
        self.assertIn("xsec_source=pc_user", u)


# 这条 URL 是从真实日志里抄下来的。它把「笔记不可浏览」伪装成了「要求验证」：
# 路径是 /404，查询串里带 verifymsg（错误页的常驻参数，不是验证页的标记）。
_BAD_NOTE_URL = (
    "https://www.xiaohongshu.com/404?source=/404/sec_mKKqpStJ"
    "&redirectPath=https%3A%2F%2Fwww.xiaohongshu.com%2Fexplore%2F6589938b000000001500210d"
    "&error_code=300031&error_msg=%E5%BD%93%E5%89%8D%E7%AC%94%E8%AE%B0%E6%9A%82%E6%97%B6"
    "%E6%97%A0%E6%B3%95%E6%B5%8F%E8%A7%88&uuid=abc&verifyMsg="
)


class TestClassifyGuard(unittest.TestCase):
    """判据写错的代价是整轮停机，不是少一条数据，所以逐条钉住。"""

    def test_300031_is_unavailable_not_restricted(self):
        verdict, why = classify_guard(_BAD_NOTE_URL)
        self.assertEqual(verdict, "unavailable")
        self.assertIn("300031", why)

    def test_verify_msg_param_alone_does_not_trigger(self):
        # 只有查询串里的 verifyMsg，正文也没有验证字样：不是风控
        self.assertNotEqual(classify_guard(_BAD_NOTE_URL)[0], "restricted")

    def test_plain_404_is_unavailable(self):
        self.assertEqual(classify_guard("https://www.xiaohongshu.com/404")[0], "unavailable")

    def test_verify_path_is_restricted(self):
        self.assertEqual(
            classify_guard("https://www.xiaohongshu.com/website-login/verify?a=1")[0], "restricted"
        )

    def test_body_mark_is_restricted(self):
        verdict, why = classify_guard(
            "https://www.xiaohongshu.com/explore/" + IMG_ID, hit="拖动滑块"
        )
        self.assertEqual(verdict, "restricted")
        self.assertIn("拖动滑块", why)

    def test_normal_note_page_is_ok(self):
        u = build_url(IMG_ID, "TOK")
        self.assertEqual(classify_guard(u)[0], "ok")


class TestFetchImage(unittest.TestCase):
    def _fetcher(self, result: dict) -> BrowserFetch:
        fetcher = BrowserFetch(Path("/tmp/nonexistent-profile"), lambda m: None)
        page = mock.Mock()
        page.evaluate.return_value = result
        fetcher._ctx = mock.Mock()
        fetcher._page = page
        return fetcher

    def test_decodes_base64_from_page_fetch(self):
        raw = b"\xff\xd8\xff\xe0fakejpeg"
        fetcher = self._fetcher({
            "status": 200,
            "ct": "image/jpeg",
            "b64": base64.b64encode(raw).decode(),
        })
        data, ctype = fetcher.fetch_image("https://cdn.example/a")
        self.assertEqual(data, raw)
        self.assertEqual(ctype, "image/jpeg")
        args = fetcher._page.evaluate.call_args.args
        self.assertEqual(args[1], "https://cdn.example/a")
        self.assertIn("fetch", args[0])

    def test_non_200_raises(self):
        fetcher = self._fetcher({"status": 403, "ct": "", "b64": ""})
        with self.assertRaises(RuntimeError) as e:
            fetcher.fetch_image("https://cdn.example/a")
        self.assertIn("403", str(e.exception))


class TestBrowserOpenRetry(unittest.TestCase):
    """capture 还没关窗时 worker 抢启浏览器：第一次撞锁，第二次要能起来。"""

    def test_retries_when_profile_is_locked(self):
        calls = []

        class FakePage:
            def goto(self, *a, **kw):
                pass

            def wait_for_timeout(self, *a, **kw):
                pass

        class FakeCtx:
            pages = [FakePage()]

            def close(self):
                pass

        class FakeChromium:
            def launch_persistent_context(self, *a, **kw):
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("正在现有的浏览器会话中打开")
                return FakeCtx()

        class FakePW:
            chromium = FakeChromium()

            def stop(self):
                pass

        def fake_sync_playwright():
            return mock.Mock(start=lambda: FakePW())

        with mock.patch.object(browser_mod.time, "sleep"), \
                mock.patch.object(browser_mod, "wait_for_login", return_value="u" * 24), \
                mock.patch("playwright.sync_api.sync_playwright", fake_sync_playwright):
            fetcher = BrowserFetch(Path(tmpdir()) / "profile", lambda m: None, headless=True)
            fetcher.open()

        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(fetcher._ctx)


if __name__ == "__main__":
    unittest.main()
