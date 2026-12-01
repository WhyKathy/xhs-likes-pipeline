"""把队列跑到空为止（一次性批量消费，不开 HTTP 服务）。

与 serve 内 WorkerThread 同一条路径（Pipeline.run_once），区别只是跑完就退出。
用法：python3 tools/run_batch.py [--limit N] [--headless]
"""

from __future__ import annotations

import argparse
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import pacing  # noqa: E402
from service.browser import BrowserFetch  # noqa: E402
from service.config import Config  # noqa: E402
from service.detail import SiteRestricted  # noqa: E402
from service.queue import Queue  # noqa: E402
from service.worker import Pipeline  # noqa: E402


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="run_batch",
        description="串行消费队列直到跑空；达到会话上限或风控时停机，作业留在队列可续跑。",
    )
    p.add_argument(
        "--limit", type=int, default=0, metavar="N",
        help="本轮最多处理 N 条，0 表示不限（默认 0）",
    )
    p.add_argument(
        "--headless", action="store_true",
        help="浏览器不弹窗（首次扫码登录时必须关掉此项）",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.limit < 0:
        log("--limit 不能为负数")
        return 2

    cfg = Config().ensure()
    queue = Queue(cfg.queue_db)
    fetcher = BrowserFetch(cfg.data_dir / "browser-profile", log, headless=args.headless)
    pipe = Pipeline(
        cfg, queue, enable_ocr=True, enable_llm=False, log=log,
        fetcher=fetcher, media_fallback=fetcher.fetch_image,
    )
    with fetcher.session() as available:
        if not available:
            log("Chrome 正在使用，等采集或详情任务结束后重试。")
            return 1
        return run_batch(pipe, queue, args.limit)


def run_batch(pipe: Pipeline, queue: Queue, limit: int) -> int:
    log(f"OCR  {'可用: ' + pipe.ocr_note if pipe.ocr_ok else '未启用/不可用: ' + pipe.ocr_note}")

    start = queue.stats()
    log(f"开始：{start}" + (f"（本次上限 {limit} 条）" if limit else ""))

    t0 = time.monotonic()
    n = 0
    idle = 0
    try:
        while idle < 2:
            if limit and n >= limit:
                log(f"达到上限 {limit} 条，停")
                break
            budget = pacing.session_budget_minutes()
            if budget and pacing.elapsed_minutes() >= budget:
                st = queue.stats()
                log(
                    f"已达单次会话上限 {budget:g} 分钟，停。本轮 {n} 条，"
                    f"剩余 {st.get('queued', 0)} 条；建议冷却 30 分钟后 "
                    f"续跑：python3 tools/run_batch.py"
                )
                break
            if not pipe.run_once():
                idle += 1
                time.sleep(1.5)
                continue
            idle = 0
            n += 1
            if n % 20 == 0:
                st = queue.stats()
                el = time.monotonic() - t0
                rate = el / n
                left = st.get("queued", 0)
                log(
                    f"进度 {st.get('done')}/{start.get('total')}  "
                    f"本轮 {n} 条 {el:.0f}s ({rate:.1f}s/条)  "
                    f"剩余 {left} 约 {left * rate / 60:.0f} 分钟  "
                    f"dead={st.get('dead')} failed={st.get('failed')}"
                )
    except SiteRestricted as e:
        log(f"风控中断：{e}")
        log("已停机。剩余作业原样留在队列，冷却（建议 30-60 分钟）后再跑即可。")
    except KeyboardInterrupt:
        log("收到中断")
    except Exception:
        log("异常退出：\n" + traceback.format_exc())
    finally:
        log(f"结束：处理 {n} 条，耗时 {(time.monotonic() - t0) / 60:.1f} 分钟")
        log(f"最终：{queue.stats()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
