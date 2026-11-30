"""知识库构建工具的离线单测：只验分片、映射与头解析，不读真实 data/。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import kb_build as kb  # noqa: E402


def item(nid: str, text: str, cat: str = "AI与大模型", sub: str = "大模型学习") -> dict:
    return {
        "note_id": nid,
        "human_final_category": cat,
        "system_suggest_category": sub,
        "_text": text,
        "title": nid[:4],
    }


class ChunkItemsTest(unittest.TestCase):
    def test_respects_limit(self):
        items = [item(f"{i:024x}", "x" * 100) for i in range(10)]
        chunks = kb.chunk_items(items, 250)
        self.assertTrue(all(sum(len(m["_text"]) for m in c) <= 250 for c in chunks))
        self.assertEqual(sum(len(c) for c in chunks), 10)

    def test_oversized_single_item_kept(self):
        items = [item("a" * 24, "x" * 500)]
        chunks = kb.chunk_items(items, 100)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(len(chunks[0]), 1)

    def test_empty(self):
        self.assertEqual(kb.chunk_items([], 100), [[]])


class SplitByTopicTest(unittest.TestCase):
    def setUp(self):
        self.tmap = {
            "AI与大模型": {
                "__default__": "AI 学习与工程",
                "面经题库": ["大模型面经"],
                "AI 学习与工程": ["大模型学习"],
            }
        }

    def test_maps_sub_to_topic(self):
        out, unmapped = kb.split_by_topic([item("a" * 24, "t")], self.tmap)
        self.assertEqual(list(out), [("AI与大模型", "AI 学习与工程")])
        self.assertEqual(unmapped, [])

    def test_empty_sub_uses_default(self):
        out, _ = kb.split_by_topic([item("a" * 24, "t", sub="")], self.tmap)
        self.assertEqual(list(out), [("AI与大模型", "AI 学习与工程")])

    def test_unknown_sub_reported(self):
        out, unmapped = kb.split_by_topic([item("a" * 24, "t", sub="没配过")], self.tmap)
        self.assertEqual(list(out), [("AI与大模型", "未归类")])
        self.assertEqual(unmapped, ["AI与大模型/没配过"])


class FrontmatterTest(unittest.TestCase):
    def test_list_block(self):
        text = "---\ntopic: T\nnote_ids:\n  - aa\n  - bb\n---\n# x\n"
        fm = kb.frontmatter(text)
        self.assertEqual(fm["topic"], "T")
        self.assertEqual(fm["note_ids"], "aa,bb")

    def test_no_header(self):
        self.assertEqual(kb.frontmatter("# 只有正文\n"), {})

    def test_slug(self):
        self.assertEqual(kb.slug("AI 学习与工程"), "AI_学习与工程")


if __name__ == "__main__":
    unittest.main()
