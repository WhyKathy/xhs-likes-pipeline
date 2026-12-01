"""Worker：串行编排 detail → downloader → OCR → classifier → store。

串行度恒为 1。这不是性能妥协，是 PRD §8.1 的硬约束：并发请求是这个场景下
最容易被风控识别的特征，而个人使用根本不需要那点吞吐。
"""

from __future__ import annotations

import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from urllib.parse import parse_qs, urlparse

from . import __version__, classifier, detail, downloader, ocr, pacing, store
from .detail import SiteRestricted
from .config import Config
from .queue import Queue

if TYPE_CHECKING:
    from .browser import BrowserFetch


def session_stop_notice(
    processed: int, stats: dict, elapsed: float, budget: float
) -> str:
    """会话预算到点时的续跑提示：数、剩余、冷却、可复制命令。

    为什么要给全这四样：只说"到点了"等于把判断成本转嫁给用户——他得自己去
    `stats` 看剩多少、回忆该歇多久、想起来用哪条命令续。806 条跑了三轮，
    每轮都要人工做这三件事（#6）。
    """
    remaining = stats.get("queued", 0) + stats.get("processing", 0)
    lines = [
        f"本轮完成 {processed} 条，已跑 {elapsed:.0f} 分钟，达到单次会话上限 {budget:g} 分钟，停止消费。",
        f"队列剩余 {remaining} 条（queued {stats.get('queued', 0)} / processing {stats.get('processing', 0)}）。",
        "建议冷却 30 分钟再续；不要硬扛，账号是唯一不可替换的资源。",
        "续跑命令：python3 -m service serve",
    ]
    return "\n".join(lines)


def _query_param(url: str, key: str, default: str) -> str:
    try:
        vals = parse_qs(urlparse(url).query).get(key) or []
    except ValueError:
        return default
    return vals[0] if vals else default


def token_of(url: str) -> str:
    return _query_param(url, "xsec_token", "")


def source_of(url: str) -> str:
    return _query_param(url, "xsec_source", "pc_user")


