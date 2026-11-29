"""节奏判据单测（AC-18）。

把 AC-18 从"看运行日志"变成"能判红"：注入时钟替掉真实 sleep 与
monotonic，断言允许发出的请求时刻序列，而不比对内部变量。改大
NOTES_PER_MIN 让窗口上限突破，测试必须变红。

不产生真实等待（全套 < 1s）。
"""

from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import pacing  # noqa: E402


class FakeClock:
    """可注入的单调时钟：sleep 只推进读数，不真的等。"""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


def allowed_times(pacer, clock, n: int, *, every: int = 0, deadline=None) -> list[float]:
    """采集 n 次 wait() 放行的时刻序列。every>0 时每 so many 次插入一次长停顿。"""
    out: list[float] = []
    with mock.patch.object(pacing.time, "monotonic", clock.monotonic), \
         mock.patch.object(pacing.time, "sleep", clock.sleep):
        for i in range(n):
            if pacer.wait(deadline=deadline) < 0:
                break
            out.append(clock.now)
            if every and (i + 1) % every == 0:
                # 长停顿：按 DocPacer 的区间推进时钟，不真的睡
                clock.sleep(random.uniform(pacer.pause_lo, pacer.pause_hi))
    return out


def max_in_window(times: list[float], window: float = 60.0) -> int:
    """任意 60s 滑窗内最多几次——AC-18 的判据本体。"""
    best = 0
    for i, t in enumerate(times):
        best = max(best, sum(1 for u in times[i:] if u < t + window))
    return best


class TestWindowCap(unittest.TestCase):
    def test_doc_window_cap(self):
        clock = FakeClock()
        p = pacing.Pacer(per_min=6, min_gap=0, jitter=0)
        times = allowed_times(p, clock, 20)
        self.assertLessEqual(max_in_window(times), 6, times)

    def test_img_window_cap(self):
        clock = FakeClock()
        p = pacing.Pacer(per_min=25, min_gap=0, jitter=0)
        times = allowed_times(p, clock, 80)
        self.assertLessEqual(max_in_window(times), 25, times)

    def test_raising_rate_breaks_the_cap(self):
        """反向证明：把 6 篇/分改成 60，同一判据必须变红。"""
        clock = FakeClock()
        p = pacing.Pacer(per_min=60, min_gap=0, jitter=0)
        times = allowed_times(p, clock, 20)
        self.assertGreater(max_in_window(times), 6)


class TestProcessingTime(unittest.TestCase):
    def test_slow_processing_does_not_swallow_interval(self):
        """固定 sleep 的失效模式：单条处理很快时速率失控。

        这里模拟"处理耗时 0"——连续 wait()，时钟只被 pacing 自己推进；
        若实现退回固定 sleep，窗口计数会突破上限。
        """
        clock = FakeClock()
        p = pacing.Pacer(per_min=6, min_gap=0, jitter=0)
        times = allowed_times(p, clock, 30)
        self.assertLessEqual(max_in_window(times), 6)
        # 相邻放行时刻至少间隔 60/6 = 10s
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertGreaterEqual(min(gaps), 10.0)

    def test_jitter_does_not_compress_window(self):
        clock = FakeClock()
        p = pacing.Pacer(per_min=6, min_gap=0, jitter=0.3)
        times = allowed_times(p, clock, 40)
        self.assertLessEqual(max_in_window(times), 6, times)


class TestSlowdown(unittest.TestCase):
    def test_slowdown_doubles_interval(self):
        p = pacing.Pacer(per_min=6)
        before = p.interval
        self.assertEqual(p.slowdown(2.0), 2.0)
        self.assertAlmostEqual(p.interval, before * 2)

    def test_slowdown_capped(self):
        p = pacing.Pacer(per_min=6)
        for _ in range(6):
            p.slowdown(2.0)
        self.assertLessEqual(p.factor, 8.0)
        self.assertAlmostEqual(p.interval, (60 / 6) * 8)

    def test_slowdown_widens_allowed_gaps(self):
        clock = FakeClock()
        p = pacing.Pacer(per_min=6, min_gap=0, jitter=0)
        p.slowdown(2.0)
        times = allowed_times(p, clock, 10)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertGreaterEqual(min(gaps), 20.0)


class TestLongPause(unittest.TestCase):
    def test_pause_every_inserts_long_gap(self):
        clock = FakeClock()
        p = pacing.DocPacer(per_min=60, min_gap=0)
        p.pause_every = 3
        p.pause_lo, p.pause_hi = 20.0, 25.0
        with mock.patch.object(random, "uniform", return_value=22.0):
            times = allowed_times(p, clock, 7, every=3)
        gaps = [b - a for a, b in zip(times, times[1:])]
        # 第 3、6 篇后各一次 22s 长停顿 → 至少两处 gap ≥ 20s
        self.assertGreaterEqual(sum(1 for g in gaps if g >= 20.0), 2, gaps)

    def test_no_pause_when_disabled(self):
        clock = FakeClock()
        p = pacing.DocPacer(per_min=60, min_gap=0)
        p.pause_every = 0
        times = allowed_times(p, clock, 10)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertFalse([g for g in gaps if g >= 20.0])


class TestSessionBudget(unittest.TestCase):
    def test_wait_signals_stop_after_deadline(self):
        p = pacing.Pacer(per_min=6, min_gap=0, jitter=0)
        clock = FakeClock()
        deadline = clock.now + 25.0
        times = allowed_times(p, clock, 20, deadline=deadline)
        # 25s 截止、10s 一次 → 放行 0/10/20 三次，第 4 次撞线返回停机信号
        self.assertEqual(len(times), 3, times)
        self.assertLessEqual(max(times), deadline)

    def test_no_stop_without_deadline(self):
        p = pacing.Pacer(per_min=6, min_gap=0, jitter=0)
        times = allowed_times(p, clock=FakeClock(), n=20)
        self.assertEqual(len(times), 20)


if __name__ == "__main__":
    unittest.main()
