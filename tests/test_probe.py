"""探针的离线测试：链接解析 + 五种诊断结论。

探针本身要联网，但它的判断逻辑是纯函数，这里全部离线跑。
意义在于：等真链接进来时，出错的是"站点变了"还是"我们判断错了"，能一眼分开。
"""

from __future__ import annotations

import unittest
from pathlib import Path

from service import detail

IMG_ID = "65f0a1c2d3e4f5a6b7c8d9e0"
FIXTURES = Path(__file__).parent / "fixtures"


class TestSplitUrl(unittest.TestCase):
    def test_explore_with_token(self):
        url = f"https://www.xiaohongshu.com/explore/{IMG_ID}?xsec_token=ABCdef123&xsec_source=pc_user"
        self.assertEqual(detail.split_url(url), (IMG_ID, "ABCdef123", "pc_user"))

    def test_discovery_item(self):
        url = f"https://www.xiaohongshu.com/discovery/item/{IMG_ID}?xsec_token=T1&xsec_source=pc_feed"
        self.assertEqual(detail.split_url(url), (IMG_ID, "T1", "pc_feed"))

    def test_share_text(self):
        """APP 复制链接给的是整段文案，链接夹在中间，还带中文标点。"""
        text = (
            "Kathy 发布了一篇小红书笔记，快来看吧！ 😆 AbCdEf 😆 "
            f"http://xhslink.com/a/xyz，复制本条信息，打开【小红书】App查看精彩内容！"
        )
        # xhslink 短链要跳一次才知道 note_id，不该瞎猜，也不该只回一句"找不到"
        with self.assertRaises(ValueError) as cm:
            detail.split_url(text)
        self.assertIn("短链", str(cm.exception))

    def test_share_text_with_real_url(self):
        text = f"看看这个 http://xhslink.com/a/xyz，{detail.build_url(IMG_ID, 'TOK', 'pc_user')} 复制打开"
        note_id, token, source = detail.split_url(text)
        self.assertEqual((note_id, token, source), (IMG_ID, "TOK", "pc_user"))

    def test_missing_token_returns_empty(self):
        """缺 token 不算解析错误——探针要能诊断"缺 token"这件事本身。"""
        note_id, token, _ = detail.split_url(f"https://www.xiaohongshu.com/explore/{IMG_ID}")
        self.assertEqual(note_id, IMG_ID)
        self.assertEqual(token, "")

    def test_bare_id(self):
        self.assertEqual(detail.split_url(IMG_ID)[0], IMG_ID)

    def test_no_id_raises(self):
        with self.assertRaises(ValueError):
            detail.split_url("https://www.xiaohongshu.com/user/profile/abc")


class TestDiagnose(unittest.TestCase):
    def test_ok(self):
        html = (FIXTURES / "detail_image.html").read_text(encoding="utf-8")
        r = detail.diagnose(html, IMG_ID)
        self.assertEqual(r["verdict"], "ok")
        self.assertIsNotNone(r["parsed"])
        self.assertGreater(len(r["parsed"]["desc"]), 10)
        self.assertGreaterEqual(len(r["parsed"]["images"]), 3)

    def test_video(self):
        html = (FIXTURES / "detail_video.html").read_text(encoding="utf-8")
        r = detail.diagnose(html, "65f0b3e8a1b2c3d4e5f60718")
        self.assertEqual(r["verdict"], "ok")
        self.assertEqual(r["parsed"]["note_type"], "video")

    def test_unavailable(self):
        html = "<html><body><div>当前笔记暂时无法浏览</div></body></html>"
        r = detail.diagnose(html, IMG_ID)
        self.assertEqual(r["verdict"], "unavailable")

    def test_login_required(self):
        """拿不到正文 + 有登录墙特征 → 判 login_required，不能判成笔记失效。"""
        html = '<html><body><div class="login">扫码登录后查看</div></body></html>'
        r = detail.diagnose(html, IMG_ID)
        self.assertEqual(r["verdict"], "login_required")
        self.assertIn("扫码登录", r["detail"])

    def test_dead_marker_wins_over_login(self):
        """失效文案比登录墙更具体，同时出现时以失效为准。"""
        html = "<html><body>笔记不存在<script></script>扫码登录</body></html>"
        self.assertEqual(detail.diagnose(html, IMG_ID)["verdict"], "unavailable")

    def test_no_state(self):
        html = "<html><body><div>换个网络试试</div></body></html>"
        self.assertEqual(detail.diagnose(html, IMG_ID)["verdict"], "no_state")

    def test_parse_failed(self):
        html = "<html><script>window.__INITIAL_STATE__={\"note\":{}};</script></html>"
        r = detail.diagnose(html, IMG_ID)
        self.assertEqual(r["verdict"], "parse_failed")

    def test_empty(self):
        self.assertEqual(detail.diagnose("", IMG_ID)["verdict"], "empty")

    def test_login_marker_on_good_page_is_not_failure(self):
        """正常页面顶栏也有"登录"字样。解析成功就不该被登录墙特征带偏。"""
        html = (FIXTURES / "detail_image.html").read_text(encoding="utf-8")
        html = html.replace("</body>", '<div class="top">扫码登录</div></body>')
        self.assertEqual(detail.diagnose(html, IMG_ID)["verdict"], "ok")


if __name__ == "__main__":
    unittest.main()
