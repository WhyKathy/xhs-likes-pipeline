"""Render workflow progress in the terminal."""

from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager
from typing import Callable, Iterator, TextIO

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
CYAN = "\033[36m"

RULE_WIDTH = 56

UNICODE = {
    "run": "▸", "ok": "✓", "fail": "✗", "skip": "○",
    "info": "·", "warn": "!", "bar": "━",
}
ASCII = {
    "run": ">", "ok": "[OK]", "fail": "[FAIL]", "skip": "[SKIP]",
    "info": "-", "warn": "[!]", "bar": "-",
}


def _stream_utf8(stream: TextIO) -> bool:
    enc = (getattr(stream, "encoding", "") or "").lower()
    return "utf" in enc or enc in ("", "cp65001")


class Reporter:
    """Render plain or colored progress messages."""

    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        color: bool | None = None,
        unicode: bool | None = None,
    ) -> None:
        self.stream = stream or sys.stdout
        tty = bool(getattr(self.stream, "isatty", lambda: False)())
        if color is None:
            color = tty and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
            # An explicit zero disables color.
            if os.environ.get("FORCE_COLOR", "").strip() not in ("", "0"):
                color = True  # Only apply environment defaults when the caller did not set color.
        if unicode is None:
            unicode = _stream_utf8(self.stream) and os.environ.get("TERM") != "dumb"
        self.color = bool(color)
        self.symbols = UNICODE if unicode else ASCII

    @classmethod
    def from_log(cls, log: Callable[[str], None] | None) -> Reporter:
        """Adapt an existing log callback to the reporter interface."""
        if isinstance(log, Reporter):
            return log
        if log is None:
            return cls()
        return _CallbackReporter(log)

    def _paint(self, text: str, code: str) -> str:
        return f"{code}{text}{RESET}" if self.color and code else text

    def _write(self, text: str) -> None:
        self.stream.write(text + "\n")
        self.stream.flush()

    def _sym(self, name: str, code: str = "") -> str:
        return self._paint(self.symbols[name], code)

    def _rule(self) -> None:
        self._write("  " + self._paint(self.symbols["bar"] * RULE_WIDTH, DIM))

    def _notice(self, sym: str, color: str, text: str) -> None:
        self._write(f"  {self._sym(sym, color)} {self._paint(text, color)}")

    def header(self, title: str, subtitle: str = "") -> None:
        self._write("")
        self._write("  " + self._paint(title, BOLD))
        if subtitle:
            self._write("  " + self._paint(subtitle, DIM))
        self._rule()

    def info(self, text: str) -> None:
        self._write(f"  {self._sym('info', CYAN)} {text}")

    def detail(self, text: str) -> None:
        """Indent messages from workflow steps while preserving line breaks."""
        for line in str(text).splitlines() or [""]:
            self._write("    " + self._paint(line, DIM))

    def warn(self, text: str) -> None:
        self._notice("warn", YELLOW, text)

    def error(self, text: str) -> None:
        self._notice("fail", RED, text)

    def skip(self, index: int, total: int, label: str, reason: str) -> None:
        self._write(
            f"  {self._sym('skip', DIM)} [{index}/{total}] {label}"
            f"  {self._paint('跳过：' + reason, DIM)}"
        )

    @contextmanager
    def step(self, index: int, total: int, label: str) -> Iterator[StepState]:
        """Render a step and report its result and elapsed time."""
        state = StepState()
        started = time.monotonic()
        self._write(
            f"  {self._sym('run', BLUE)} [{index}/{total}] {label}  "
            f"{self._paint('进行中…', BLUE)}"
        )
        try:
            yield state
        except BaseException:
            secs = time.monotonic() - started
            self._write(
                f"  {self._sym('fail', RED)} [{index}/{total}] {label}  "
                f"{self._paint(f'失败（{secs:.1f}s）', RED)}"
            )
            raise
        else:
            secs = time.monotonic() - started
            note = f"  {self._paint(state.note, DIM)}" if state.note else ""
            self._write(
                f"  {self._sym('ok', GREEN)} [{index}/{total}] {label}{note}  "
                f"{self._paint(f'{secs:.1f}s', DIM)}"
            )

    def summary(self, parts: list[str], *, ok: bool = True) -> None:
        mark = self._sym("ok", GREEN if ok else RED)
        line = "  ".join(parts)
        self._write("")
        self._rule()
        self._write(f"  {mark} {self._paint(line, BOLD)}")


class StepState:
    """Hold an optional summary to display when a step ends."""

    def __init__(self) -> None:
        self.note = ""

    def set(self, text: str) -> None:
        self.note = str(text)


class _CallbackReporter(Reporter):
    """Send plain-text notices to a log callback."""

    def __init__(self, log: Callable[[str], None]) -> None:
        self._log = log
        self.stream = None
        self.color = False
        self.symbols = ASCII

    def _write(self, text: str) -> None:
        self._log(text)
