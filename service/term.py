"""终端里的步骤提示：让用户一眼看到「跑到哪一步了」。

零第三方依赖，只用 ANSI 转义；不依赖 Rich/tqdm。

取值来自通行的 CLI 习惯（npm/apt/pip 的步骤式提示）：
- 语义符号 + 文字，两样都在：去掉颜色仍可读，不靠颜色单独传达状态；
- 每一步有开始、结束、耗时；跳过和失败单独标；
- TTY 才上色；NO_COLOR、TERM=dumb、管道/重定向一律退回纯文本；
- 非 UTF-8 终端用 ASCII 符号替代 ✓/✗，避免乱码。
"""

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
    """把步骤事件写成终端文字。所有输出只走这里，业务代码不拼 ANSI。"""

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
            # FORCE_COLOR=0 是明确关闭，不能当"非空即真"
            if os.environ.get("FORCE_COLOR", "").strip() not in ("", "0"):
                color = True  # 仅自动判断时生效，显式传 color=False 永远优先
        if unicode is None:
            unicode = _stream_utf8(self.stream) and os.environ.get("TERM") != "dumb"
        self.color = bool(color)
        self.symbols = UNICODE if unicode else ASCII

    @classmethod
    def from_log(cls, log: Callable[[str], None] | None) -> Reporter:
        """把旧式 log 回调包成 Reporter；回调不是终端，一律纯文本。"""
        if isinstance(log, Reporter):
            return log
        if log is None:
            return cls()
        return _CallbackReporter(log)

    # ------------------------------------------------------------ 内部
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

    # ------------------------------------------------------------ 对外
    def header(self, title: str, subtitle: str = "") -> None:
        self._write("")
        self._write("  " + self._paint(title, BOLD))
        if subtitle:
            self._write("  " + self._paint(subtitle, DIM))
        self._rule()

    def info(self, text: str) -> None:
        self._write(f"  {self._sym('info', CYAN)} {text}")

    def detail(self, text: str) -> None:
        """子命令/内部函数塞进来的原始日志，统一缩进，保留它的换行。"""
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
        """一个步骤：先打印「进行中」，退出时打印耗时和结果。"""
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
    """步骤里可以追加一句结果摘要，收尾时一起显示。"""

    def __init__(self) -> None:
        self.note = ""

    def set(self, text: str) -> None:
        self.note = str(text)


class _CallbackReporter(Reporter):
    """只给 log 回调发纯文本，供旧调用方和单测使用。"""

    def __init__(self, log: Callable[[str], None]) -> None:
        self._log = log
        self.stream = None  # 没有真实流，_write 已被覆写
        self.color = False
        self.symbols = ASCII

    def _write(self, text: str) -> None:
        self._log(text)
