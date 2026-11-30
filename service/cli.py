"""命令行入口。

    python -m service serve      # 启动服务（默认）
    python -m service doctor     # 环境自检
    python -m service stats      # 队列统计
    python -m service dead       # 列出失效条目
    python -m service revive     # 重新排队失效条目
    python -m service refetch    # 重新排队「已完成但媒体没落全」的条目
    python -m service reparse    # 用存档 HTML 重新解析（改了解析规则后回填）
    python -m service probe URL  # 匿名抓一条笔记，诊断卡在哪一步（不写数据）
    python -m service capture    # 开浏览器扫码登录，自动采集赞过页
    python -m service db import  # 把 data/raw 导入源数据库（可重复执行）
    python -m service db show ID # 看单篇原文与字段
    python -m service select     # 勾选哪些大类汇总进知识库
    python -m service summary build --vault PATH --apply  # 把正文草稿组装进知识库
    python -m service run --all --vault PATH  # 一条命令跑完：入库→分类→分包→写稿→入库
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import unicodedata
from pathlib import Path

from . import __version__, classifier, detail, library, ocr, pipeline, selection, siwc, store, summary, term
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
    print("  下一步：另开一个终端跑 python3 -m service capture，浏览器会自己打开赞过页。")
    print("  手动排查： curl -s http://127.0.0.1:%d/ping" % port)
    print("  Ctrl-C 停止")
    print()


# ---------------------------------------------------------------- serve


def cmd_serve(args) -> int:
    cfg = Config().ensure()
    load_or_create_token(cfg)
    queue = Queue(cfg.queue_db)

    fetcher = None
    if not args.no_browser:
        # 默认走浏览器。原因不是偏好而是事实：匿名 GET 带 token 只能拿到一个
        # 没有 note 数据的壳（实测 806 条里绝大多数），正文是登录后服务端才渲染的。
        # 默认关掉浏览器等于默认让队列空转并把每条都判成 invalid——这个坑已经
        # 踩过一次，所以把安全的那条设为默认。
        from .browser import BrowserFetch

        fetcher = BrowserFetch(cfg.data_dir / "browser-profile", _log, headless=args.headless)

    pipe = Pipeline(
        cfg,
        queue,
        backoff=tuple(args.backoff),
        enable_ocr=not args.no_ocr,
        enable_llm=not args.no_llm,
        log=_log,
        fetcher=fetcher,
        # 同一个浏览器上下文兼顾图片 403 降级：页面里 fetch 的指纹与 cookie
        # 都是登录态的，裸连接 403 时能接上，不必另起一套凭证处理。
        media_fallback=fetcher.fetch_image if fetcher is not None else None,
    )

    print(
        f"[init] OCR  {'可用' if pipe.ocr_ok else '未启用/不可用: ' + pipe.ocr_note}",
        flush=True,
    )
    print(
        f"[init] LLM  {'已配置 ' + pipe.llm_cfg.model if pipe.llm_cfg.configured else '未配置（分类建议留空，标 low）'}",
        flush=True,
    )
    print(
        f"[init] 抓取 {'浏览器上下文（复用已登录 profile）' if fetcher else '匿名 HTTP（拿不到正文，仅排查用）'}",
        flush=True,
    )

    port = pick_port(preferred=args.port)
    httpd = create_server(cfg, queue, args.host, port, verbose=args.verbose)
    # 端口确定后写一次；采集端靠这个文件里的 token 配对，写晚了也没关系，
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
        if fetcher is not None:
            fetcher.close()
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


def cmd_refetch(args) -> int:
    """把「队列说完成了、落盘其实不完整」的作业重新排队。

    为什么要这个命令：数据缺口有两种来源——请求失败（队列里看得见，failed/dead）
    和请求成功但内容没落全（partial + 媒体为 0）。后者在统计里只表现为一个
    partial 计数，没人知道具体是哪几篇、也不知道该补哪几篇。这个命令把
    "缺什么"翻译成"重排哪几条"，跑完一轮队列就自愈了。

    判据只有一个：store.is_done()。它是全项目对"这篇齐不齐"的唯一口径，
    别再另写一套——口径一多，就会出现"报表说齐了、磁盘上空着"。
    """
    cfg = Config().ensure()
    queue = Queue(cfg.queue_db)
    ids = queue.done_ids()
    need = [nid for nid in ids if not store.is_done(cfg.raw_dir, nid)]
    if not need:
        print(f"已完成 {len(ids)} 条，没有发现不完整的条目。")
        return 0
    n = queue.reopen(need)
    print(f"扫描 {len(ids)} 条已完成作业，发现 {len(need)} 条不完整（媒体未落全/占位 meta）。")
    print(f"已重新排队 {n} 条。接着跑： python3 -m service serve")
    for nid in need[:10]:
        print(f"  {nid}")
    if len(need) > 10:
        print(f"  …… 另有 {len(need) - 10} 条")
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
    if llm.mode == "chatgpt":
        st = siwc.status(cfg.state_dir)
        state = "已登录" if st["logged_in"] else "未登录，跑 python3 -m service llm login"
        print(f"LLM         chatgpt 模式｜{state}｜模型 {llm.model or '未指定'}")
    else:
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


def cmd_probe(args) -> int:
    """匿名抓一次详情页，报告它到底卡在哪一步。

    这一步不写任何数据、不碰队列，纯诊断。存在的理由：整个方案有一个前提没验证过——
    带 xsec_token 的详情页，一个没有任何 cookie 的客户端能不能打开。
    用浏览器无痕窗口人工观察是主观的，还容易被"页面上有登录按钮"误导；
    这里直接把响应拆开看结构。
    """
    text = args.url or args.note_id or ""
    if not text.strip():
        print("用法：python -m service probe '<笔记链接或分享文案>'")
        return 2

    try:
        note_id, token, source = detail.split_url(text)
    except ValueError as e:
        print(f"链接解析失败：{e}")
        return 2

    print(f"note_id    {note_id}")
    print(f"token      {token[:12] + '…' if len(token) > 12 else (token or '（缺失）')}")
    if not token:
        print(
            "\n缺 xsec_token。这是「赞过列表卡片 href」的常见形态——token 只在页面\n"
            "自己发出的接口响应里，后端无法自己补出来。"
        )
        return 1

    url = detail.build_url(note_id, token, source)
    print(f"请求       {url}\n")

    try:
        html = detail.fetch_html(url, timeout=args.timeout)
    except detail.DetailError as e:
        print(f"HTTP 失败  {e}（retryable={e.retryable}）")
        return 1

    if args.dump:
        Path(args.dump).write_text(html, encoding="utf-8")
        print(f"HTML 已存到 {args.dump}（{len(html)} 字符）\n")

    r = detail.diagnose(html, note_id)
    mark = {"ok": "✓", "unavailable": "✗", "login_required": "✗", "no_state": "✗", "parse_failed": "✗"}

    print(f"{mark.get(r['verdict'], '?')} 结论：{r['verdict']}　{r['detail']}")

    p = r["parsed"]
    if p:
        print()
        print(f"  标题    {p['title'] or '（空）'}")
        print(f"  作者    {p['author_nickname'] or '（空）'}　类型 {p['note_type']}")
        print(f"  正文    {len(p['desc'])} 字")
        print(f"  图片    {len(p['images'])} 张")
        print(f"  互动    赞 {p['like_count']} / 藏 {p['collect_count']} / 评 {p['comment_count']}")
        print()
        print("  → 匿名可取。后端这套取数路径成立，M0' 可以过。")
        return 0

    print()
    how = {
        "unavailable": "→ 笔记本身不可浏览（删除/私密/token 过期）。这不是架构问题，"
        "换一条新鲜的、你能在浏览器里正常打开且未登录也能看到的链接重试。",
        "login_required": "→ 匿名打不开，需要登录态。后端就不能裸 GET 了，"
        "要么正文改由浏览器侧取（凭证不出浏览器），要么接受本机服务持有 cookie。"
        "这是架构决择，先别改代码。",
        "no_state": "→ 没拿到内嵌状态。可能是被风控拦、被重定向到验证页，或前端改版。"
        "加 --dump 存下 HTML 看一眼再判断。",
        "parse_failed": "→ 拿到 state 但解析不出 note 节点。多半是字段改名/结构变了，"
        "加 --dump 存 HTML，改 detail.parse_detail 即可，不用重新抓站。",
        "empty": "→ 响应为空，通常是网络或拦截。",
    }
    print("  " + how.get(r["verdict"], ""))
    return 1


def cmd_capture(args) -> int:
    """开一个真实 Chrome，扫码登录后自动进赞过页往下采集。

    只读页面自己发出的响应，不构造业务请求、不复现签名。
    登录态存在 data/browser-profile/，只能由用户自己扫码建立，之后的会话复用。
    """
    from .browser import Capturer

    cfg = Config().ensure()
    cap = Capturer(
        cfg,
        log=_log,
        max_rounds=args.max_rounds,
        idle_limit=args.idle,
        keep_open=args.keep_open,
    )
    return cap.run()


# ---------------------------------------------------------------- db


def _open_lib(cfg: Config):
    """只读打开库；不存在时给一句能照做的提示，而不是抛栈。"""
    try:
        return library.open_db(cfg.library_db, readonly=True)
    except FileNotFoundError as e:
        print(f"✗ {e}")
        return None


def cmd_db_import(args) -> int:
    cfg = Config().ensure()
    st = library.import_notes(
        cfg.raw_dir, cfg.library_db, rebuild=args.rebuild, log=_log if not args.quiet else None
    )
    print(
        f"扫描 {st['scanned']} 条｜导入 {st['imported']}｜未变跳过 {st['skipped']}｜"
        f"排除 {st['excluded']}（非 ok/partial）"
    )
    print(f"库内共 {st['total']} 条 → {cfg.library_db}")
    return 0


def cmd_db_show(args) -> int:
    cfg = Config().ensure()
    conn = _open_lib(cfg)
    if conn is None:
        return 2
    try:
        row = library.show(conn, args.note_id.strip().lower())
    finally:
        conn.close()
    if row is None:
        print(f"✗ 库里没有 {args.note_id}")
        print("  确认 note_id 完整（24 位），或用 db search 找")
        return 1

    print(f"{row['note_id']}  {row['title']}")
    print(f"  作者 {row['author'] or '—'}｜类型 {row['note_type'] or '—'}")
    print(f"  采集 {row['capture_time'] or '—'}｜发布 {row['publish_time'] or '—'}")
    further = "是" if row["need_further_process"] else "否"
    print(f"  状态 {row['source_status']}｜复核 {row['review_status']}｜需进一步处理 {further}")
    sug = row["suggest_category"] or "—"
    conf = row["suggest_confidence"] or "—"
    print(f"  分类 建议 {sug}（{conf}）→ 人工 {row['final_category'] or '—'}")
    if row["tags"]:
        print(f"  话题 {' / '.join(row['tags'])}")
    if row["topics"]:
        print(f"  主题 {' 、 '.join(row['topics'])}")
    print(
        f"  互动 赞 {row['like_count']}｜藏 {row['collect_count']}｜评 {row['comment_count']}"
        f"｜图 {row['image_count']}"
    )
    print(f"  媒体 {len(row['media'])} 个文件，目录 {row['media_dir']}")
    print(f"  来源 {row['source_url'] or '—'}")

    def dump(label: str, text: str | None, full: bool) -> None:
        if not text:
            print(f"\n{label}：（空）")
            return
        body = text if full else text[:400]
        print(f"\n{label}（{len(text)} 字）")
        print(body + ("" if full or len(text) <= 400 else "\n…（用 --full 看全文）"))

    dump("正文", row["raw_text"], args.full)
    dump("OCR", row["ocr_text"], args.full)
    dump("评论", row["comments_text"], args.full)
    return 0


def cmd_db_search(args) -> int:
    cfg = Config().ensure()
    conn = _open_lib(cfg)
    if conn is None:
        return 2
    try:
        rows = library.search(conn, args.keyword, limit=args.limit)
    finally:
        conn.close()
    if not rows:
        print(f"没有命中「{args.keyword}」。")
        return 0
    mode = "全文索引" if len(args.keyword.strip()) >= 3 else "LIKE 全表扫（关键词不足 3 字）"
    print(f"命中 {len(rows)} 条（{mode}）：\n")
    for r in rows:
        print(f"{r['note_id']}  {r['title'][:48]}")
        print(f"  {r['final_category'] or '—'}｜{r['capture_time'] or '—'}")
        if r["snippet"]:
            print(f"  {r['snippet']}")
    return 0


def cmd_db_sql(args) -> int:
    cfg = Config().ensure()
    conn = _open_lib(cfg)
    if conn is None:
        return 2
    try:
        cols, rows = library.run_sql(conn, args.sql, limit=args.limit)
    except FileNotFoundError as e:
        print(f"✗ {e}")
        return 2
    except ValueError as e:
        print(f"✗ {e}")
        return 2
    except Exception as e:  # sqlite3.OperationalError：查询本身写错了
        print(f"✗ SQL 执行失败：{e}")
        return 2
    finally:
        conn.close()
    if not rows:
        print("（0 行）")
        return 0
    print(" | ".join(cols))
    print("-+-".join("-" * min(len(c), 24) for c in cols))
    for r in rows:
        print(" | ".join(str(r[c])[:60].replace("\n", " ") for c in cols))
    print(f"\n共 {len(rows)} 行（上限 {args.limit}）")
    return 0


def cmd_db_stats(args) -> int:
    cfg = Config().ensure()
    conn = _open_lib(cfg)
    if conn is None:
        return 2
    try:
        st = library.stats(conn)
    finally:
        conn.close()
    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0


def cmd_select(args) -> int:
    cfg = Config().ensure()
    derived = cfg.data_dir / "derived"
    path = Path(args.file) if args.file else derived / "selection.csv"
    rows = selection.load(path)
    rows, added = selection.refresh(rows, derived / "plan.json")
    if not rows:
        print(f"✗ 清单为空且没有汇总计划可依：{path}")
        print("  先跑： python3 tools/kb_build.py plan")
        return 2

    if args.list:
        _print_selection(rows)
        return 0

    if args.all and args.none:
        print("✗ --all 与 --none 只能选一个")
        return 2

    if args.all or args.none:
        for r in rows:
            r["入库"] = selection.YES if args.all else selection.NO
    elif args.set is not None:
        cats = {c for c in re.split(r"[,，、\s]+", args.set) if c}
        known = {(r.get("大类") or "").strip() for r in rows}
        unknown = cats - known
        if unknown:
            print(f"✗ 清单里没有这些大类：{'、'.join(sorted(unknown))}")
            print(f"  可选：{'、'.join(sorted(known))}")
            return 2
        for r in rows:
            r["入库"] = selection.YES if (r.get("大类") or "").strip() in cats else selection.NO
    else:
        print(f"逐行勾选（清单：{path}）\n")
        rows = selection.run_interactive(rows)
        print()

    selection.save(path, rows)
    if added:
        print(f"新增 {len(added)} 个大类（默认不选）：{'、'.join(added)}")
    _print_selection(rows)
    print(f"\n已写入 {path}")
    picked = selection.selected(rows)
    if picked:
        print(f"已勾选 {len(picked)} 个：{'、'.join(sorted(picked))}")
        print("下一步： python3 -m service summary build --vault <知识库目录>")
    else:
        print("提示：一个大类都没选，汇总时不会写任何文件。")
    return 0


def _dw(s: str) -> int:
    """显示宽度：中文算两格，否则表格对不齐。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _pad(s: str, width: int) -> str:
    return s + " " * max(0, width - _dw(s))


