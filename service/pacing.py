"""请求节奏：按速率上限控制，而不是按条目固定延时。

为什么要改掉"每篇之间随机停 1.5–3 秒"：实测一次 44 分钟、501 条的全量采集，
前 25 分钟 7.2 条/分钟，后 15 分钟涨到 16.2 条/分钟，随即被风控。涨的原因不是
间隔变短，而是**单条处理变快**——后段进入视频密集区，视频只有 1 个媒体、没有
OCR，3.7 秒就处理完，而"停 1.5–3 秒"这个下限被处理时间吞掉了。

结论：固定延时控制不了速率。速率 = 1/(延时 + 处理时间)，处理时间一降，速率就涨。
必须反过来：先定速率上限，再倒推该等多久。

两个通道分开算，因为它们的上限不同：
- 详情页导航（浏览器），默认 6 篇/分钟
- 图片直链（CDN），默认 25 张/分钟
图片那一路是完全独立的：一篇 18 图的笔记会在两秒内打 18 个请求，实测先被 403。

`slowdown()` 用于早期征兆：出现零星 403 或页面跳转时，把两条通道一起降速，
而不是等到明确被转到验证页才停。
"""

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
    """按"每分钟最多 N 次"限速，叠加抖动。

    与固定延时的区别：这里的间隔是从**上一次请求发出的时刻**算起，处理耗时
    自然抵掉等待，速率不会因为单条变快而失控。
    """

    def __init__(
        self,
        per_min: float,
        min_gap: float = 0.0,
        jitter: float = 0.3,
        name: str = "",
    ):
        self.per_min = per_min
        self.min_gap = min_gap
        self.jitter = jitter
        self.name = name
        self._next = 0.0
        self._factor = 1.0
        self._lock = threading.Lock()
        self._sent = 0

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
        """等到允许发出下一次请求，返回实际睡了多久。

        `deadline` 是可选的单会话截止时刻（monotonic）。到了截止点返回 -1
        作为停机信号，不推进发送计划、不睡眠；调用方据此停止消费。不传时
        行为与原来完全一致——这个参数只为让 AC-18 的会话预算能被判红。
        """
        iv = self.interval
        if iv <= 0:
            return -1.0 if self._expired(deadline) else 0.0
        with self._lock:
            now = time.monotonic()
            if self._expired(deadline, now):
                return -1.0
            target = max(now, self._next)
            # 抖动只往后推，绝不向前压缩间隔：向前抖会让连续几个短间隔
            # 把 60s 窗口塞进 7 次请求，直接突破 AC-18 的速率上限。
            self._next = target + iv + random.uniform(0, iv * self.jitter)
            if self._expired(deadline, target):
                return -1.0
            delay = target - now
            self._sent += 1
        if delay > 0:
            time.sleep(delay)
            return delay
        return 0.0

    @staticmethod
    def _expired(deadline: float | None, now: float | None = None) -> bool:
        return deadline is not None and (now if now is not None else time.monotonic()) >= deadline


class DocPacer(Pacer):
    """详情页导航：额外的"长停顿"。

    连续几十篇匀速请求本身就是一个形态特征——真实用户会隔一阵去干别的。
    每 `pause_every` 篇插一次几十秒的停顿，比把每条间隔拉长更省总时间，
    但对"持续匀速"这个特征破坏得更彻底。
    """

    def __init__(self, per_min: float, min_gap: float = 1.5, log=None):
        super().__init__(per_min=per_min, min_gap=min_gap, name="doc")
        self.log = log
        self.pause_every = int(_envf("XHS_PAUSE_EVERY", 18))
        self.pause_lo = _envf("XHS_PAUSE_MIN", 20)
        self.pause_hi = _envf("XHS_PAUSE_MAX", 60)
        self._n = 0

    def tick(self) -> None:
        """每次请求后调用：到点就长停顿一次。"""
        self._n += 1
        if not self.pause_every or self._n % self.pause_every:
            return
        d = random.uniform(self.pause_lo, self.pause_hi)
        if self.log:
            self.log(f"[pace] 长停顿 {d:.0f}s（每 {self.pause_every} 篇一次）")
        time.sleep(d)


# 两个通道的全局节奏。worker 与 browser/downloader 共用同一份，才能被统一降速。
DOC = DocPacer(
    per_min=_envf("XHS_NOTES_PER_MIN", 6),
    min_gap=_envf("XHS_MIN_GAP", 1.5),
)
IMG = Pacer(
    per_min=_envf("XHS_IMAGES_PER_MIN", 25),
    min_gap=_envf("XHS_MIN_IMG_GAP", 0.15),
    name="img",
)

# 本次会话的起始时刻，用于"跑多久就歇"的判断
SESSION_START = time.monotonic()


def elapsed_minutes() -> float:
    return (time.monotonic() - SESSION_START) / 60.0


def session_budget_minutes() -> float:
    """单次连续采集上限，0 表示不限。默认 25 分钟。

    实测 44 分钟连续跑 501 条之后被风控；分段落跑，每段之间歇几分钟，
    比一口气跑完更稳。
    """
    return _envf("XHS_SESSION_MINUTES", 25)


def slowdown(factor: float = 2.0) -> tuple[float, float]:
    """两条通道一起降速，返回新的倍率。"""
    return DOC.slowdown(factor), IMG.slowdown(factor)


def describe() -> str:
    return (
        f"详情页 {DOC.per_min:g} 篇/分钟（间隔 ≥{DOC.interval:.1f}s，倍率 {DOC.factor:g}）| "
        f"图片 {IMG.per_min:g} 张/分钟（间隔 ≥{IMG.interval:.1f}s，倍率 {IMG.factor:g}）| "
        f"每 {DOC.pause_every} 篇长停顿 {DOC.pause_lo:g}–{DOC.pause_hi:g}s"
    )
