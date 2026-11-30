"""知识库构建工具的离线单测：分片成本、映射、头解析、读库取数，不读真实 data/。"""

from __future__ import annotations

import csv
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from service import library, store  # noqa: E402
from tools import kb_build as kb  # noqa: E402


def item(nid: str, text: str, cat: str = "AI与大模型", sub: str = "大模型学习") -> dict:
    return {
        "note_id": nid,
        "human_final_category": cat,
        "system_suggest_category": sub,
        "_text": text,
        "title": nid[:4],
        "tags": [],
    }


def seed(
    raw: Path,
    nid: str,
    *,
    review: str = "confirmed",
    cat: str = "AI与大模型",
    sub: str = "大模型学习",
    body: str = "正文内容",
    tags: tuple[str, ...] = (),
) -> None:
    d = raw / f"note_{nid}"
    d.mkdir(parents=True, exist_ok=True)
    m = store.new_meta(nid, f"https://x/{nid}?xsec_token=T")
    m["title"] = f"标题{nid[:4]}"
    m["source_status"] = "ok"
    m["review_status"] = review
    m["human_final_category"] = cat
    m["system_suggest_category"] = sub
    m["tags"] = list(tags)
    m["media"] = []
    store.write_meta(raw, nid, m)
    (d / "raw_text.md").write_text(body, encoding="utf-8")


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

    def test_cost_includes_wrapper(self):
        """包内每条除正文外还有标题行与 tags 行，装填时必须计入。"""
        m = item("a" * 24, "x" * 10)
        m["title"] = "一个比较长的标题"
        m["tags"] = ["话题一", "话题二"]
        self.assertGreater(kb.item_cost(m), len(m["_text"]) + 24 + len(m["title"]))

    def test_pack_does_not_exceed_limit(self):
        """按成本装填后，多条的包不再超限（只算正文时实测到过 62025 字符）。"""
        items = [dict(item(f"{i:024x}", "x" * 500), title="标题" * 10, tags=["话" * 5]) for i in range(20)]
        chunks = kb.chunk_items(items, 2000)
        for c in chunks:
            if len(c) > 1:
                self.assertLessEqual(sum(kb.item_cost(m) for m in c), 2000)


class ReadSelectionTest(unittest.TestCase):
    def _write(self, rows: str):
        p = Path(tmpdir()) / "selection.csv"
        p.write_text("大类,条数,正文KB,样例,入库,目标目录\n" + rows, encoding="utf-8-sig")
        return p

    def test_only_yes_kept(self):
        """标「否」和空值都不进计划——早期版本两种都收，勾了等于没勾。"""
        p = self._write("A,1,1,x,是,A\nB,1,1,y,否,B\nC,1,1,z,,C\n")
        self.assertEqual(list(kb.read_selection(p)), ["A"])

    def test_target_defaults_to_category(self):
        p = self._write("A,1,1,x,是,\n")
        self.assertEqual(kb.read_selection(p)["A"], "A")

    def test_missing_file_raises(self):
        with self.assertRaises(SystemExit):
            kb.read_selection(Path(tmpdir()) / "nope.csv")


class ConfirmedFromDbTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tmpdir())
        self.raw = self.root / "raw"
        self.db = self.root / "state" / "library.sqlite"

    def test_reads_only_confirmed(self):
        seed(self.raw, "a" * 24, body="第一篇正文", tags=("话题A",))
        seed(self.raw, "b" * 24, review="pending", body="待复核")
        seed(self.raw, "c" * 24, review="skipped", body="跳过")
        library.import_notes(self.raw, self.db)
        got = kb.confirmed(self.db)
        self.assertEqual([m["note_id"] for m in got], ["a" * 24])

    def test_aliases_and_text(self):
        seed(self.raw, "d" * 24, body="面试问命中率下降怎么解决", tags=("大模型", "面试"))
        library.import_notes(self.raw, self.db)
        m = kb.confirmed(self.db)[0]
        # 库里叫 final_category，下游一律用 meta 的名字
        self.assertEqual(m["human_final_category"], "AI与大模型")
        self.assertEqual(m["system_suggest_category"], "大模型学习")
        self.assertIn("命中率下降", m["_text"])
        self.assertEqual(m["tags"], ["大模型", "面试"])

    def test_missing_db_raises(self):
        with self.assertRaises(SystemExit):
            kb.confirmed(self.db)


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


class SelectCmdTest(unittest.TestCase):
    """生成清单：没有分类不硬写，已有勾选不被冲掉。"""

    def setUp(self):
        self.root = Path(tmpdir())
        self.csv = self.root / "derived" / "selection.csv"

    def _run(self, items, prev=None):
        if prev is not None:
            self.csv.parent.mkdir(parents=True, exist_ok=True)
            with self.csv.open("w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(
                    f, fieldnames=["大类", "条数", "正文KB", "样例", "入库", "目标目录"]
                )
                w.writeheader()
                w.writerows(prev)
        with patch.object(kb, "confirmed", return_value=items), \
                patch.object(kb, "SELECT_CSV", self.csv), \
                patch.object(kb, "OUT", self.csv.parent):
            return kb.cmd_select(None)

    def _rows(self):
        with self.csv.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def test_no_items_writes_nothing(self):
        self.assertEqual(self._run([]), 2)
        self.assertFalse(self.csv.exists())

    def test_unclassified_writes_nothing(self):
        self.assertEqual(self._run([item("a" * 24, "正文", cat="")]), 2)
        self.assertFalse(self.csv.exists())

    def test_new_categories_start_unselected(self):
        self.assertEqual(self._run([item("a" * 24, "正文")]), 0)
        rows = self._rows()
        self.assertEqual([r["大类"] for r in rows], ["AI与大模型"])
        self.assertEqual(rows[0]["入库"], "")
        self.assertEqual(rows[0]["目标目录"], "AI与大模型")

    def test_previous_choice_kept(self):
        prev = [{"大类": "AI与大模型", "条数": "1", "正文KB": "0.0",
                 "样例": "旧", "入库": "是", "目标目录": "自定义"}]
        self.assertEqual(self._run([item("a" * 24, "正文")], prev=prev), 0)
        rows = self._rows()
        self.assertEqual(rows[0]["入库"], "是")
        self.assertEqual(rows[0]["目标目录"], "自定义")
        self.assertEqual(rows[0]["条数"], "1")

    def test_new_category_added_alongside_old(self):
        prev = [{"大类": "游戏", "条数": "3", "正文KB": "1.0",
                 "样例": "旧", "入库": "是", "目标目录": "游戏"}]
        self._run([item("a" * 24, "正文")], prev=prev)
        rows = {r["大类"]: r for r in self._rows()}
        self.assertEqual(rows["AI与大模型"]["入库"], "")
        self.assertNotIn("游戏", rows)


if __name__ == "__main__":
    unittest.main()