def _print_selection(rows: list[dict]) -> None:
    yes = selection.selected(rows)
    print(f"{_pad('大类', 20)}{'条数':>6}{'主题':>5}  入库")
    print("-" * 44)
    for r in rows:
        cat = (r.get("大类") or "").strip()
        if not cat:
            continue
        mark = "是" if cat in yes else "—"
        print(f"{_pad(cat, 20)}{r.get('条数') or '?':>6}{r.get('主题数') or '?':>5}  {mark}")
    print(f"\n共 {len(rows)} 个大类，选 {len(yes)} 个")


def cmd_llm_login(args) -> int:
    cfg = Config().ensure()
    try:
        if getattr(args, "callback_url", None):
            st = siwc.login_from_callback(cfg.state_dir, args.callback_url)
        else:
            st = siwc.login(cfg.state_dir, open_browser=not args.no_browser,
                            wait=args.wait)
    except siwc.SIWCError as e:
        print(f"✗ {e}")
        return 1
    if st is None:
        print("授权地址已生成并保存在本机；完成浏览器授权后，")
        print("把地址栏的完整地址用 --callback-url 贴回来即可完成登录。")
        return 0
    print(f"已登录｜套餐额度：{'可用' if st['plan_allowed'] else '未授权'}")
    print(f"凭据：{st['path']}（权限 0600，不进仓库）")
    if not st["model"]:
        print("下一步：python3 -m service llm models 查模型，再设 PIPE_LLM_MODEL")
    return 0


