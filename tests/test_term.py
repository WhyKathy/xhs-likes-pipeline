"""终端提示的单测：降级、符号、步骤状态、失败退出。"""

from __future__ import annotations

import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import pipeline, term  # noqa: E402


class FakeStream:
    def __init__(self, tty: bool = True, encoding: str = "utf-8") -> None:
        self._buf = io.StringIO()
        self._tty = tty
        self.encoding = encoding

    def write(self, text: str) -> int:
        return self._buf.write(text)

    def flush(self) -> None:
        self._buf.flush()

    def isatty(self) -> bool:
        return self._tty

    def getvalue(self) -> str:
        return self._buf.getvalue()


class ReporterTest(unittest.TestCase):
    def test_tty_color_and_unicode(self):
        s = FakeStream()
        with patch.dict(os.environ, {"TERM": "xterm"}, clear=True):
            r = term.Reporter(s)
        self.assertTrue(r.color)
        r.info("一条消息")
        self.assertIn("\033[", s.getvalue())
        self.assertIn("·", s.getvalue())

    def test_no_color_falls_back_to_plain_text(self):
        s = FakeStream()
        with patch.dict(os.environ, {"NO_COLOR": "1", "TERM": "xterm"}, clear=True):
            r = term.Reporter(s)
        self.assertFalse(r.color)
        r.error("出错了")
        self.assertNotIn("\033[", s.getvalue())
        self.assertIn("出错", s.getvalue())
        self.assertIn("✗", s.getvalue())

    def test_dumb_terminal_uses_ascii(self):
        s = FakeStream(encoding="ascii")
        with patch.dict(os.environ, {"TERM": "dumb"}, clear=True):
            r = term.Reporter(s)
        self.assertFalse(r.color)
        self.assertEqual(r.symbols, term.ASCII)
        r.error("坏")
        self.assertIn("[FAIL]", s.getvalue())
        self.assertNotIn("✗", s.getvalue())

    def test_non_tty_has_no_color(self):
        s = FakeStream(tty=False)
        with patch.dict(os.environ, {"TERM": "xterm"}, clear=True):
            r = term.Reporter(s)
        self.assertFalse(r.color)

    def test_force_color_overrides_non_tty(self):
        s = FakeStream(tty=False)
        with patch.dict(os.environ, {"FORCE_COLOR": "1", "TERM": "xterm"}, clear=True):
            r = term.Reporter(s)
        self.assertTrue(r.color)

    def test_force_color_zero_keeps_color_off(self):
        s = FakeStream(tty=False)
        with patch.dict(os.environ, {"FORCE_COLOR": "0", "TERM": "xterm"}, clear=True):
            r = term.Reporter(s)
        self.assertFalse(r.color)

    def test_step_success_has_index_timing_and_note(self):
        s = FakeStream()
        with patch.dict(os.environ, {"TERM": "dumb"}, clear=True):
            r = term.Reporter(s)
        with r.step(2, 6, "LLM 写稿") as state:
            state.set("写成 7 篇")
        out = s.getvalue()
        self.assertIn("[2/6]", out)
        self.assertIn("LLM 写稿", out)
        self.assertIn("写成 7 篇", out)
        self.assertIn("0.0s", out)
        self.assertTrue("✓" in out or "[OK]" in out)

    def test_step_failure_marks_cross_and_reraises(self):
        s = FakeStream()
        with patch.dict(os.environ, {"TERM": "dumb"}, clear=True):
            r = term.Reporter(s)
        with self.assertRaises(ValueError):
            with r.step(1, 6, "环境检查"):
                raise ValueError("boom")
        self.assertIn("[FAIL]", s.getvalue())

    def test_skip_shows_reason(self):
        s = FakeStream()
        with patch.dict(os.environ, {"TERM": "dumb"}, clear=True):
            r = term.Reporter(s)
        r.skip(3, 6, "自动分类", "--from 3")
        self.assertIn("[SKIP]", s.getvalue())
        self.assertIn("--from 3", s.getvalue())

    def test_from_log_is_plain_text(self):
        lines: list[str] = []
        r = term.Reporter.from_log(lines.append)
        with r.step(1, 1, "测试"):
            r.info("回调")
        self.assertTrue(all("\033[" not in x for x in lines))
        self.assertEqual(term.Reporter.from_log(r), r)
