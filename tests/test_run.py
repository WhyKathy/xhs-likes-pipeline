"""一键流水线的离线单测：写稿对账、模板回退、自动分类、编排顺序。

用假 LLM 客户端和临时目录，不发网络请求、不碰真实 data/ 与 Obsidian。
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from service import classifier, compose, library, llm, pipeline, selection, term  # noqa: E402
from tools import kb_build  # noqa: E402
from tests.test_library import make_note  # noqa: E402

IDS = ["a" * 24, "b" * 24]


def good_body(ids=IDS) -> str:
    idx = "\n".join(f"[{i + 1}] {n} · 标题" for i, n in enumerate(ids))
    return f"# 测试主题\n\n正文里有一个论点。 {'论点' * 120}\n\n## 来源\n\n{idx}"


class ComposeTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tmpdir())
        self.packs = self.root / "packs"
        self.drafts = self.root / "drafts"
        self.packs.mkdir()
        for i, nid in enumerate(IDS, 1):
            (self.packs / f"cat__topic__{i:02d}.md").write_text(
                f"## [{nid}] 标题{i}\n\n正文{i}", encoding="utf-8"
            )
        self.cfg = classifier.LLMConfig(base_url="http://x", api_key="k", model="m", mode="api")

    def test_writes_when_all_ids_present(self):
        res = compose.compose_topic(
            [self.packs / f"cat__topic__{i:02d}.md" for i in (1, 2)],
            "topic", IDS, self.cfg, self.drafts / "cat" / "topic.md",
            chat_fn=lambda s, u: good_body(),
        )
        self.assertEqual(res["action"], "written")
        self.assertTrue((self.drafts / "cat" / "topic.md").exists())

    def test_missing_id_retries_then_fails_without_writing(self):
        calls = []

        def fake(s, u):
            calls.append(u)
            return good_body(IDS[:1])          # 每次都漏一个

        res = compose.compose_topic(
            [self.packs / "cat__topic__01.md"], "topic", IDS, self.cfg,
            self.drafts / "cat" / "topic.md", chat_fn=fake,
        )
        self.assertEqual(res["action"], "failed")
        self.assertIn("漏 1 条", res["reason"])
        self.assertEqual(len(calls), 2)         # 只重试一次
        self.assertFalse((self.drafts / "cat" / "topic.md").exists())
        self.assertIn("漏了这些 note_id", calls[1])

    def test_wikilink_rejected(self):
        res = compose.compose_topic(
            [self.packs / "cat__topic__01.md"], "topic", IDS, self.cfg,
            self.drafts / "cat" / "topic.md",
            chat_fn=lambda s, u: good_body() + f"\n\n[[{IDS[0]}]]",
        )
        self.assertEqual(res["action"], "failed")
        self.assertIn("双链", res["reason"])

    def test_draft_reuse_requires_the_same_prompt_and_material(self):
        draft = self.drafts / "cat" / "topic.md"
        draft.parent.mkdir(parents=True)
        draft.write_text(good_body(), encoding="utf-8")
        pack = self.packs / "cat__topic__01.md"

        def build(chat_fn):
            return compose.compose_topic([pack], "topic", IDS, self.cfg, draft, chat_fn=chat_fn)

        self.assertEqual(build(lambda *_: good_body())["action"], "written")
        self.assertEqual(build(lambda *_: self.fail("Cached draft called the LLM"))["action"], "skipped")
        pack.write_text(pack.read_text(encoding="utf-8") + "\n修订后的 OCR", encoding="utf-8")
        self.assertEqual(build(lambda *_: good_body() + "\n修订后的内容")["action"], "written")
        self.assertIn("修订后的内容", draft.read_text(encoding="utf-8"))
        with patch.object(compose, "SYSTEM_PROMPT", "Updated prompt"):
            self.assertEqual(build(lambda *_: good_body())["action"], "written")

    def test_unconfigured_llm_errors_clearly(self):
        with self.assertRaises(llm.LLMError) as cm:
            llm.chat(classifier.LLMConfig(mode="api"), "s", "u")
        self.assertIn("需要 LLM", str(cm.exception))

    def test_unconfigured_chatgpt_errors_clearly(self):
        with self.assertRaises(llm.LLMError) as cm:
            llm.chat(classifier.LLMConfig(), "s", "u")
        self.assertIn("llm login", str(cm.exception))

    def test_chat_reports_http_error_without_key(self):
        cfg = classifier.LLMConfig(base_url="http://x", api_key="SECRET_KEY", model="m", mode="api")
        err = urllib.error.HTTPError("http://x", 500, "boom", {}, None)
        with patch.object(llm.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(llm.LLMError) as cm:
                llm.chat(cfg, "s", "u")
        self.assertIn("HTTP 500", str(cm.exception))
        self.assertNotIn("SECRET_KEY", str(cm.exception))

    def test_build_drafts_reports_each_topic(self):
        plan = {
            "packs": [{
                "category": "cat", "topic": "topic", "part": 1, "parts": 1,
                "pack": "cat__topic__01.md", "notes": IDS,
            }]
        }
        pp = self.root / "plan.json"
        pp.write_text(json.dumps(plan), encoding="utf-8")
        res = compose.build_drafts(
            pp, self.packs, self.drafts, self.cfg,
            chat_fn=lambda s, u: good_body(),
        )
        self.assertEqual(res["counts"], {"written": 1})
        self.assertEqual(res["failures"], [])


class TemplateTest(unittest.TestCase):
    def test_template_has_all_categories(self):
        t = json.loads((ROOT / "templates" / "topic_map.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(t), 12)
        for cat, v in t.items():
            self.assertIn("__default__", v)
            self.assertIn(v["__default__"], v)

    def test_local_map_takes_priority(self):
        local = Path(tmpdir()) / "topic_map.json"
        local.write_text(json.dumps({"我的类": {"__default__": "主题", "主题": []}}),
                         encoding="utf-8")
        with patch.object(kb_build, "TOPIC_MAP", local), \
                patch.object(kb_build, "TEMPLATE_TOPIC_MAP", ROOT / "templates" / "topic_map.json"):
            self.assertEqual(list(kb_build.load_topic_map()), ["我的类"])

    def test_template_used_when_local_missing(self):
        with patch.object(kb_build, "TOPIC_MAP", Path(tmpdir()) / "none.json"), \
                patch.object(kb_build, "TEMPLATE_TOPIC_MAP", ROOT / "templates" / "topic_map.json"):
            t = kb_build.load_topic_map()
        self.assertIn("AI与大模型", t)

    def test_taxonomy_shape_and_unique_topics(self):
        """主题名全局唯一 → 「选主题」等于「定大类」，不需要第二次判断。"""
        data = json.loads((ROOT / "templates" / "taxonomy.json").read_text(encoding="utf-8"))
        cats = data["categories"]
        self.assertGreaterEqual(len(cats), 12)
        seen: list[str] = []
        for c in cats:
            self.assertTrue({"name", "topics", "default"} <= set(c))
            self.assertIn(c["default"], c["topics"], c["name"])
            seen += c["topics"]
        self.assertEqual(len(seen), len(set(seen)), "主题名重复会让主题→大类不唯一")


class AutoClassifyTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tmpdir())
        self.db = self.root / "library.sqlite"
        self.state = self.root / "state"
        self.state.mkdir()
        conn = sqlite3.connect(self.db)
        conn.execute(
            "CREATE TABLE notes (note_id TEXT PRIMARY KEY, title TEXT, raw_text TEXT, "
            "ocr_text TEXT, suggest_category TEXT, suggest_confidence TEXT, "
            "final_category TEXT, review_status TEXT)"
        )
        for i, nid in enumerate(IDS):
            conn.execute(
                "INSERT INTO notes VALUES (?,?,?,?,?,?,?,?)",
                (nid, f"标题{i}", "正文", "", "", "", "", "pending"),
            )
        conn.commit()
        conn.close()

    def test_pending_becomes_confirmed_with_template_topic(self):
        cfg = classifier.LLMConfig(base_url="http://x", api_key="k", model="m", mode="api")
        calls = []

        def fake(s, u):
            calls.append(s)
            return json.dumps({"topic": "AI 学习与工程", "confidence": "high"})

        res = pipeline.auto_classify(self.db, self.state, cfg, chat_fn=fake)
        self.assertEqual(res["classified"], 2)
        self.assertIn("AI 学习与工程", calls[0])  # 候选主题来自词表
        conn = sqlite3.connect(self.db)
        rows = conn.execute("SELECT suggest_category, final_category, review_status FROM notes").fetchall()
        conn.close()
        # 主题落 suggest_category，大类由查表得出
        self.assertEqual(set(rows), {("AI 学习与工程", "AI与大模型", "confirmed")})

    def test_import_keeps_automatic_review_until_human_review(self):
        raw = self.root / "raw"
        db = self.root / "imported.sqlite"
        meta_path = make_note(raw, IDS[0], review="pending") / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["human_final_category"] = ""
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        library.import_notes(raw, db)

        stats = pipeline.auto_classify(
            db, self.state, classifier.LLMConfig(),
            chat_fn=lambda *_: json.dumps({"topic": "面经题库"}),
        )
        self.assertEqual(stats["classified"], 1)
        self.assertEqual(library.import_notes(raw, db)["skipped"], 1)
        library.import_notes(raw, db, rebuild=True)
        with library.open_db(db) as conn:
            row = conn.execute("SELECT review_status, final_category FROM notes").fetchone()
            self.assertEqual(tuple(row), ("confirmed", "AI与大模型"))

        meta.update(review_status="confirmed", human_final_category="求职与职场")
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        library.import_notes(raw, db)
        with library.open_db(db) as conn:
            row = conn.execute("SELECT review_status, final_category FROM notes").fetchone()
            self.assertEqual(tuple(row), ("confirmed", "求职与职场"))

    def test_unknown_category_counts_as_failed_and_does_not_write(self):
        cfg = classifier.LLMConfig(base_url="http://x", api_key="k", model="m", mode="api")
        res = pipeline.auto_classify(
            self.db, self.state, cfg,
            chat_fn=lambda s, u: json.dumps({"topic": "瞎编的类", "confidence": "high"}),
        )
        self.assertEqual(res["failed"], 2)
        conn = sqlite3.connect(self.db)
        n = conn.execute("SELECT count(*) FROM notes WHERE review_status='confirmed'").fetchone()[0]
        conn.close()
        self.assertEqual(n, 0)

    def test_topic_from_capture_skips_llm(self):
        """采集期已有主题的条目只查表，不再问一遍——这正是两阶段合并后的主要收益。"""
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE notes SET suggest_category='面经题库' WHERE note_id=?", (IDS[0],))
        conn.commit()
        conn.close()

        calls = []
        cfg = classifier.LLMConfig(base_url="http://x", api_key="k", model="m", mode="api")
        res = pipeline.auto_classify(
            self.db, self.state, cfg,
            chat_fn=lambda s, u: calls.append(u) or json.dumps({"topic": "面经题库"}),
        )
        self.assertEqual((res["classified"], res["lookup"]), (2, 1))
        self.assertEqual(len(calls), 1)  # 只有缺主题的那条被问
        conn = sqlite3.connect(self.db)
        cats = conn.execute("SELECT DISTINCT final_category FROM notes").fetchall()
        conn.close()
        self.assertEqual(cats, [("AI与大模型",)])

    def test_unconfigured_without_fake_errors_clearly(self):
        with self.assertRaises(pipeline.PipelineError) as cm:
            pipeline.auto_classify(self.db, self.state, classifier.LLMConfig(mode="api"))
        self.assertIn("分类需要 LLM", str(cm.exception))


    def test_unconfigured_chatgpt_without_fake_errors_clearly(self):
        with self.assertRaises(pipeline.PipelineError) as cm:
            pipeline.auto_classify(self.db, self.state, classifier.LLMConfig())
        self.assertIn("llm login", str(cm.exception))


class SelectionTest(unittest.TestCase):
    def test_apply_choice_all(self):
        p = Path(tmpdir()) / "selection.csv"
        rows = [
            {"大类": "A", "入库": "", "目标目录": "A", "条数": "1", "正文KB": "1",
             "样例": "", "主题数": "1"},
            {"大类": "B", "入库": "否", "目标目录": "B", "条数": "2", "正文KB": "2",
             "样例": "", "主题数": "1"},
        ]
        selection.save(p, rows)
        loaded = selection.load(p)
        selection.apply_choice(loaded, {r["大类"] for r in loaded}, True)
        selection.save(p, loaded)
        self.assertEqual(selection.selected(selection.load(p)), {"A", "B"})


class PipelineOutputTest(unittest.TestCase):
    """干跑也要把六步跑到哪打清楚，且 TTY 与否不影响步骤信息。"""

    def _vault(self) -> Path:
        p = Path(tmpdir()) / "vault"
        p.mkdir()
        return p

    def _report(self, tty: bool = True) -> tuple[term.Reporter, io.StringIO]:
        buf = io.StringIO()
        fake = term.Reporter(buf, color=False, unicode=True)
        return fake, buf

    def test_dry_run_prints_all_six_steps(self):
        from unittest.mock import Mock
        report, buf = self._report()
        cfg = Mock()
        cfg.state_dir = Path(tmpdir())
        cfg.library_db = Path(tmpdir()) / "none.sqlite"
        cfg.data_dir = Path(tmpdir())
        with patch.object(pipeline.config, "Config", return_value=cfg), \
                patch.object(pipeline.classifier, "load_config", return_value=None), \
                patch.object(pipeline, "_run_cmd"), \
                patch.object(pipeline, "_count_pending", return_value=0):
            res = pipeline.run_all(self._vault(), dry_run=True, reporter=report)
        out = buf.getvalue()
        self.assertEqual(res["steps"], [0, 1, 2, 3])
        for i, label in enumerate(pipeline.STEPS.values(), 1):
            self.assertIn(f"[{i}/6] {label}", out)
        self.assertIn("预演完成：4/6 步", out)
        self.assertIn("进行中", out)
        self.assertIn("✓", out)

    def test_failed_drafts_bubble_up_without_writing_the_vault(self):
        report, buf = self._report()
        with patch.object(pipeline.compose, "build_drafts", return_value={
            "counts": {"written": 1, "failed": 1},
            "failures": [("A/B", "需要 LLM 但没有配置")],
        }), patch.object(pipeline, "_run_cmd") as cmd:
            with self.assertRaisesRegex(pipeline.PipelineError, "失败 1 篇"):
                pipeline.run_all(self._vault(), from_step=4, reporter=report)
        cmd.assert_not_called()
        self.assertIn("需要 LLM 但没有配置", buf.getvalue())
        self.assertNotIn("全部完成", buf.getvalue())

    def test_skip_reports_reason(self):
        from unittest.mock import Mock
        report, buf = self._report()
        cfg = Mock()
        cfg.state_dir = Path(tmpdir())
        cfg.library_db = Path(tmpdir()) / "none.sqlite"
        cfg.data_dir = Path(tmpdir())
        with patch.object(pipeline.config, "Config", return_value=cfg), \
                patch.object(pipeline.classifier, "load_config", return_value=None), \
                patch.object(pipeline, "_run_cmd"):
            pipeline.run_all(self._vault(), dry_run=True, from_step=3, reporter=report)
        out = buf.getvalue()
        self.assertIn("跳过：--from 3", out)
        self.assertIn("预演完成：1/6 步", out)


if __name__ == "__main__":
    unittest.main()
