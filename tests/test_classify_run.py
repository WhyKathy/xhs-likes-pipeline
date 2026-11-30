"""批量分类工具的单测：用临时素材目录，不碰真实 data/，不请求 LLM。"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import classifier, store  # noqa: E402
from tests import tmpdir  # noqa: E402
from tools import classify_run  # noqa: E402


def make_raw(root: Path, note_id: str, title: str = "测试笔记", existing_cat: str = "") -> None:
    d = root / "raw" / f"note_{note_id}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "raw_text.md").write_text("这是一段正文", encoding="utf-8")
    (d / "ocr_text.md").write_text("图片文字", encoding="utf-8")
    meta = {
        "note_id": note_id,
        "title": title,
        "tags": ["测试"],
        "note_type": "image",
        "system_suggest_category": existing_cat,
        "system_suggest_confidence": "low",
        "human_final_category": "人工定的类",
        "review_status": "confirmed",
        "pipeline_version": "0.1.0;ocr=vision;llm=none;fetch=browser",
    }
    store.write_meta(root / "raw", note_id, meta)


class TestEligible(unittest.TestCase):
    def setUp(self):
        self.root = Path(tmpdir())

    def test_skips_already_suggested(self):
        make_raw(self.root, "n1", existing_cat="已有类")
        make_raw(self.root, "n2")
        self.assertEqual(classify_run.eligible(self.root / "raw"), ["n2"])

    def test_force_includes_all(self):
        make_raw(self.root, "n1", existing_cat="已有类")
        make_raw(self.root, "n2")
        self.assertEqual(classify_run.eligible(self.root / "raw", force=True), ["n1", "n2"])

    def test_skips_no_input(self):
        d = self.root / "raw" / "note_n1"
        d.mkdir(parents=True)
        store.write_meta(self.root / "raw", "n1", {"note_id": "n1"})
        self.assertEqual(classify_run.eligible(self.root / "raw"), [])


class TestApplyOne(unittest.TestCase):
    def setUp(self):
        self.root = Path(tmpdir())
        make_raw(self.root, "n1")
        self.cfg = classifier.LLMConfig(base_url="https://api.example/v1", api_key="k", model="m1", mode="api")

    def test_writes_suggestion_only(self):
        with mock.patch.object(classifier, "suggest", return_value=("AI Agent", "high", "m1")):
            r = classify_run.apply_one(self.root / "raw", "n1", self.cfg)
        meta = store.read_meta(self.root / "raw", "n1")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(meta["system_suggest_category"], "AI Agent")
        self.assertEqual(meta["system_suggest_confidence"], "high")
        self.assertEqual(meta["system_suggest_model"], "m1")
        self.assertTrue(meta["system_suggest_at"])
        # 人工字段不能碰
        self.assertEqual(meta["human_final_category"], "人工定的类")
        self.assertEqual(meta["review_status"], "confirmed")
        # pipeline_version 的 llm 段更新，其它段保留
        self.assertIn("llm=m1", meta["pipeline_version"])
        self.assertIn("ocr=vision", meta["pipeline_version"])
        self.assertIn("fetch=browser", meta["pipeline_version"])

    def test_empty_suggestion_records_none(self):
        with mock.patch.object(classifier, "suggest", return_value=("", "low", "m1:badshape")):
            classify_run.apply_one(self.root / "raw", "n1", self.cfg)
        meta = store.read_meta(self.root / "raw", "n1")
        self.assertEqual(meta["system_suggest_category"], "")
        self.assertIn("llm=none", meta["pipeline_version"])

    def test_payload_includes_title_desc_ocr(self):
        with mock.patch.object(classifier, "suggest", return_value=("AI Agent", "high", "m1")) as s:
            classify_run.apply_one(self.root / "raw", "n1", self.cfg)
        payload = s.call_args.args[1]
        self.assertIn("测试笔记", payload)
        self.assertIn("这是一段正文", payload)
        self.assertIn("图片文字", payload)


class TestCLI(unittest.TestCase):
    def setUp(self):
        self.root = Path(tmpdir())
        make_raw(self.root, "n1")
        make_raw(self.root, "n2")

    def test_no_config_exits_without_writing(self):
        r = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "classify_run.py"),
             "--data-dir", str(self.root)],
            capture_output=True, text=True, cwd=str(ROOT), timeout=30,
            env={"PATH": "/usr/bin:/bin", "HOME": str(self.root)},
        )
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("未配置 LLM", r.stderr)
        meta = store.read_meta(self.root / "raw", "n1")
        self.assertEqual(meta["system_suggest_category"], "")

    def test_dry_run_writes_nothing(self):
        env = {
            "PATH": "/usr/bin:/bin", "HOME": str(self.root),
            "PIPE_LLM_BASE_URL": "https://api.example/v1",
            "PIPE_LLM_API_KEY": "test-key", "PIPE_LLM_MODEL": "m1",
            "PIPE_LLM_MODE": "api",
        }
        r = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "classify_run.py"),
             "--data-dir", str(self.root), "--dry-run"],
            capture_output=True, text=True, cwd=str(ROOT), timeout=30, env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("待处理 2 篇", r.stdout)
        meta = store.read_meta(self.root / "raw", "n1")
        self.assertEqual(meta["system_suggest_category"], "")


if __name__ == "__main__":
    unittest.main()
