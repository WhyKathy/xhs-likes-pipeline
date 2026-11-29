"""给已经落盘的笔记补 OCR。

图片在本地，不需要再访问小红书——只读 images/、写 ocr_text.md 和 meta 里的
pipeline_version。用于两种情况：
  1. 之前没装 OCR，已有的一批只有正文和图片
  2. 换了 OCR 引擎想重跑

不改 source_status：OCR 缺失是环境问题，不是这篇笔记的缺陷。
用法：python3 tools/backfill_ocr.py [--limit N]
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import ocr, store  # noqa: E402
from service.config import Config  # noqa: E402


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="backfill_ocr",
        description="扫描本地 raw/ 下缺 ocr_text.md 的图文笔记并补 OCR，不访问站点。",
    )
    p.add_argument(
        "--limit", type=int, default=0, metavar="N",
        help="本轮最多补 N 篇，0 表示不限（默认 0）",
    )
    return p.parse_args(argv)


def retag(version: str, backend: str) -> str:
    """把 pipeline_version 里的 ocr=xxx 换成当前后端，其余段原样保留。"""
    parts = [p for p in (version or "").split(";") if p]
    if not parts:
        return f"0.1.0;ocr={backend}"
    out = []
    seen = False
    for p in parts:
        if p.startswith("ocr="):
            out.append(f"ocr={backend}")
            seen = True
        else:
            out.append(p)
    if not seen:
        out.append(f"ocr={backend}")
    return ";".join(out)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.limit < 0:
        log("--limit 不能为负数")
        return 2

    cfg = Config().ensure()
    ok, why = ocr.status()
    log(f"OCR 后端：{ocr.backend()}（{why}）")
    if not ok:
        return 1

    root = cfg.raw_dir
    todo = []
    for d in sorted(root.glob("note_*")):
        nid = d.name[len("note_"):]
        meta = store.read_meta(root, nid)
        if not meta:
            continue
        if meta.get("note_type") == "video":
            continue
        media = meta.get("media") or []
        if not media:
            continue
        if (d / "ocr_text.md").exists():
            continue
        todo.append((nid, meta))
    if args.limit:
        todo = todo[:args.limit]

    log(f"待补 {len(todo)} 篇")
    done = 0
    empty = 0
    failed = 0
    t0 = time.monotonic()
    for i, (nid, meta) in enumerate(todo, 1):
        items = sorted(meta["media"], key=lambda m: m.get("ocr_order") or 0)
        paths = [root / f"note_{nid}" / m["file"] for m in items]
        paths = [p for p in paths if p.exists()]
        if not paths:
            failed += 1
            log(f"  {nid} 图片文件缺失，跳过")
            continue
        blocks, note = ocr.run(paths)
        written = store.write_ocr_text(root, nid, blocks)
        if note:
            failed += 1
            log(f"  {nid} OCR 报错：{note[:60]}")
        elif written == 0:
            empty += 1
        else:
            done += 1

        # pipeline_version 记下这批是用哪套引擎补的
        meta["pipeline_version"] = retag(meta.get("pipeline_version", ""), ocr.backend())
        store.write_meta(root, nid, meta)

        if i % 20 == 0:
            el = time.monotonic() - t0
            log(f"进度 {i}/{len(todo)}  {el:.0f}s ({el / i:.2f}s/条)")

    log(f"完成：有文字 {done}，纯图片无文字 {empty}，失败 {failed}，耗时 {(time.monotonic() - t0) / 60:.1f} 分钟")
    return 0


if __name__ == "__main__":
    sys.exit(main())
