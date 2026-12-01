"""detail 层单测：全部离线，只喂 HTML。

这一层最容易在改版时静默出错（解析成功但字段全空），所以断言写得细。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service import detail  # noqa: E402

FIX = Path(__file__).parent / "fixtures"
IMG_NOTE = "65f0a1c2d3e4f5a6b7c8d9e0"
VID_NOTE = "65f0b3e8a1b2c3d4e5f60718"


def html_of(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


class TestExtractState(unittest.TestCase):
    def test_handles_bare_undefined(self):
        # 真实页面序列化结果里就有裸 undefined，直接 json.loads 会炸
        state = detail.extract_state(html_of("detail_image.html"))
        self.assertIn("note", state)

    def test_strips_trailing_semicolon(self):
        html = '<script>window.__INITIAL_STATE__={"a":1};</script>'
        self.assertEqual(detail.extract_state(html), {"a": 1})

    def test_takes_first_script_only(self):
        # 页面后面还有一段 __INITIAL_STATE__ 兜底赋值，不能被它覆盖
        state = detail.extract_state(html_of("detail_image.html"))
        self.assertIn("noteDetailMap", state["note"])

    def test_missing_state_raises(self):
        with self.assertRaises(detail.DetailError):
            detail.extract_state("<html><body>no state</body></html>")

    def test_broken_json_raises_not_returns_empty(self):
        with self.assertRaises(detail.DetailError):
            detail.extract_state("<script>window.__INITIAL_STATE__={oops</script>")

    def test_tolerates_empty_js_map_literal(self):
        """`new Map([])` 不能连累整页 state。

        真实踩坑（2026-11-28）：AiNoteDetailStore 里一个空的 new Map([]) 让
        31KB 的 state 整体 JSON 解析失败，而真正要的 note.noteDetailMap 就在
        同一段里、数据完好。报错指向 JSON 语法，完全看不出是它干的。
        """
        html = (
            "<script>window.__INITIAL_STATE__="
            '{"note":{"noteDetailMap":{"abc":{"note":{"noteId":"abc"}}}},'
            '"AiNoteDetailStore":{"noteDetailMap":new Map([])}};'
            "</script>"
        )
        state = detail.extract_state(html)
        self.assertIn("abc", state["note"]["noteDetailMap"])
        self.assertEqual(state["AiNoteDetailStore"]["noteDetailMap"], {})

    def test_tolerates_non_empty_js_map_literal(self):
        """带内容的 Map 也要能转成对象，且值不被改坏。"""
        html = (
            "<script>window.__INITIAL_STATE__="
            '{"m":new Map([["a",1],["b",{"c":2}]])}'
            "</script>"
        )
        self.assertEqual(detail.extract_state(html), {"m": {"a": 1, "b": {"c": 2}}})


class TestParseImageNote(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = detail.parse_detail(html_of("detail_image.html"), IMG_NOTE)

    def test_basic_fields(self):
        p = self.p
        self.assertEqual(p["note_id"], IMG_NOTE)
        self.assertEqual(p["note_type"], "image")
        self.assertEqual(p["title"], "AI Agent 面试八股整理")
        self.assertIn("状态机 vs 循环", p["desc"])
        self.assertEqual(p["author_nickname"], "Kathy")

    def test_counts_parse_chinese_units(self):
        # "1.2万" 必须解析成 12000，不是 1
        self.assertEqual(self.p["like_count"], 12000)
        self.assertEqual(self.p["collect_count"], 3456)
        self.assertEqual(self.p["comment_count"], 128)

    def test_images_all_three(self):
        # 第 3 张 urlDefault 为空，只能从 infoList 取，不能因此被丢
        self.assertEqual(len(self.p["images"]), 3)
        self.assertTrue(all(u.startswith("https://") for u in self.p["images"]))
        self.assertIn("1040g2t1img3", self.p["images"][2])

    def test_tags(self):
        self.assertEqual(self.p["tags"], ["AI Agent", "面试"])

    def test_publish_time_is_iso(self):
        self.assertRegex(self.p["publish_time"], r"^\d{4}-\d{2}-\d{2}T")


class TestParseVideoNote(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = detail.parse_detail(html_of("detail_video.html"), VID_NOTE)

    def test_type_video(self):
        self.assertEqual(self.p["note_type"], "video")

    def test_only_cover_kept(self):
        # 视频只留封面；留全部 imageList 会让 media[] 与 ocr 顺序失去意义
        self.assertEqual(len(self.p["images"]), 1)

    def test_video_url_recorded(self):
        self.assertIn(".mp4", self.p["video_url"])

    def test_desc_present(self):
        self.assertIn("向量召回", self.p["desc"])


class TestIdMismatch(unittest.TestCase):
    def test_rejects_other_note(self):
        # 把 A 的正文写进 B 的目录是最难发现的一类错误，必须硬失败
        with self.assertRaises(detail.DetailError) as cm:
            detail.parse_detail(html_of("detail_image.html"), "0123456789abcdef01234567")
        self.assertFalse(cm.exception.retryable)


class TestDeadPage(unittest.TestCase):
    def test_empty(self):
        self.assertTrue(detail.is_dead_page(""))

    def test_no_state(self):
        self.assertTrue(detail.is_dead_page("<html>当前笔记暂时无法浏览</html>"))

    def test_normal_page_ok(self):
        self.assertFalse(detail.is_dead_page(html_of("detail_image.html")))


class TestHelpers(unittest.TestCase):
    def test_num(self):
        cases = {
            "1234": 1234,
            "1.2万": 12000,
            "2亿": 200000000,
            "10+": 10,
            "": 0,
            "赞": 0,
            None: 0,
            88: 88,
            "1,234": 1234,
        }
        for raw, want in cases.items():
            self.assertEqual(detail._num(raw), want, f"{raw!r}")

    def test_title_falls_back_to_first_line_and_strips_topics(self):
        note = {"desc": "#话题# 真正的标题\n正文第二行"}
        self.assertEqual(detail.title_of(note, note["desc"]), "真正的标题")

    def test_build_url_encodes_token(self):
        u = detail.build_url("abc", "a+b/c=")
        self.assertIn("xsec_token=a%2Bb%2Fc%3D", u)

    def test_replace_state_overwrites_existing(self):
        html = '<script>window.__INITIAL_STATE__ = {"old": 1}</script><div>x</div>'
        out = detail.replace_state(html, '{"new": 2}')
        self.assertIn('{"new": 2}', out)
        self.assertNotIn('"old"', out)
        self.assertTrue(out.endswith("<div>x</div>"))

    def test_replace_state_prepends_when_absent(self):
        out = detail.replace_state("<div>y</div>", '{"new": 2}')
        self.assertEqual(
            out, '<script>window.__INITIAL_STATE__={"new": 2}</script><div>y</div>'
        )


if __name__ == "__main__":
    unittest.main()
