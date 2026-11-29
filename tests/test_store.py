"""store 层单测：契约校验与原子写。

重点是"不合法就拒绝"，因为一旦不合法字段落盘，二期做 frontmatter 映射时
错误会延后到很久以后才暴露，而且已经写进了几百篇里。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service import store  # noqa: E402


class TestTargetValidation(unittest.TestCase):
    def test_accepts_legal(self):
        for t in ("AI工程沉淀库", "面试题库/AI Agent面试题", "A/B/C", "金铲铲阵容研究"):
            self.assertEqual(store.validate_target(t), t)

    def test_rejects_illegal(self):
        bad = [
            "",                      # 空串（不迁移应传空数组，不是空串）
            "/abs/path",             # 绝对路径
            "trailing/",             # 结尾斜杠
            "~/notes",               # 家目录
            "../escape",             # 穿越
            "a/../b",                # 中间穿越
            "C:/xx",                 # 盘符
            "http://x.com",          # 协议头
            "a//b",                  # 空段
            "a/b/c/d",               # 超过 3 层
            "a:b",                   # 非法字符
            " lead",                 # 首部空格
        ]
        for t in bad:
            with self.assertRaises(store.ValidationError, msg=f"应拒绝: {t!r}"):
                store.validate_target(t)

    def test_group_rejects_whole_batch(self):
        # 任一项不合法 → 整体拒绝，不做静默丢弃
        with self.assertRaises(store.ValidationError):
            store.validate_targets(["合法目录", "../坏路径"])

    def test_group_dedupes_in_order(self):
        got = store.validate_targets(["B", "A", "B"])
        self.assertEqual(got, ["B", "A"])

    def test_empty_means_no_migration(self):
        self.assertEqual(store.validate_targets([]), [])
        self.assertEqual(store.validate_targets(None), [])


class TestAtomicWrite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp)

    def test_write_and_read(self):
        p = self.root / "a" / "b.txt"
        store.atomic_write_text(p, "你好")
        self.assertEqual(p.read_text(encoding="utf-8"), "你好")

    def test_no_tmp_left_behind(self):
        p = self.root / "x.txt"
        store.atomic_write_text(p, "1")
        store.atomic_write_text(p, "2")  # 覆盖
        self.assertEqual([f.name for f in self.root.iterdir()], ["x.txt"])

    def test_broken_meta_is_not_treated_as_done(self):
        note_id = "65f0a1c2d3e4f5a6b7c8d9e0"
        d = store.note_dir(self.root, note_id)
        d.mkdir(parents=True)
        (d / "meta.json").write_text("{ 半个文件", encoding="utf-8")
        # 坏 meta 必须当"没采过"，否则这篇永远补不回来
        self.assertFalse(store.is_done(self.root, note_id))


class TestMeta(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp)

    def test_schema_version_and_key_order(self):
        m = store.new_meta("65f0a1c2d3e4f5a6b7c8d9e0", "https://x", "xhr", "0.1.0")
        self.assertEqual(m["schema_version"], 3)
        keys = list(m.keys())
        self.assertEqual(keys[0], "schema_version")
        self.assertEqual(keys[1], "note_id")
        self.assertLess(keys.index("source_status"), keys.index("media"))

    def test_roundtrip(self):
        note_id = "65f0a1c2d3e4f5a6b7c8d9e0"
        m = store.new_meta(note_id, "https://x")
        m["source_status"] = "ok"
        store.write_meta(self.root, note_id, m)
        got = store.read_meta(self.root, note_id)
        self.assertEqual(got["note_id"], note_id)
        self.assertTrue(store.is_done(self.root, note_id))

    def test_invalid_meta_is_not_done(self):
        """抓取失败留下的占位 meta 不能算完成。

        这是真实踩过的坑：通道坏掉时 774 条全写成 invalid 占位，修好重跑后
        `is_done` 因为"meta 存在"直接跳过，0.0 秒集体"完成"，库里一片空。
        """
        note_id = "65f0a1c2d3e4f5a6b7c8d9e1"
        m = store.new_meta(note_id, "https://x")
        m["source_status"] = "invalid"
        store.write_meta(self.root, note_id, m)
        self.assertFalse(store.is_done(self.root, note_id))

    def test_pending_meta_is_not_done(self):
        note_id = "65f0a1c2d3e4f5a6b7c8d9e2"
        m = store.new_meta(note_id, "https://x")
        store.write_meta(self.root, note_id, m)
        self.assertFalse(store.is_done(self.root, note_id))

    def test_partial_video_without_cover_is_not_done(self):
        """视频笔记的 image_count 是封面数（恒 1），封面没下到也算缺数据。

        早先这条判据只对图文成立，于是 403 窗口期采的 27 条视频（0 媒体）
        被当成完成永久固化——报表上是 partial，磁盘上是空的。
        """
        note_id = "65f0a1c2d3e4f5a6b7c8d9e3"
        m = store.new_meta(note_id, "https://x")
        m.update({"source_status": "partial", "note_type": "video", "image_count": 1, "media": []})
        store.write_meta(self.root, note_id, m)
        self.assertFalse(store.is_done(self.root, note_id))

    def test_partial_video_with_cover_is_done(self):
        note_id = "65f0a1c2d3e4f5a6b7c8d9e4"
        m = store.new_meta(note_id, "https://x")
        m.update(
            {
                "source_status": "partial",
                "note_type": "video",
                "image_count": 1,
                "media": [{"file": "images/01.webp", "role": "cover"}],
            }
        )
        store.write_meta(self.root, note_id, m)
        self.assertTrue(store.is_done(self.root, note_id))

    def test_human_fields_survive_recollect(self):
        # 重采必须保住人的判断，否则"可以随时重跑"这个前提就不成立
        old = {
            "human_final_category": "AI Agent 面试",
            "migrate_targets": ["面试题库/AI Agent面试题"],
            "review_status": "confirmed",
            "need_further_process": False,
            "title": "旧标题",
        }
        fresh = store.new_meta("65f0a1c2d3e4f5a6b7c8d9e0", "https://x")
        merged = store.merge_preserving_human(old, fresh)
        self.assertEqual(merged["human_final_category"], "AI Agent 面试")
        self.assertEqual(merged["migrate_targets"], ["面试题库/AI Agent面试题"])
        self.assertEqual(merged["review_status"], "confirmed")
        self.assertFalse(merged["need_further_process"])
        self.assertEqual(merged["title"], "")  # 非人工字段应取新值


class TestRawAndOcr(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp)
        self.nid = "65f0a1c2d3e4f5a6b7c8d9e0"

    def test_raw_text_has_title_first_line(self):
        store.write_raw_text(self.root, self.nid, "标题", "正文第一段")
        text = (store.note_dir(self.root, self.nid) / "raw_text.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 标题\n\n正文第一段"))

    def test_ocr_blocks_keep_file_order(self):
        n = store.write_ocr_text(self.root, self.nid, [("02.jpg", "第二张"), ("01.jpg", "第一张")])
        self.assertEqual(n, 2)
        text = (store.note_dir(self.root, self.nid) / "ocr_text.md").read_text(encoding="utf-8")
        # 文件名与段落顺序必须能对应（PRD §8.4）
        self.assertLess(text.index("[1] 02.jpg"), text.index("[2] 01.jpg"))

    def test_empty_ocr_writes_nothing(self):
        self.assertEqual(store.write_ocr_text(self.root, self.nid, [("01.jpg", "  ")]), 0)
        self.assertFalse((store.note_dir(self.root, self.nid) / "ocr_text.md").exists())

    def test_empty_ocr_removes_stale_file(self):
        # 上一轮有、这一轮没有 → 必须删掉，否则下游以为"跑过且没文字"
        store.write_ocr_text(self.root, self.nid, [("01.jpg", "旧")])
        store.write_ocr_text(self.root, self.nid, [])
        self.assertFalse((store.note_dir(self.root, self.nid) / "ocr_text.md").exists())

    def test_html_archive_roundtrip(self):
        store.archive_html(self.root, self.nid, "<html>存档</html>")
        self.assertEqual(store.read_archived_html(self.root, self.nid), "<html>存档</html>")
        p = store.note_dir(self.root, self.nid) / "detail.html.gz"
        self.assertLess(p.stat().st_size, 200)


class TestContentHash(unittest.TestCase):
    def test_stable_and_sensitive(self):
        a = store.content_hash("t", "d")
        self.assertEqual(a, store.content_hash("t", "d"))
        self.assertNotEqual(a, store.content_hash("t", "d2"))
        self.assertTrue(a.startswith("sha256:"))

    def test_boundary_not_confused(self):
        # 不加分隔符时 ("ab","c") 与 ("a","bc") 会撞哈希
        self.assertNotEqual(store.content_hash("ab", "c"), store.content_hash("a", "bc"))


class TestNoteId(unittest.TestCase):
    def test_accepts(self):
        self.assertEqual(
            store.validate_note_id("65F0A1C2D3E4F5A6B7C8D9E0"), "65f0a1c2d3e4f5a6b7c8d9e0"
        )

    def test_rejects(self):
        for bad in ("", "short", "../etc/passwd", "65f0a1c2d3e4f5a6b7c8d9e0/../x", "z" * 24):
            with self.assertRaises(store.ValidationError, msg=bad):
                store.validate_note_id(bad)


if __name__ == "__main__":
    unittest.main()
