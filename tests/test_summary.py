"""汇总层的离线单测：段落切分、对账、保护式写入、端到端预演。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from service import summary


def state() -> dict:
    return {"topics": {}, "conflicts": []}


class ParseComposeTest(unittest.TestCase):
    def test_parse_sections(self):
        text = summary.compose({"topic": "A/B", "notes": 2}, "正文", "我的批注")
        p = summary.parse(text)
        self.assertIn("topic: A/B", p["front"])
        self.assertEqual(p["generated"], "正文")
        self.assertEqual(p["manual"], "我的批注")
        self.assertTrue(p["has_generated"])

    def test_parse_plain_doc(self):
        p = summary.parse("# 我手写的一篇\n\n没有标记。")
        self.assertFalse(p["has_generated"])
        self.assertEqual(p["generated"], "")

    def test_compose_keeps_marks(self):
        text = summary.compose({}, "x", "")
        self.assertIn(summary.GEN_BEGIN, text)
        self.assertIn(summary.MAN_END, text)
        # manual 为空时留一个占位小节，不产生空段
        self.assertIn("我的补充", text)


class AuditTest(unittest.TestCase):
    def test_all_present(self):
        ids = ["a" * 24, "b" * 24]
        self.assertEqual(summary.missing_ids(f"引用了 {' '.join(ids)}", ids), [])

    def test_reports_missing(self):
        ids = ["a" * 24, "b" * 24]
        self.assertEqual(summary.missing_ids(f"只有 {'a' * 24}", ids), ["b" * 24])

    def test_ignores_non_24hex(self):
        self.assertEqual(summary.missing_ids("abc123", []), [])


class WriteOneTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tmpdir())
        self.md = self.dir / "A" / "B.md"
        self.st = state()

    def test_created_then_unchanged(self):
        r1 = summary.write_one(self.md, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        self.assertEqual(r1["action"], "created")
        self.assertTrue(self.md.exists())
        # 第二次必须 unchanged：generated_at 每次都会变，如果先比时间戳就永远写不停
        r2 = summary.write_one(self.md, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        self.assertEqual(r2["action"], "unchanged")

    def test_unchanged_updates_relocated_path(self):
        old = self.dir / "old" / "B.md"
        new = self.dir / "new" / "B.md"
        summary.write_one(old, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        new.parent.mkdir(parents=True, exist_ok=True)
        new.write_text(old.read_text(encoding="utf-8"), encoding="utf-8")
        r = summary.write_one(new, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        self.assertEqual(r["action"], "unchanged")
        self.assertEqual(self.st["topics"]["A/B"]["md_path"], str(new))

    def test_manual_edit_kept(self):
        summary.write_one(self.md, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        self.md.write_text(
            self.md.read_text(encoding="utf-8").replace("我的补充", "我的补充\n\n我加的批注"),
            encoding="utf-8",
        )
        r = summary.write_one(self.md, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        self.assertEqual(r["action"], "manual_only")
        self.assertIn("我加的批注", self.md.read_text(encoding="utf-8"))

    def test_generated_edit_conflicts(self):
        summary.write_one(self.md, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        self.md.write_text(
            self.md.read_text(encoding="utf-8").replace("正文", "我改过的正文"), encoding="utf-8"
        )
        r = summary.write_one(self.md, "新的正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        self.assertEqual(r["action"], "conflict")
        self.assertEqual(r["reason"], summary.CONFLICT_EDITED)
        self.assertIn("我改过的正文", self.md.read_text(encoding="utf-8"))

    def test_unmarked_file_conflicts(self):
        self.md.parent.mkdir(parents=True, exist_ok=True)
        self.md.write_text("# 完全手写的文档\n", encoding="utf-8")
        r = summary.write_one(self.md, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        self.assertEqual(r["action"], "conflict")
        self.assertEqual(r["reason"], summary.CONFLICT_MANUAL_DOC)
        self.assertEqual(self.md.read_text(encoding="utf-8"), "# 完全手写的文档\n")

    def test_invalid_marker_conflicts_leave_original_bytes(self):
        summary.write_one(self.md, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        original = self.md.read_text(encoding="utf-8").replace(
            summary.MANUAL_STUB, "我的手写内容"
        )
        cases = {
            "missing begin": original.replace(summary.MAN_BEGIN, ""),
            "missing end": original.replace(summary.MAN_END, ""),
            "duplicate": original.replace(summary.MAN_END, f"{summary.MAN_END}\n{summary.MAN_END}"),
            "out of order": original.replace(summary.MAN_BEGIN, summary.MAN_END, 1)
                                  .replace("我的手写内容\n" + summary.MAN_END,
                                           "我的手写内容\n" + summary.MAN_BEGIN),
        }
        for case, broken in cases.items():
            with self.subTest(case=case):
                data = broken.encode("utf-8")
                self.md.write_bytes(data)
                result = summary.write_one(
                    self.md, "新正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False,
                )
                self.assertEqual(result["action"], "conflict")
                self.assertEqual(result["reason"], summary.CONFLICT_UNTERMINATED)
                self.assertEqual(self.md.read_bytes(), data)

    def test_dry_run_writes_nothing(self):
        r = summary.write_one(self.md, "正文", {"topic": "A/B"}, self.st, "A/B", dry_run=True)
        self.assertEqual(r["action"], "would_create")
        self.assertFalse(self.md.exists())

    def test_generated_change_preserves_crlf_manual_and_custom_metadata(self):
        summary.write_one(self.md, "旧正文", {"topic": "A/B"}, self.st, "A/B", dry_run=False)
        original = (self.md.read_text(encoding="utf-8")
                    .replace("topic: A/B", "aliases: [手写别名]\ntopic: A/B")
                    .replace("我的补充", "我的补充\n\n保留我这句  ") + "\n手写尾注\n")
        original = original.replace("\n", "\r\n").encode("utf-8")
        self.md.write_bytes(original)
        result = summary.write_one(
            self.md, "新正文\n第二行", {"topic": "A/B", "notes": 2},
            self.st, "A/B", dry_run=False,
        )
        self.assertEqual(result["action"], "updated")
        after = self.md.read_bytes()
        marker = summary.GEN_END.encode("utf-8")
        self.assertEqual(after.split(marker, 1)[1], original.split(marker, 1)[1])
        self.assertIn("新正文\r\n第二行".encode("utf-8"), after)
        self.assertIn("aliases: [手写别名]\r\n".encode("utf-8"), after)
        self.assertIn(b"notes: 2\r\n", after)


class VaultGuardTest(unittest.TestCase):
    def test_rejects_escape(self):
        root = Path(tmpdir())
        with self.assertRaises(ValueError):
            summary.check_vault(root, "../出去")

    def test_accepts_inside(self):
        root = Path(tmpdir())
        self.assertTrue(str(summary.check_vault(root, "A/B")).startswith(str(root.resolve())))


class BuildAllTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tmpdir())
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.drafts = self.root / "drafts"
        self.state_path = self.root / "state.json"
        self.ids = ["a" * 24, "b" * 24]
        self.plan = self.root / "plan.json"
        self.plan.write_text(
            json.dumps(
                {
                    "packs": [
                        {
                            "pack": "AI__面经__01.md",
                            "category": "AI与大模型",
                            "topic": "面经题库",
                            "part": 1,
                            "parts": 1,
                            "notes": self.ids,
                            "bytes": 10,
                        }
                    ],
                    "targets": {"AI与大模型": {"dir": "AI与大模型", "topics": []}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def _draft(self, text: str) -> None:
        d = self.drafts / "AI与大模型"
        d.mkdir(parents=True, exist_ok=True)
        (d / "面经题库.md").write_text(text, encoding="utf-8")

    def test_dry_run_no_files(self):
        self._draft(f"正文 {' '.join(self.ids)}")
        res = summary.build_all(self.plan, self.drafts, self.vault, self.state_path, dry_run=True)
        self.assertEqual(res["counts"].get("would_create"), 1)
        self.assertFalse(self.state_path.exists())
        self.assertFalse((self.vault / "AI与大模型" / "面经题库.md").exists())

    def test_apply_writes(self):
        fingerprint = summary.DRAFT_INPUT.format(summary.sha256("fixture"))
        self._draft(f"{fingerprint}\n正文 {' '.join(self.ids)}")
        summary.build_all(self.plan, self.drafts, self.vault, self.state_path, dry_run=False)
        md = self.vault / "AI与大模型" / "面经题库.md"
        self.assertTrue(md.exists())
        self.assertNotIn(fingerprint, md.read_text(encoding="utf-8"))
        self.assertTrue(self.state_path.exists())

    def test_missing_ids_blocks_write(self):
        """正文漏了参与素材就不许写盘——写进去的 md 看起来完整，实际有料没人知道。"""
        self._draft(f"只引用了 {self.ids[0]}")
        res = summary.build_all(self.plan, self.drafts, self.vault, self.state_path, dry_run=False)
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertFalse((self.vault / "AI与大模型" / "面经题库.md").exists())

    def test_no_draft_skipped(self):
        res = summary.build_all(self.plan, self.drafts, self.vault, self.state_path, dry_run=False)
        self.assertEqual(res["no_draft"], ["AI与大模型/面经题库"])
        self.assertFalse((self.vault / "AI与大模型" / "面经题库.md").exists())

    def test_wikilink_blocked(self):
        """vault 里没有单篇文件，[[note_id]] 会变成死链，必须挡住。"""
        self._draft(f"见 [[{self.ids[0]}]] 与 {' '.join(self.ids)}")
        res = summary.build_all(self.plan, self.drafts, self.vault, self.state_path, dry_run=False)
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertIn("双链", res["conflicts"][0][1])
        self.assertFalse((self.vault / "AI与大模型" / "面经题库.md").exists())

    def test_unselected_category_skipped(self):
        """没在勾选清单里的大类不写盘，也不算「无草稿」。"""
        self._draft(f"正文 {' '.join(self.ids)}")
        res = summary.build_all(
            self.plan,
            self.drafts,
            self.vault,
            self.state_path,
            dry_run=False,
            allowed={"别的大类"},
        )
        self.assertEqual(res["unselected"], ["AI与大模型/面经题库"])
        self.assertEqual(res["details"], [])
        self.assertEqual(res["no_draft"], [])
        self.assertFalse((self.vault / "AI与大模型" / "面经题库.md").exists())

    def test_allowed_none_means_no_filter(self):
        self._draft(f"正文 {' '.join(self.ids)}")
        res = summary.build_all(
            self.plan, self.drafts, self.vault, self.state_path, dry_run=False, allowed=None
        )
        self.assertEqual(res["unselected"], [])
        self.assertTrue((self.vault / "AI与大模型" / "面经题库.md").exists())


if __name__ == "__main__":
    unittest.main()