class Pipeline:
    def __init__(
        self,
        cfg: Config,
        queue: Queue,
        backoff: tuple[float, ...] = (5.0, 15.0, 45.0),
        enable_ocr: bool = True,
        enable_llm: bool = True,
        log: Callable[[str], None] | None = None,
        fetcher: Callable[[str], str] | None = None,
        media_fallback=None,
    ):
        self.cfg = cfg
        self.queue = queue
        self.backoff = backoff
        self.enable_ocr = enable_ocr
        self.enable_llm = enable_llm
        self._log = log or (lambda m: None)
        # 注入抓取器。默认是匿名 urllib（实测拿不到正文），传 BrowserFetch 才能取到。
        # 不在构造时绑定 detail.fetch_html：保持"每次调用现取"，否则测试里 patch
        # 模块函数会失效，而且会让"换抓取实现"变成必须重启进程。
        self.fetcher = fetcher
        # 图片 403 时降级用的取字节函数（BrowserFetch.fetch_image）。默认 None：
        # 没有浏览器上下文时退回原来的纯裸连接行为。
        self.media_fallback = media_fallback

        self.ocr_ok, self.ocr_note = ocr.status() if enable_ocr else (False, "已禁用")
        self.llm_cfg = classifier.load_config(cfg.state_dir) if enable_llm else classifier.LLMConfig()

        # 连续"抓不到正文"的计数。单条失败可能只是这篇有问题，连着几条就是
        # 环境在变——用来在明确被转到验证页之前就降速、必要时停机。
        self._soft_fails = 0

    # ------------------------------------------------------------ 快照

    def capability_tag(self, media_channel: str = "") -> str:
        """写进 pipeline_version。目的是日后能回答"这批 meta 是在什么条件下生成的"。"""
        ocr_name = ocr.backend() if self.ocr_ok else "none"
        llm_model = self.llm_cfg.model if self.llm_cfg.configured else "none"
        # 抓取方式要记：匿名与浏览器取到的正文完整性不同，日后比对数据时
        # 不看这一位就分不清"这批为什么没有正文"。
        fetch_mode = "browser" if self.fetcher else "anon"
        tag = f"{__version__};ocr={ocr_name};llm={llm_model};fetch={fetch_mode}"
        # 图片通道单独记：403 降级前后取图方式不同，日后归因 403 与防盗链
        # 要看这一位。没有图片（视频笔记、取数失败）时不加这个段。
        if media_channel:
            tag += f";media={media_channel}"
        return tag

    # ------------------------------------------------------------ 单篇

    def process(
        self,
        note_id: str,
        source_url: str,
        capture_via: str = "xhr",
        comments: list | None = None,
    ) -> dict:
        """处理一篇。返回 {status, reason[, soft]}。

        invalid 带 `soft=True` 表示"通道没拿到正文"，供上层判断连续软失败。
        单篇失败一律转成 invalid/partial；只有风控（SiteRestricted）照抛，
        由上层停机——那是环境变了，不是这篇的问题。
        """
        if store.is_done(self.cfg.raw_dir, note_id):
            return {"status": "skipped", "reason": "已存在"}

        token = token_of(source_url)
        if not token:
            # 没有 token 就一定打不开详情页（PRD §5.3 F2）。这是可重投的：
            # 脚本下次打开赞过页可能挖到同一篇的带 token 链接。
            return {"status": "rejected", "reason": "缺少 xsec_token"}

        try:
            html = self._fetch(note_id, token, source_of(source_url))
        except detail.NoteUnavailable as e:
            # 单条不可浏览（token 过期/已删除/300031）。不是环境问题：
            # 记 invalid 等下一次采集拿到新 token 时由 enqueue 复活，
            # 绝不能进 _soft_fails——那会把整个会话判成被风控。
            return self._write_invalid(note_id, source_url, capture_via, f"笔记不可浏览（{e}）")
        except detail.DetailError as e:
            # soft=True：通道没拿到正文（区别于这条笔记本身不可浏览），
            # 连着几条就说明环境在变。
            return self._write_invalid(
                note_id, source_url, capture_via, f"详情抓取失败: {e}", soft=True
            )

        if detail.is_dead_page(html):
            return self._write_invalid(note_id, source_url, capture_via, "页面为不可浏览态（删除/私密/token 失效）")

        try:
            parsed = detail.parse_detail(html, note_id)
        except detail.DetailError as e:
            # 解析失败不要丢 HTML：存档后可以改规则重解析，不必重新请求
            self._archive_only(note_id, html, source_url, capture_via)
            return self._write_invalid(note_id, source_url, capture_via, f"解析失败: {e}")

        return self._persist(note_id, source_url, capture_via, parsed, html, comments)

    # ------------------------------------------------------------ 抓取

    def _fetch(self, note_id: str, token: str, source: str) -> str:
        url = detail.build_url(note_id, token, source)
        last: Exception | None = None
        for i in range(len(self.backoff) + 1):
            try:
                return (self.fetcher or detail.fetch_html)(url)
            except detail.DetailError as e:
                last = e
                if not e.retryable or i >= len(self.backoff):
                    raise
                # 早期征兆：一次"读不到正文"就把两条通道一起降速。等到页面
                # 明确被转到验证页再降就晚了，那时账号已经被标记。
                doc_f, _ = pacing.slowdown(1.5)
                self._log(
                    f"  {note_id} 抓取失败（{e}），降速到 {doc_f:g}× 后 {self.backoff[i]:g}s 重试"
                )
                wait = self.backoff[i]
                if wait:
                    time.sleep(wait)
        raise detail.DetailError(str(last), retryable=False)

    # ------------------------------------------------------------ 落盘

    def _persist(
        self,
        note_id: str,
        source_url: str,
        capture_via: str,
        p: dict,
        html: str,
        comments: list | None,
    ) -> dict:
        root = self.cfg.raw_dir
        ndir = store.note_dir(root, note_id)
        ndir.mkdir(parents=True, exist_ok=True)

        # 先读旧 meta：人工字段要在最后 merge 回去，评论数也要能延续
        old = store.read_meta(root, note_id)

        # 评论可能比素材先到（用户先点开笔记滑了评论区），取出来一起写
        stashed = store.pop_stashed_comments(self.cfg.state_dir, note_id)
        if stashed:
            comments = list(comments or []) + stashed

        store.archive_html(root, note_id, html)

        # ---- 媒体
        media: list[dict] = []
        ok_imgs: list[Path] = []
        partial_reasons: list[str] = []

        media_channels: list[str] = []
        if p["images"]:
            ok_list, bad_list = downloader.download_all(
                p["images"],
                store.images_dir(root, note_id),
                fallback=self.media_fallback,
                channel_sink=media_channels,
            )
            role = "cover" if p["note_type"] == "video" else "image"
            for idx, path, src in ok_list:
                rel = path.relative_to(ndir).as_posix()
                media.append(
                    {
                        "file": rel,
                        "role": role,
                        "ocr_order": idx if p["note_type"] != "video" else 0,
                        "source_url": src,
                    }
                )
                if p["note_type"] != "video":
                    ok_imgs.append(path)
            if bad_list:
                # 原因必须落日志：只说"N/N 张失败"时，分不清是 CDN 403、超时，
                # 还是本地写盘失败，排查只能靠猜。
                for idx, src, why in bad_list[:3]:
                    self._log(f"  {note_id} 图{idx} 失败：{why}（{src[:60]}）")
                if len(bad_list) > 3:
                    self._log(f"  {note_id} 另有 {len(bad_list) - 3} 张失败，原因同类")
                partial_reasons.append(f"{len(bad_list)}/{len(p['images'])} 张图片下载失败")

        # ---- OCR
        # OCR 整体不可用是环境问题，不是这篇的问题。记在 pipeline_version 里，
        # 不把每一条都打成 partial —— 否则 partial 就失去筛选意义了。
        ocr_blocks: list[tuple[str, str]] = []
        ocr_written = 0
        if p["note_type"] != "video" and ok_imgs and self.ocr_ok:
            ocr_blocks, note = ocr.run(ok_imgs)
            ocr_written = store.write_ocr_text(root, note_id, ocr_blocks)
            if note:
                partial_reasons.append(note)
            if ocr_written == 0 and not note:
                # 纯照片笔记本来就没有字，这不叫缺陷。以前这里记 partial，
                # 结果大量正常笔记被标成 partial，真正该看的缺口反而被淹没。
                # 留一行日志就够——要查有没有漏字，看 ocr_text.md 在不在。
                self._log(
                    f"  {note_id} OCR 未识别出文字（{len(ok_imgs)} 张图，可能是纯照片）"
                )
        elif p["note_type"] == "video":
            store.write_ocr_text(root, note_id, [])  # 确保不残留上一轮的 ocr_text.md

        # ---- 归类
        # 落的是「主题」（taxonomy 词表里的固定词），大类由下游查表得出，
        # 所以这里不需要也不该去猜大类——采集时它还没被人确认。
        ocr_text = "\n".join(t for _, t in ocr_blocks)
        if self.llm_cfg.configured:
            payload = classifier.build_input(
                p["title"], p["desc"], p["tags"], ocr_text, p["note_type"]
            )
            topic, conf, model_note = classifier.suggest(self.llm_cfg, payload)
        else:
            topic, conf, model_note = "", "low", "unconfigured"

        # ---- 评论
        # 评论只能被动拿到（详情页 HTML 里没有，要走独立分页接口，一期不去要）。
        # 所以这里的规则是：有就存，没有就算了，绝不因为缺评论把状态打成 partial。
        cpath = ndir / "comments.md"
        comment_count = int((old or {}).get("comment_captured_count") or 0)
        if comments and not cpath.exists():
            comment_count = store.write_comments(root, note_id, comments)

        # ---- meta
        # 只统计成功取到的那几张。写成集合全等会把「部分图降级、部分图全失败」
        # 判成空（{"browser","none"} 谁也不等于），而这一段的存在理由正是归因 403。
        used = set(media_channels)
        if "browser" in used:
            media_channel = "mixed" if "direct" in used else "browser"
        else:
            media_channel = "direct" if "direct" in used else ""
        meta = store.new_meta(
            note_id, source_url, capture_via, self.capability_tag(media_channel)
        )
        meta.update(
            {
                "title": p["title"],
                "tags": p["tags"],
                "author_nickname": p["author_nickname"],
                "note_type": p["note_type"],
                "publish_time": p["publish_time"],
                "like_count": p["like_count"],
                "collect_count": p["collect_count"],
                "comment_count": p["comment_count"],
                "comment_captured_count": comment_count,
                "image_count": len(p["images"]),
                "content_hash": store.content_hash(p["title"], p["desc"]),
                "source_status": "partial" if partial_reasons else "ok",
                "media": media,
                "system_suggest_category": topic,
                "system_suggest_confidence": conf,
                "system_suggest_model": model_note,
                "system_suggest_at": store.now_iso() if model_note != "unconfigured" else "",
            }
        )
        meta = store.merge_preserving_human(old, meta)

        store.write_raw_text(root, note_id, p["title"], p["desc"])
        store.write_meta(root, note_id, meta)

        self._log(
            f"  {note_id} → {meta['source_status']} "
            f"({p['note_type']}, {len(media)} 媒体, ocr={ocr_written} 段, "
            f"topic={topic or '-'}/{conf})"
        )
        return {
            "status": meta["source_status"],
            "reason": "; ".join(partial_reasons),
            "note_type": p["note_type"],
        }

    def _write_invalid(
        self, note_id: str, source_url: str, capture_via: str, reason: str, soft: bool = False
    ) -> dict:
        """抓不到也建目录、也写 meta。

        保留占位是为了让"这篇我赞过，但现在打不开了"这件事本身可见；
        直接不落盘的话，它下次还会被扫到、再被请求一次，纯属重复暴露。

        `soft` 走机器字段而不是靠 reason 的字面量判断：文案随时可能被改写，
        一旦改写，连续软失败的停机机制就会静默失效。
        """
        root = self.cfg.raw_dir
        old = store.read_meta(root, note_id)
        meta = store.new_meta(note_id, source_url, capture_via, self.capability_tag())
        meta["source_status"] = "invalid"
        meta = store.merge_preserving_human(old, meta)
        store.write_meta(root, note_id, meta)
        self._log(f"  {note_id} → invalid（{reason}）")
        return {"status": "invalid", "reason": reason, "soft": soft}

    def _archive_only(self, note_id: str, html: str, source_url: str, capture_via: str) -> None:
        try:
            store.archive_html(self.cfg.raw_dir, note_id, html)
        except OSError:
            pass

    # ------------------------------------------------------------ 队列循环

    def run_once(self) -> bool:
        job = self.queue.claim_next()
        if not job:
            return False

        note_id = job["note_id"]
        attempts = int(job.get("attempts") or 0) + 1
        try:
            res = self.process(
                note_id,
                job["source_url"],
                job.get("capture_via") or "xhr",
                job.get("comments") or [],
            )
        except SiteRestricted as e:
            # 整个会话被风控：这条不是"失败"，是环境变了。放回队列且不消耗
            # attempts，然后把异常抛给上层停机——继续请求只会让标记更重。
            self._log(f"  {note_id} 风控中断: {e}")
            self.queue.requeue(note_id, str(e), attempts - 1)
            raise
        except Exception as e:  # 未预期异常：不吞，但要记进队列而不是让线程死掉
            self._log(f"  {note_id} 处理异常: {e!r}")
            self.queue.fail(note_id, repr(e), attempts, dead=attempts >= 3)
            return True

        st = res["status"]
        if res.get("soft"):
            # 连着几篇都读不到正文，说明不是这几篇的问题，是环境在变。
            # 主动停机比等着被转到验证页好：前者只是慢，后者账号被标记。
            self._soft_fails += 1
            if self._soft_fails >= 3:
                self.queue.requeue(note_id, res["reason"], attempts - 1)
                doc_f, _ = pacing.slowdown(2.0)
                raise SiteRestricted(
                    f"连续 {self._soft_fails} 篇抓不到正文，已降速到 {doc_f:g}× 并停机"
                )
        else:
            self._soft_fails = 0

        if st == "rejected":
            # 可恢复：链接里可能还没有 token，等脚本下次补。重投是幂等的
            # （enqueue 遇到 dead 会按新链接复活），所以来回几次仍拿不到 token
            # 就先记 dead 停下来——不设上限的话，一批无 token 的记录会在
            # 只剩它们的时候把队列变成 CPU 空转，而这件事不会有任何报错。
            if attempts >= 5:
                self.queue.fail(note_id, res["reason"], attempts, dead=True)
            else:
                self.queue.requeue(note_id, res["reason"], attempts)
        elif st == "invalid":
            # 不可恢复（删除/私密/token 失效）。不自动重试，等人工 revive。
            self.queue.fail(note_id, res["reason"], attempts, dead=True)
        else:
            self.queue.finish(note_id, attempts)
        return True


