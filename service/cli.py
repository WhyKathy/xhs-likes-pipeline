"""命令行入口。

    python -m service serve      # 启动服务（默认）
    python -m service doctor     # 环境自检
    python -m service stats      # 队列统计
    python -m service dead       # 列出失效条目
    python -m service revive     # 重新排队失效条目
    python -m service reparse    # 用存档 HTML 重新解析（改了解析规则后回填）
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path

from . import __version__, classifier, detail, ocr, store
from .config import APP_ID, Config, load_or_create_token, pick_port, save_port
from .httpapi import create_server, serve_in_thread
from .queue import Queue
from .worker import Pipeline, WorkerThread


def _log(msg: str) -> None:
    print(msg, flush=True)


def _banner(cfg: Config, port: int) -> None:
    print()
    print(f"  {APP_ID} v{__version__}")
    print(f"  接口      http://127.0.0.1:{port}")
    print(f"  数据目录  {cfg.data_dir}")
    print(f"  配对 token 已写入 {cfg.runtime_file}")
    print()
    print("  下一步：浏览器装好油猴脚本后打开小红书「赞过」页，脚本会自动配对。")
    print("  手动排查： curl -s http://127.0.0.1:%d/ping" % port)
    print("  Ctrl-C 停止")
    print()


# ---------------------------------------------------------------- serve


def cmd_serve(args) -> int:
    cfg = Config().ensure()
    load_or_create_token(cfg)
    queue = Queue(cfg.queue_db)

    pipe = Pipeline(
        cfg,
        queue,
        backoff=tuple(args.backoff),
        enable_ocr=not args.no_ocr,
        enable_llm=not args.no_llm,
        log=_log,
    )

    print(
        f"[init] OCR  {'可用' if pipe.ocr_ok else '未启用/不可用: ' + pipe.ocr_note}",
        flush=True,
    )
    print(
        f"[init] LLM  {'已配置 ' + pipe.llm_cfg.model if pipe.llm_cfg.configured else '未配置（分类建议留空，标 low）'}",
        flush=True,
    )

    port = pick_port(preferred=args.port)
    httpd = create_server(cfg, queue, args.host, port, verbose=args.verbose)
    # 端口确定后写一次；脚本靠这个文件里的 token 配对，写晚了也没关系，
    # 因为 /ping 本身就会返回 token。
    save_port(cfg, port)
    serve_in_thread(httpd)

    worker = WorkerThread(pipe, poll_interval=args.poll, log=_log)
    worker.start()

    _banner(cfg, port)

    stop = threading.Event()

    def _sig(_signo, _frame):
        stop.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    try:
        while not stop.is_set():
            stop.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        print("\n[shutdown] 停止接收新请求…", flush=True)
        httpd.shutdown()
        worker.stop()
        worker.join(timeout=5)
        print(f"[shutdown] 本次处理 {worker.processed} 条；队列残留 {queue.stats()}", flush=True)
    return 0


# ---------------------------------------------------------------- 运维


def cmd_stats(args) -> int:
    cfg = Config().ensure()
    queue = Queue(cfg.queue_db)
    print(json.dumps(queue.stats(), ensure_ascii=False, indent=2))
    return 0


def cmd_dead(args) -> int:
    cfg = Config().ensure()
    queue = Queue(cfg.queue_db)
    rows = queue.list_by_status("dead", limit=args.limit)
    if not rows:
        print("没有失效条目。")
        return 0
    for r in rows:
        print(f"{r['note_id']}  {r['last_error']}")
        print(f"  {r['source_url']}")
    print(f"\n共 {len(rows)} 条。重新排队： python -m service revive")
    return 0


def cmd_revive(args) -> int:
    cfg = Config().ensure()
    queue = Queue(cfg.queue_db)
    n = queue.revive(args.note_ids or None)
    print(f"已重新排队 {n} 条。")
    return 0


def cmd_doctor(args) -> int:
    cfg = Config().ensure()
    print(f"版本        {__version__}")
    print(f"Python      {sys.version.split()[0]}")
    print(f"数据目录    {cfg.data_dir}")

    # 写权限：不是"目录存在"就算过，要真写一个文件
    probe = cfg.state_dir / ".probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        print("写权限      ok")
    except OSError as e:
        print(f"写权限      失败: {e}")

    ok, why = ocr.status()
    print(f"OCR         {'可用' if ok else '不可用: ' + why}")

    llm = classifier.load_config(cfg.state_dir)
    print(f"LLM         {llm.model if llm.configured else '未配置（分类建议将为空）'}")

    try:
        port = pick_port(preferred=args.port)
        print(f"端口        {port} 可用")
    except RuntimeError as e:
        print(f"端口        {e}")

    q = Queue(cfg.queue_db)
    print(f"队列        {q.stats()}")

    raws = list(cfg.raw_dir.glob("note_*")) if cfg.raw_dir.exists() else []
    print(f"已采集      {len(raws)} 篇")

    token = load_or_create_token(cfg)
    print(f"配对 token  {token[:8]}…（完整值见 {cfg.runtime_file}）")
    return 0


def cmd_reparse(args) -> int:
    """用存档 HTML 重新解析。

    这是 detail.html.gz 存在的唯一理由：解析规则一改（小红书改字段、我们改归一逻辑），
    可以直接回填，不必重新请求一遍站点。
    """
    cfg = Config().ensure()
    pipe = Pipeline(cfg, Queue(cfg.queue_db), enable_ocr=False, enable_llm=False, log=_log)

    dirs = sorted(p for p in cfg.raw_dir.glob("note_*") if p.is_dir())
    changed, failed, skipped = 0, 0, 0
    for d in dirs:
        note_id = d.name[len("note_") :]
        html = store.read_archived_html(cfg.raw_dir, note_id)
        if not html:
            skipped += 1
            continue
        try:
            parsed = detail.parse_detail(html, note_id)
        except detail.DetailError as e:
            print(f"  {note_id} 解析失败: {e}")
            failed += 1
            continue

        old = store.read_meta(cfg.raw_dir, note_id) or {}
        meta = store.new_meta(
            note_id, old.get("source_url", ""), old.get("capture_via", "xhr"), pipe.capability_tag()
        )
        meta.update(
            {
                "title": parsed["title"],
                "tags": parsed["tags"],
                "author_nickname": parsed["author_nickname"],
                "note_type": parsed["note_type"],
                "publish_time": parsed["publish_time"],
                "like_count": parsed["like_count"],
                "collect_count": parsed["collect_count"],
                "comment_count": parsed["comment_count"],
                "image_count": old.get("image_count", 0),
                "content_hash": store.content_hash(parsed["title"], parsed["desc"]),
                "source_status": old.get("source_status", "ok"),
                "media": old.get("media", []),
                # 上一轮的系统建议保留：重解析不等于要重跑 LLM
                "system_suggest_category": old.get("system_suggest_category", ""),
                "system_suggest_confidence": old.get("system_suggest_confidence", "low"),
                "system_suggest_model": old.get("system_suggest_model", ""),
                "system_suggest_at": old.get("system_suggest_at", ""),
                "capture_time": old.get("capture_time", meta["capture_time"]),
            }
        )
        meta = store.merge_preserving_human(old, meta)
        store.write_raw_text(cfg.raw_dir, note_id, parsed["title"], parsed["desc"])
        store.write_meta(cfg.raw_dir, note_id, meta)
        changed += 1

    print(f"\n重解析完成：更新 {changed} 篇，失败 {failed} 篇，无存档跳过 {skipped} 篇。")
    return 0


# ---------------------------------------------------------------- 入口


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="service", description="小红书点赞采集流水线 · 本地服务")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", help="启动服务（默认）")
    s.add_argument("--host", default="127.0.0.1", help="默认只绑本机回环，不要改成 0.0.0.0")
    s.add_argument("--port", type=int, default=None, help="指定端口，默认在 27180–27185 里挑")
    s.add_argument("--poll", type=float, default=1.0, help="队列空转轮询间隔（秒）")
    s.add_argument("--no-ocr", action="store_true", help="关闭 OCR")
    s.add_argument("--no-llm", action="store_true", help="关闭 LLM 分类")
    s.add_argument(
        "--backoff",
        type=float,
        nargs="*",
        default=[5, 15, 45],
        help="详情请求退避秒数，例如 --backoff 0 0 0 用于调试",
    )
    s.add_argument("-v", "--verbose", action="store_true", help="打印每个请求")
    s.set_defaults(func=cmd_serve)

    d = sub.add_parser("doctor", help="环境自检")
    d.add_argument("--port", type=int, default=None)
    d.set_defaults(func=cmd_doctor)

    st = sub.add_parser("stats", help="队列统计")
    st.set_defaults(func=cmd_stats)

    de = sub.add_parser("dead", help="列出失效条目")
    de.add_argument("--limit", type=int, default=50)
    de.set_defaults(func=cmd_dead)

    rv = sub.add_parser("revive", help="重新排队失效条目")
    rv.add_argument("note_ids", nargs="*", help="指定 note_id；留空表示全部")
    rv.set_defaults(func=cmd_revive)

    rp = sub.add_parser("reparse", help="用存档 HTML 重新解析")
    rp.set_defaults(func=cmd_reparse)

    args = p.parse_args(argv)
    if not getattr(args, "cmd", None):
        args = p.parse_args(["serve"] + (argv or []))
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
