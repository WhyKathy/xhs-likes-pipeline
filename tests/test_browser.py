"""浏览器采集层的纯函数测试：响应挖掘。

真跑浏览器不现实（要扫码登录），但挖掘逻辑是纯函数，可以完全离线验证——
而它恰恰是最容易出错、且错了最难发现的一环：少挖一个字段，表现是
"采集条数偏少"，不会报错。
"""

from __future__ import annotations

import unittest

from service.browser import classify_guard, harvest, source_url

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


class TestSourceUrl(unittest.TestCase):
    def test_has_token_and_source(self):
        u = source_url(IMG_ID, "A B")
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
        u = source_url(IMG_ID, "TOK")
        self.assertEqual(classify_guard(u)[0], "ok")


if __name__ == "__main__":
    unittest.main()
