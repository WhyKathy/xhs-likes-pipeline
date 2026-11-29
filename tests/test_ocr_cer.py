"""CER 测量脚本的单测：只验算法与数据闸门，不跑真实 OCR。"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from tools.ocr_cer import GROUPS, cer, edit_distance, load_samples, parse_args  # noqa: E402


class TestCER(unittest.TestCase):
    def test_edit_distance(self):
        self.assertEqual(edit_distance("kitten", "sitting"), 3)
        self.assertEqual(edit_distance("abc", "abc"), 0)
        self.assertEqual(edit_distance("", "abc"), 3)

    def test_perfect_match(self):
        self.assertEqual(cer("你好世界", "你好世界"), 0.0)

    def test_one_wrong_char(self):
        self.assertAlmostEqual(cer("你好世界", "你好世杰"), 0.25)

    def test_insertion(self):
        self.assertAlmostEqual(cer("abc", "abxc"), 1 / 3)

    def test_empty_reference(self):
        self.assertEqual(cer("", ""), 0.0)
        self.assertEqual(cer("", "有字"), 1.0)


class TestFixturesGate(unittest.TestCase):
    def test_default_fixtures_are_private(self):
        # 图片与参考文本不进仓库；默认路径必须在 data/ 下
        self.assertEqual(parse_args([]).fixtures, ROOT / "data" / "audit" / "ocr")

    def test_missing_dir_reports_problem(self):
        samples, problems = load_samples(Path(tmpdir()) / "does-not-exist")
        self.assertTrue(problems)
        self.assertTrue(all(not v for v in samples.values()))

    def test_empty_fixtures_reports_problem_without_faking(self):
        empty = Path(tmpdir()) / "empty"
        for group in GROUPS:
            (empty / group).mkdir(parents=True, exist_ok=True)
        samples, problems = load_samples(empty)
        self.assertEqual(samples["normal"], [])
        self.assertTrue(any("为空" in p or "缺分组" in p or "缺人工校对" in p for p in problems))

    def test_script_exits_when_samples_missing(self):
        empty_dir = Path(tmpdir()) / "empty"
        r = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "ocr_cer.py"), "--fixtures", str(empty_dir)],
            capture_output=True, text=True, cwd=str(ROOT), timeout=30,
        )
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("不存在", r.stderr)


if __name__ == "__main__":
    unittest.main()
