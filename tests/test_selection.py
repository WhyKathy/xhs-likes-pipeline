"""勾选清单的单测：只认「是」、读写往返、按计划补行、交互三态。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from service import selection


def make_plan(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "packs": [
                    {"category": "AI与大模型", "topic": "面经题库", "notes": ["a" * 24, "b" * 24]},
                    {"category": "AI与大模型", "topic": "Prompt 工程", "notes": ["a" * 24]},
                    {"category": "游戏", "topic": "逆水寒", "notes": ["c" * 24]},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


class LoadSaveTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tmpdir())
        self.csv = self.root / "selection.csv"

    def test_missing_file_returns_empty(self):
        self.assertEqual(selection.load(self.csv), [])

    def test_roundtrip_keeps_chinese(self):
        rows = [
            {"大类": "AI与大模型", "条数": "3", "主题数": "2", "入库": "是", "目标目录": "AI与大模型"},
            {"大类": "游戏", "条数": "1", "主题数": "1", "入库": "否", "目标目录": "游戏"},
        ]
        selection.save(self.csv, rows)
        back = selection.load(self.csv)
        self.assertEqual([r["大类"] for r in back], ["AI与大模型", "游戏"])
        self.assertEqual(back[0]["入库"], "是")

    def test_excel_can_read_it(self):
        """带 BOM 写，Excel / Numbers 打开中文不乱码。"""
        selection.save(self.csv, [{"大类": "游戏", "入库": "是"}])
        self.assertTrue(self.csv.read_bytes().startswith(b"\xef\xbb\xbf"))


class SelectedTest(unittest.TestCase):
    def test_only_yes_counts(self):
        rows = [
            {"大类": "A", "入库": "是"},
            {"大类": "B", "入库": "否"},
            {"大类": "C", "入库": ""},
            {"大类": "D", "入库": " 是 "},
        ]
        self.assertEqual(selection.selected(rows), {"A", "D"})

    def test_empty_rows(self):
        self.assertEqual(selection.selected([]), set())

    def test_apply_choice(self):
        rows = [{"大类": "A", "入库": ""}, {"大类": "B", "入库": "是"}]
        selection.apply_choice(rows, {"A"}, True)
        self.assertEqual([r["入库"] for r in rows], ["是", "是"])


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tmpdir())
        self.plan = make_plan(self.root / "plan.json")

    def test_new_category_is_unselected(self):
        """计划里新出现的大类不能因为跑了一次 plan 就悄悄进库。"""
        rows, added = selection.refresh([], self.plan)
        self.assertEqual(sorted(added), ["AI与大模型", "游戏"])
        self.assertEqual(selection.selected(rows), set())

    def test_keeps_existing_choice(self):
        rows = [{"大类": "游戏", "入库": "是", "目标目录": "游戏"}]
        rows, added = selection.refresh(rows, self.plan)
        self.assertEqual(added, ["AI与大模型"])
        self.assertEqual(selection.selected(rows), {"游戏"})

    def test_counts_and_topics(self):
        rows, _ = selection.refresh([], self.plan)
        by = {r["大类"]: r for r in rows}
        self.assertEqual(by["AI与大模型"]["主题数"], "2")
        # 同一 note 出现在两个主题里只算一条
        self.assertEqual(by["AI与大模型"]["条数"], "2")
        self.assertEqual(by["游戏"]["条数"], "1")

    def test_missing_plan_keeps_rows(self):
        rows = [{"大类": "X", "入库": "是"}]
        out, added = selection.refresh(rows, self.root / "nope.json")
        self.assertEqual(out, rows)
        self.assertEqual(added, [])


class ParseAnswerTest(unittest.TestCase):
    def test_words(self):
        for t in ("是", "y", "YES", "1"):
            self.assertIs(selection.parse_answer(t), True, t)
        for t in ("否", "n", "No", "0"):
            self.assertIs(selection.parse_answer(t), False, t)

    def test_skip_states(self):
        self.assertIsNone(selection.parse_answer(""))
        self.assertIsNone(selection.parse_answer("随便"))


class InteractiveTest(unittest.TestCase):
    def test_enter_takes_marked_default(self):
        rows = [
            {"大类": "A", "入库": "是"},
            {"大类": "B", "入库": "否"},
            {"大类": "C", "入库": ""},
            {"大类": "D", "入库": ""},
        ]
        answers = iter(["n", "", "", "q"])

        def ask(_prompt: str) -> str:
            return next(answers)

        out = selection.run_interactive(rows, ask=ask)
        self.assertEqual(out[0]["入库"], "否")   # n 改掉原来的是
        self.assertEqual(out[1]["入库"], "否")   # 回车取 [y/N]
        self.assertEqual(out[2]["入库"], "否")   # 未定回车落成否
        self.assertEqual(out[3]["入库"], "")     # q 之后不再问

    def test_hint_marks_default_in_brackets(self):
        self.assertEqual(selection.prompt_hint(True), "[Y/n]")
        self.assertEqual(selection.prompt_hint(False), "[y/N]")

        rows = [{"大类": "A", "入库": "是"}, {"大类": "B", "入库": ""}]
        seen: list[str] = []
        answers = iter(["", "y"])

        def ask(prompt: str) -> str:
            seen.append(prompt)
            return next(answers)

        out = selection.run_interactive(rows, ask=ask)
        self.assertIn("[Y/n]", seen[0])
        self.assertIn("[y/N]", seen[1])
        self.assertNotIn("是", seen[0].splitlines()[-1])   # 提示行里不出现中文答案
        self.assertEqual(out[0]["入库"], "是")

    def test_bad_word_asks_again(self):
        rows = [{"大类": "A", "入库": ""}]
        answers = iter(["maybe", "y"])

        def ask(_prompt: str) -> str:
            return next(answers)

        out = selection.run_interactive(rows, ask=ask)
        self.assertEqual(out[0]["入库"], "是")


if __name__ == "__main__":
    unittest.main()