class WorkerThread(threading.Thread):
    def __init__(
        self, pipeline: Pipeline, poll_interval: float = 1.0, log=print, *,
        browser: BrowserFetch | None = None,
    ):
        super().__init__(name="xhs-worker", daemon=True)
        self.pipeline = pipeline
        self.browser = browser
        self.poll_interval = poll_interval
        self._stop_event = threading.Event()
        self._log = log
        self.processed = 0

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        self._log("[worker] 启动，串行消费队列")
        try:
            n = self.pipeline.queue.reclaim_stale()
            if n:
                self._log(f"[worker] 回收 {n} 条中断残留的 processing 作业（attempts 未增）")
        except Exception as e:
            # 回收失败不该挡住整个消费者；残留仍可手工 revive/requeue。
            self._log(f"[worker] 回收 processing 残留失败: {e!r}")
        browser_ready = False
        with ExitStack() as session:
            while not self._stop_event.is_set():
                if self.browser is not None and not browser_ready:
                    try:
                        browser_ready = session.enter_context(self.browser.session())
                    except OSError as exc:
                        self._log(f"[worker] 无法锁定 Chrome 配置目录，停止消费：{exc}")
                        return
                    if not browser_ready:
                        session.close()
                        self._stop_event.wait(self.poll_interval)
                        continue
                try:
                    did = self.pipeline.run_once()
                except SiteRestricted as e:
                    # 风控不是普通异常：继续跑只会把登录态标记得更重。
                    # 停机而不是空转，把决定权交回给人（冷却后再启动）。
                    self._log(f"[worker] 风控中断，已停止消费: {e}")
                    self._stop_event.set()
                    return
                except Exception as e:
                    self._log(f"[worker] 循环异常: {e!r}")
                    did = False
                if did:
                    self.processed += 1
                    budget = pacing.session_budget_minutes()
                    elapsed = pacing.elapsed_minutes()
                    if budget and elapsed >= budget:
                        notice = session_stop_notice(
                            self.processed,
                            self.pipeline.queue.stats(),
                            elapsed,
                            budget,
                        )
                        self._log("[worker] 会话到点，停止消费。\n" + notice)
                        self._stop_event.set()
                        return
                    continue
                session.close()
                browser_ready = False
                self._stop_event.wait(self.poll_interval)
        self._log("[worker] 停止")