def cmd_llm_models(args) -> int:
    cfg = Config().ensure()
    try:
        models = siwc.list_models(cfg.state_dir)
    except siwc.SIWCError as e:
        print(f"✗ {e}")
        return 1
    if not models:
        print("这个账号没有可用的模型。")
        return 1
    for slug, name in models:
        print(f"{slug}\t{name}")
    print(f"\n共 {len(models)} 个。设置 PIPE_LLM_MODEL=<slug> 后重跑 --from 4。")
    return 0


def cmd_llm_status(args) -> int:
    cfg = Config().ensure()
    llm = classifier.load_config(cfg.state_dir)
    st = siwc.status(cfg.state_dir)
    print(f"模式        {llm.mode}")
    print(f"登录        {'已登录' if st['logged_in'] else '未登录'}")
    print(f"套餐额度    {'可用' if st['plan_allowed'] else '未授权'}")
    print(f"模型        {llm.model or '未指定'}")
    print(f"凭据        {st['path']}")
    return 0


def cmd_run(args) -> int:
    vault = args.vault or os.environ.get("XHS_VAULT")
    report = term.Reporter()
    if not vault:
        report.error("未指定知识库根目录：加 --vault <path>，或设环境变量 XHS_VAULT")
        return 2
    if not 0 <= args.from_step <= 5:
        report.error("--from 只接受 0–5")
        return 2
    try:
        pipeline.run_all(
            vault, dry_run=args.dry_run, all_cats=args.all,
            from_step=args.from_step, rebuild=args.rebuild, reporter=report,
        )
    except pipeline.PipelineError as e:
        report.error(str(e))
        return 1
    return 0


