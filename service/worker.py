"""Process queued notes and persist their archives."""

from __future__ import annotations

import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from . import __version__, classifier, detail, downloader, ocr, pacing, store
from .detail import SiteRestricted
from .config import Config
from .queue import Queue

if TYPE_CHECKING:
    from .browser import BrowserFetch


def session_stop_notice(
    processed: int, stats: dict, elapsed: float, budget: float
) -> str:
    """Report processed and remaining jobs when a session ends."""
    remaining = stats.get("queued", 0) + stats.get("processing", 0)
    lines = [
        f"本轮完成 {processed} 条，已跑 {elapsed:.0f} 分钟，达到单次会话上限 {budget:g} 分钟，停止消费。",
        f"队列剩余 {remaining} 条（queued {stats.get('queued', 0)} / processing {stats.get('processing', 0)}）。",
        "建议冷却 30 分钟再续；不要硬扛，账号是唯一不可替换的资源。",
        "续跑命令：python3 -m service serve",
    ]
    return "\n".join(lines)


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
        self.fetcher = fetcher
        self.media_fallback = media_fallback

        self.ocr_ok, self.ocr_note = ocr.status() if enable_ocr else (False, "已禁用")
        self.llm_cfg = classifier.load_config(cfg.state_dir) if enable_llm else classifier.LLMConfig()

        self._soft_fails = 0


    def capability_tag(self, media_channel: str = "") -> str:
        """Record which fetch, OCR, and model components produced a note."""
        ocr_name = ocr.backend() if self.ocr_ok else "none"
        llm_model = self.llm_cfg.model if self.llm_cfg.configured else "none"
        fetch_mode = "browser" if self.fetcher else "anon"
        tag = f"{__version__};ocr={ocr_name};llm={llm_model};fetch={fetch_mode}"
        if media_channel:
            tag += f";media={media_channel}"
        return tag


    def process(
        self,
        note_id: str,
        source_url: str,
        capture_via: str = "xhr",
        comments: list | None = None,
    ) -> dict:
        """Fetch, parse, and archive a single note, returning its processing status."""
        if store.is_done(self.cfg.raw_dir, note_id):
            return {"status": "skipped", "reason": "已存在"}

        token = detail.token_of(source_url)
        if not token:
            return {"status": "rejected", "reason": "缺少 xsec_token"}

        try:
            html = self._fetch(note_id, token, detail.source_of(source_url))
        except detail.NoteUnavailable as e:
            return self._write_invalid(note_id, source_url, capture_via, f"笔记不可浏览（{e}）")
        except detail.DetailError as e:
            return self._write_invalid(
                note_id, source_url, capture_via, f"详情抓取失败: {e}", soft=True
            )

        if detail.is_dead_page(html):
            return self._write_invalid(note_id, source_url, capture_via, "页面为不可浏览态（删除/私密/token 失效）")

        try:
            parsed = detail.parse_detail(html, note_id)
        except detail.DetailError as e:
            self._archive_only(note_id, html)
            return self._write_invalid(note_id, source_url, capture_via, f"解析失败: {e}")

        return self._persist(note_id, source_url, capture_via, parsed, html, comments)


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
                doc_f, _ = pacing.slowdown(1.5)
                self._log(
                    f"  {note_id} 抓取失败（{e}），降速到 {doc_f:g}× 后 {self.backoff[i]:g}s 重试"
                )
                wait = self.backoff[i]
                if wait:
                    time.sleep(wait)
        raise detail.DetailError(str(last), retryable=False)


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

        # Carry forward review choices and previously collected comments.
        old = store.read_meta(root, note_id)

        stashed = store.pop_stashed_comments(self.cfg.state_dir, note_id)
        if stashed:
            comments = list(comments or []) + stashed

        store.archive_html(root, note_id, html)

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
                for idx, src, why in bad_list[:3]:
                    self._log(f"  {note_id} 图{idx} 失败：{why}（{src[:60]}）")
                if len(bad_list) > 3:
                    self._log(f"  {note_id} 另有 {len(bad_list) - 3} 张失败，原因同类")
                partial_reasons.append(f"{len(bad_list)}/{len(p['images'])} 张图片下载失败")

        # ---- OCR
        # Report missing OCR support as an environment capability.
        ocr_blocks: list[tuple[str, str]] = []
        ocr_written = 0
        if p["note_type"] != "video" and ok_imgs and self.ocr_ok:
            ocr_blocks, note = ocr.run(ok_imgs)
            ocr_written = store.write_ocr_text(root, note_id, ocr_blocks)
            if note:
                partial_reasons.append(note)
            if ocr_written == 0 and not note:
                # An image without text is a successful OCR result.
                self._log(
                    f"  {note_id} OCR 未识别出文字（{len(ok_imgs)} 张图，可能是纯照片）"
                )
        elif p["note_type"] == "video":
            store.write_ocr_text(root, note_id, [])

        ocr_text = "\n".join(t for _, t in ocr_blocks)
        if self.llm_cfg.configured:
            payload = classifier.build_input(
                p["title"], p["desc"], p["tags"], ocr_text, p["note_type"]
            )
            topic, conf, model_note = classifier.suggest(self.llm_cfg, payload)
        else:
            topic, conf, model_note = "", "low", "unconfigured"

        # Missing comments do not affect note completeness.
        cpath = ndir / "comments.md"
        comment_count = int((old or {}).get("comment_captured_count") or 0)
        if comments and not cpath.exists():
            comment_count = store.write_comments(root, note_id, comments)

        # ---- meta
        # Record transport only for images that were saved.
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
        """Record an unavailable note without replacing a usable archive."""
        root = self.cfg.raw_dir
        old = store.read_meta(root, note_id)
        meta = store.new_meta(note_id, source_url, capture_via, self.capability_tag())
        meta["source_status"] = "invalid"
        meta = store.merge_preserving_human(old, meta)
        store.write_meta(root, note_id, meta)
        self._log(f"  {note_id} → invalid（{reason}）")
        return {"status": "invalid", "reason": reason, "soft": soft}

    def _archive_only(self, note_id: str, html: str) -> None:
        try:
            store.archive_html(self.cfg.raw_dir, note_id, html)
        except OSError:
            pass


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
            # Requeue a stopped job without consuming a retry.
            self._log(f"  {note_id} 风控中断: {e}")
            self.queue.requeue(note_id, str(e), attempts - 1)
            raise
        except Exception as e:
            self._log(f"  {note_id} 处理异常: {e!r}")
            self.queue.fail(note_id, repr(e), attempts, dead=attempts >= 3)
            return True

        st = res["status"]
        if res.get("soft"):
            self._soft_fails += 1
            if self._soft_fails >= 3:
                self.queue.requeue(note_id, res["reason"], attempts - 1)
                raise SiteRestricted(f"连续 {self._soft_fails} 篇抓不到正文，已停止处理")
        else:
            self._soft_fails = 0

        if st == "rejected":
            # Bound failed attempts while waiting for a new link with a token.
            if attempts >= 5:
                self.queue.fail(note_id, res["reason"], attempts, dead=True)
            else:
                self.queue.requeue(note_id, res["reason"], attempts)
        elif st == "invalid":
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
            # Keep processing new jobs if reclaiming stale jobs fails.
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
                    self._log(f"[worker] 访问受限，已停止消费。请查看账号状态：{e}")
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
