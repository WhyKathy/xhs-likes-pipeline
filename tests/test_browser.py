"""浏览器采集层的纯函数测试：响应挖掘。

真跑浏览器不现实（要扫码登录），但挖掘逻辑是纯函数，可以完全离线验证——
而它恰恰是最容易出错、且错了最难发现的一环：少挖一个字段，表现是
"采集条数偏少"，不会报错。
"""

from __future__ import annotations

import unittest

from service.browser import harvest, source_url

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


if __name__ == "__main__":
    unittest.main()