def cmd_summary_build(args) -> int:
    cfg = Config().ensure()
    vault = args.vault or os.environ.get("XHS_VAULT")
    if not vault:
        print("✗ 未指定知识库根目录：加 --vault <path>，或设环境变量 XHS_VAULT")
        return 2
    if not Path(vault).is_dir():
        print(f"✗ 知识库根目录不存在：{vault}")
        return 2

    derived = cfg.data_dir / "derived"
    plan = derived / "plan.json"
    if not plan.exists():
        print(f"✗ 缺少汇总计划：{plan}")
        print("  先跑： python3 tools/kb_build.py plan")
        return 2

    sel_file = derived / "selection.csv"
    allowed = None if args.all_cats else selection.selected(selection.load(sel_file))
    if allowed is not None and not allowed and not sel_file.exists():
        print(f"✗ 缺少勾选清单：{sel_file}")
        print("  先定哪些大类入库： python3 -m service select")
        return 2

    res = summary.build_all(
        plan,
        derived / "drafts",
        Path(vault),
        cfg.state_dir / "summary_state.json",
        dry_run=not args.apply,
        only=args.only,
        allowed=allowed,
    )

    mode = "预演（不写盘）" if res["dry_run"] else "已写入"
    print(f"[summary] {mode}｜知识库 {vault}")
    if allowed is not None:
        print(f"  按勾选清单执行，已选 {len(allowed)} 个大类" if allowed else "  勾选清单里没有选中的大类")
    if res["counts"]:
        parts = " / ".join(f"{k} {v}" for k, v in sorted(res["counts"].items()))
        print(f"  {parts}")
    for key, action, path in res["details"]:
        print(f"  {action:14s} {key}")
    if res["unselected"]:
        print(f"  未勾选跳过（{len(res['unselected'])} 个主题）")
    if res["no_draft"]:
        print(f"  无草稿跳过（{len(res['no_draft'])}）：")
        for k in res["no_draft"]:
            print(f"    {k}")
    if res["conflicts"]:
        print(f"  冲突（{len(res['conflicts'])}，未覆盖）：")
        for k, why in res["conflicts"]:
            print(f"    {k}：{why}")
    if res["dry_run"]:
        print("  写盘要显式加 --apply")
    return 0 if not res["conflicts"] else 1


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
    s.add_argument(
        "--no-browser",
        action="store_true",
        help="不用浏览器上下文，改回匿名抓取（实测拿不到正文，只用于排查问题）",
    )
    s.add_argument("--headless", action="store_true", help="抓取用的浏览器不显示窗口")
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

    rf = sub.add_parser("refetch", help="把不完整的已完成条目重新排队（补媒体缺口）")
    rf.set_defaults(func=cmd_refetch)

    rp = sub.add_parser("reparse", help="用存档 HTML 重新解析")
    rp.set_defaults(func=cmd_reparse)

    pb = sub.add_parser("probe", help="匿名抓一条笔记，诊断它卡在哪一步（不写数据）")
    pb.add_argument("url", nargs="?", help="笔记链接或 APP 分享文案（整段粘贴即可）")
    pb.add_argument("--note-id", dest="note_id", default="", help="直接给 note_id（仍需 --url 带 token）")
    pb.add_argument("--timeout", type=float, default=20.0)
    pb.add_argument("--dump", default="", help="把 HTML 存到指定路径，便于比对改版")
    pb.set_defaults(func=cmd_probe)

    cp = sub.add_parser("capture", help="开浏览器扫码登录，自动采集赞过页（需先启动 serve）")
    cp.add_argument("--max-rounds", type=int, default=400, help="最多下滑多少轮")
    cp.add_argument("--idle", type=int, default=3, help="连续多少轮没有新条目算到底")
    cp.add_argument("--keep-open", action="store_true", help="结束时保留浏览器窗口，便于人工核对")
    cp.set_defaults(func=cmd_capture)

    db = sub.add_parser("db", help="源数据库：导入与查询")
    dbs = db.add_subparsers(dest="db_cmd", required=True)

    dbi = dbs.add_parser("import", help="把 data/raw 导入库（可重复执行，幂等）")
    dbi.add_argument("--rebuild", action="store_true", help="清空后整库重建")
    dbi.add_argument("-q", "--quiet", action="store_true", help="不打印提交进度")
    dbi.set_defaults(func=cmd_db_import)

    dbh = dbs.add_parser("show", help="看单篇原文与字段")
    dbh.add_argument("note_id")
    dbh.add_argument("--full", action="store_true", help="输出正文 / OCR / 评论全文")
    dbh.set_defaults(func=cmd_db_show)

    dbsr = dbs.add_parser("search", help="关键词检索（≥3 字走全文索引，<3 字走 LIKE）")
    dbsr.add_argument("keyword")
    dbsr.add_argument("--limit", type=int, default=20)
    dbsr.set_defaults(func=cmd_db_search)

    dbsq = dbs.add_parser("sql", help="只读 SQL 查询")
    dbsq.add_argument("sql")
    dbsq.add_argument("--limit", type=int, default=50)
    dbsq.set_defaults(func=cmd_db_sql)

    dbsst = dbs.add_parser("stats", help="库统计")
    dbsst.set_defaults(func=cmd_db_stats)

    sl = sub.add_parser("select", help="勾选哪些大类汇总进知识库")
    sl.add_argument("--list", action="store_true", help="只看当前清单，不修改")
    sg = sl.add_mutually_exclusive_group()
    sg.add_argument("--set", metavar="大类", help="直接指定入库的大类，逗号分隔；未列出的置为否")
    sg.add_argument("--all", action="store_true", help="全部入库")
    sg.add_argument("--none", action="store_true", help="全部不入库")
    sl.add_argument("--file", help="清单路径，默认 data/derived/selection.csv")
    sl.set_defaults(func=cmd_select)

    sm = sub.add_parser("summary", help="知识库汇总：把正文草稿组装进 vault")
    sms = sm.add_subparsers(dest="sm_cmd", required=True)
    smb = sms.add_parser("build", help="按计划把草稿写进 vault（默认预演）")
    smb.add_argument("--vault", help="知识库根目录，也可用环境变量 XHS_VAULT")
    smb.add_argument("--apply", action="store_true", help="实际写盘；不加只预演")
    smb.add_argument("--only", help='只处理一个主题，形如 "AI与大模型/面经题库"')
    smb.add_argument("--all-cats", action="store_true", help="忽略勾选清单，处理计划里的全部大类")
    smb.set_defaults(func=cmd_summary_build)

    pl = sub.add_parser("llm", help="LLM 接入：ChatGPT 会员登录与模型查询")
    ls = pl.add_subparsers(dest="llm_cmd")
    li = ls.add_parser("login", help="用 ChatGPT 账号登录，授权会员额度")
    li.add_argument("--no-browser", action="store_true", help="不自动开浏览器，只打印授权地址")
    li.add_argument("--callback-url", help="回调没接住时，贴回浏览器地址栏的完整授权地址")
    li.add_argument("--wait", action="store_true",
                    help="在本进程等待回调并直接完成（会挂起；默认只生成地址，不等待）")
    li.set_defaults(func=cmd_llm_login)
    lm = ls.add_parser("models", help="列出当前账号可用的模型 slug")
    lm.set_defaults(func=cmd_llm_models)
    lss = ls.add_parser("status", help="查看模式、登录状态与凭据路径")
    lss.set_defaults(func=cmd_llm_status)

    rn = sub.add_parser("run", help="一条命令跑完：入库→分类→分包→写稿→组装")
    rn.add_argument("--vault", help="知识库根目录，也可用环境变量 XHS_VAULT")
    rn.add_argument("--all", action="store_true", help="勾选全部大类，省掉人工勾选")
    rn.add_argument("--dry-run", action="store_true", help="只跑到分包，不调 LLM、不写盘")
    rn.add_argument("--from", dest="from_step", type=int, default=0, metavar="步号",
                    help="从第几步续跑（0–5），前面跳过")
    rn.add_argument("--rebuild", action="store_true", help="第 1 步整库重建（默认增量）")
    rn.set_defaults(func=cmd_run)

    args = p.parse_args(argv)
    if not getattr(args, "cmd", None):
        args = p.parse_args(["serve"] + (argv or []))
    if args.cmd == "llm" and not getattr(args, "func", None):
        pl.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
