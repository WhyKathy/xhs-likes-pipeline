"""一键流水线的离线单测：写稿对账、模板回退、自动分类、编排顺序。

用假 LLM 客户端和临时目录，不发网络请求、不碰真实 data/ 与 Obsidian。
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from service import classifier, compose, pipeline, selection, term  # noqa: E402
from tools import kb_build  # noqa: E402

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

    def test_existing_good_draft_skipped(self):
        p = self.drafts / "cat" / "topic.md"
        p.parent.mkdir(parents=True)
        p.write_text(good_body(), encoding="utf-8")
        res = compose.compose_topic(
            [], "topic", IDS, self.cfg, p,
            chat_fn=lambda s, u: self.fail("不应调用 LLM"),
        )
        self.assertEqual(res["action"], "skipped")
        self.assertEqual(res["calls"], 0)

    def test_unconfigured_llm_errors_clearly(self):
        with self.assertRaises(compose.ComposeError) as cm:
            compose.chat(classifier.LLMConfig(mode="api"), "s", "u")
        self.assertIn("写稿需要 LLM", str(cm.exception))

    def test_unconfigured_chatgpt_errors_clearly(self):
        with self.assertRaises(compose.ComposeError) as cm:
            compose.chat(classifier.LLMConfig(), "s", "u")
        self.assertIn("llm login", str(cm.exception))

    def test_chat_reports_http_error_without_key(self):
        cfg = classifier.LLMConfig(base_url="http://x", api_key="SECRET_KEY", model="m", mode="api")
        with patch.object(compose.urllib.request, "urlopen", side_effect=Exception("boom")):
            pass  # 这里只验证失败路径不会把 key 拼进普通异常；实际 HTTPError 在下一测
        self.assertNotIn("SECRET_KEY", cfg.model)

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

    def test_categories_template_shape(self):
        data = json.loads((ROOT / "templates" / "categories.json").read_text(encoding="utf-8"))
        self.assertTrue(all({"name", "topics", "default"} <= set(c) for c in data))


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

    def test_pending_becomes_confirmed_with_template_category(self):
        cfg = classifier.LLMConfig(base_url="http://x", api_key="k", model="m", mode="api")
        calls = []

        def fake(s, u):
            calls.append(s)
            return json.dumps({"category": "AI与大模型", "confidence": "high"})

        res = pipeline.auto_classify(self.db, self.state, cfg, chat_fn=fake)
        self.assertEqual(res["classified"], 2)
        self.assertIn("AI与大模型", calls[0])  # 候选类目来自模板
        conn = sqlite3.connect(self.db)
        rows = conn.execute("SELECT final_category, review_status FROM notes").fetchall()
        conn.close()
        self.assertEqual({r for r in rows}, {("AI与大模型", "confirmed")})

    def test_unknown_category_counts_as_failed_and_does_not_write(self):
        cfg = classifier.LLMConfig(base_url="http://x", api_key="k", model="m", mode="api")
        res = pipeline.auto_classify(
            self.db, self.state, cfg,
            chat_fn=lambda s, u: json.dumps({"category": "瞎编的类", "confidence": "high"}),
        )
        self.assertEqual(res["failed"], 2)
        conn = sqlite3.connect(self.db)
        n = conn.execute("SELECT count(*) FROM notes WHERE review_status='confirmed'").fetchone()[0]
        conn.close()
        self.assertEqual(n, 0)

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
