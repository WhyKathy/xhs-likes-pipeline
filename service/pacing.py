"""Limit request rates and bound the duration of a processing session."""

from __future__ import annotations

import os
import random
import threading
import time


def _envf(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


class Pacer:
    """Apply a per-minute budget and a minimum gap between requests."""

    def __init__(
        self,
        per_min: float,
        min_gap: float = 0.0,
        jitter: float = 0.3,
    ):
        self.per_min = per_min
        self.min_gap = min_gap
        self.jitter = jitter
        self._next = 0.0
        self._factor = 1.0
        self._lock = threading.Lock()

    @property
    def interval(self) -> float:
        base = (60.0 / self.per_min) if self.per_min > 0 else 0.0
        return max(base, self.min_gap) * self._factor

    @property
    def factor(self) -> float:
        return self._factor

    def slowdown(self, factor: float = 2.0, cap: float = 8.0) -> float:
        with self._lock:
            self._factor = min(self._factor * factor, cap)
            return self._factor

    def wait(self, deadline: float | None = None) -> float:
        """Wait for a request slot and return the elapsed sleep time."""
        iv = self.interval
        if iv <= 0:
            return -1.0 if self._expired(deadline) else 0.0
        with self._lock:
            now = time.monotonic()
            target = max(now, self._next)
            # Do not advance the schedule if a session limit rejects this request.
            if self._expired(deadline, target):
                return -1.0
            # Jitter can only increase the wait to preserve the minimum gap.
            self._next = target + iv + random.uniform(0, iv * self.jitter)
            delay = target - now
        if delay > 0:
            time.sleep(delay)
            return delay
        return 0.0

    @staticmethod
    def _expired(deadline: float | None, now: float | None = None) -> bool:
        return deadline is not None and (now if now is not None else time.monotonic()) >= deadline


class DocPacer(Pacer):
    """Add a scheduled break to the detail request budget."""

    def __init__(self, per_min: float, min_gap: float = 1.5, log=None):
        super().__init__(per_min=per_min, min_gap=min_gap)
        self.log = log
        self.pause_every = int(_envf("XHS_PAUSE_EVERY", 18))
        self.pause_lo = _envf("XHS_PAUSE_MIN", 20)
        self.pause_hi = _envf("XHS_PAUSE_MAX", 60)
        self._n = 0

    def tick(self) -> None:
        """Record a completed request and take any scheduled break."""
        self._n += 1
        if not self.pause_every or self._n % self.pause_every:
            return
        d = random.uniform(self.pause_lo, self.pause_hi)
        if self.log:
            self.log(f"[pace] 长停顿 {d:.0f}s（每 {self.pause_every} 篇一次）")
        time.sleep(d)


DOC = DocPacer(
    per_min=_envf("XHS_NOTES_PER_MIN", 6),
    min_gap=_envf("XHS_MIN_GAP", 1.5),
)
IMG = Pacer(
    per_min=_envf("XHS_IMAGES_PER_MIN", 25),
    min_gap=_envf("XHS_MIN_IMG_GAP", 0.15),
)

SESSION_START = time.monotonic()


def elapsed_minutes() -> float:
    return (time.monotonic() - SESSION_START) / 60.0


def session_budget_minutes() -> float:
    """Return the session duration limit. Zero disables the limit."""
    return _envf("XHS_SESSION_MINUTES", 25)


def slowdown(factor: float = 2.0) -> tuple[float, float]:
    """Increase request gaps and return the new multiplier."""
    return DOC.slowdown(factor), IMG.slowdown(factor)


def describe() -> str:
    return (
        f"详情页 {DOC.per_min:g} 篇/分钟（间隔 ≥{DOC.interval:.1f}s，倍率 {DOC.factor:g}）| "
        f"图片 {IMG.per_min:g} 张/分钟（间隔 ≥{IMG.interval:.1f}s，倍率 {IMG.factor:g}）| "
        f"每 {DOC.pause_every} 篇长停顿 {DOC.pause_lo:g}–{DOC.pause_hi:g}s"
    )
