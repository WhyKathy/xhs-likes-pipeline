"""Collect liked-note identifiers and submit them to the local queue."""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
import uuid
from collections import deque
from urllib.parse import urlparse

from . import detail, store
from .browser import HOME, check_http_access, profile_lock, stop_if_restricted, wait_for_login
from .config import APP_ID, LOOPBACK, MAX_BATCH_ITEMS, Config

LIKES_URL = "https://www.xiaohongshu.com/user/profile/{uid}?tab=liked"
LIKES_API_PATH = "/api/sns/web/v1/note/like/page"
LIKES_API_HOSTS = {"www.xiaohongshu.com", "edith.xiaohongshu.com"}
SETTLE_MS = 1800

_ID_KEYS = ("note_id", "noteId", "noteIdStr")
_TOKEN_KEYS = ("xsec_token", "xsecToken")


def harvest(obj: object, limit: int = 40000) -> dict[str, str]:
    """Find note IDs and link tokens paired in a list response."""
    out: dict[str, str] = {}
    stack: list[object] = [obj]
    seen = 0
    while stack and seen < limit:
        cur = stack.pop()
        seen += 1
        if isinstance(cur, dict):
            nid = ""
            for k in _ID_KEYS:
                v = cur.get(k)
                if isinstance(v, str) and store.NOTE_ID_RE.fullmatch(v.strip()):
                    nid = v.strip().lower()
                    break
            tok = ""
            for k in _TOKEN_KEYS:
                v = cur.get(k)
                if isinstance(v, str) and v.strip():
                    tok = v.strip()
                    break
            if nid and tok:
                out[nid] = tok
            for v in cur.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for v in cur:
                if isinstance(v, (dict, list)):
                    stack.append(v)
    return out


class IngestClient:
    """Submit discovered notes to the local queue over loopback."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.port = 0
        self.token = ""

    def discover(self) -> bool:
        try:
            data = json.loads(self.cfg.runtime_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict):
            return False
        port, token = data.get("port"), data.get("token")
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(token, str) or not token:
            return False
        self.port, self.token = port, token
        try:
            with urllib.request.urlopen(f"http://{LOOPBACK}:{self.port}/ping", timeout=3) as r:
                info = json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return False
        return isinstance(info, dict) and info.get("app") == APP_ID

    def send(self, items: list[dict], batch_id: str) -> dict:
        body = json.dumps({"batch_id": batch_id, "items": items}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://{LOOPBACK}:{self.port}/v1/ingest",
            data=body,
            headers={"Content-Type": "application/json", "X-Pipe-Token": self.token},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                result = json.loads(r.read().decode("utf-8"))
            if isinstance(result, dict) and isinstance(result.get("results"), list):
                return result
            return {"error": "本地服务返回的投递结果格式不正确"}
        except ValueError:
            return {"error": "本地服务返回的投递结果无法解析"}
        except urllib.error.HTTPError as e:
            return {"error": f"HTTP {e.code}", "results": []}
        except (urllib.error.URLError, OSError) as e:
            return {"error": str(e), "results": []}


class Capturer:
    def __init__(
        self,
        cfg: Config,
        log,
        max_rounds: int = 400,
        idle_limit: int = 3,
        keep_open: bool = False,
    ):
        self.cfg = cfg
        self.log = log
        self.max_rounds = max_rounds
        self.idle_limit = idle_limit
        self.keep_open = keep_open
        self.profile_dir = cfg.browser_profile
        self.pending_ids: deque[str] = deque()
        self.seen: set[str] = set()
        self.pending_pairs: dict[str, str] = {}
        self.rejected: set[str] = set()
        self.new_count = 0
        self.dup_count = 0
        self.api_seen: set[str] = set()
        self.body_with_token = 0
        self.body_matched = 0
        self.blocked_status: int | None = None


    def _on_response(self, params: dict) -> None:
        """Record request IDs, deferring browser commands to the main loop."""
        try:
            resp = params.get("response") or {}
            url = resp.get("url") or ""
            rtype = params.get("type") or ""
            if rtype not in ("XHR", "Fetch"):
                return
            endpoint = urlparse(url)
            if endpoint.hostname not in LIKES_API_HOSTS or endpoint.path != LIKES_API_PATH:
                return
            self.api_seen.add(url.split("?")[0][:120])
            status = resp.get("status")
            if status in (403, 429):
                self.blocked_status = int(status)
                return
            rid = params.get("requestId")
            if rid:
                self.pending_ids.append(rid)
        except Exception:
            pass

    def _drain(self, cdp) -> int:
        got = 0
        while self.pending_ids and self.blocked_status is None:
            rid = self.pending_ids.popleft()
            try:
                body = cdp.send("Network.getResponseBody", {"requestId": rid})
            except Exception:
                continue
            text = body.get("body") or ""
            if body.get("base64Encoded"):
                try:
                    text = base64.b64decode(text).decode("utf-8", "replace")
                except Exception:
                    continue
            if not any(key in text for key in _TOKEN_KEYS):
                continue
            self.body_with_token += 1
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            pairs = harvest(data)
            if not pairs:
                continue
            self.body_matched += 1
            for nid, token in pairs.items():
                if nid in self.seen or nid in self.rejected:
                    continue
                if nid not in self.pending_pairs:
                    got += 1
                self.pending_pairs[nid] = token
        check_http_access(self.blocked_status)
        self._push()
        return got

    def _push(self) -> None:
        pairs = list(self.pending_pairs.items())
        for offset in range(0, len(pairs), MAX_BATCH_ITEMS):
            items = [
                {"note_id": nid, "source_url": detail.build_url(nid, tok), "capture_via": "browser"}
                for nid, tok in pairs[offset:offset + MAX_BATCH_ITEMS]
            ]
            batch = {item["note_id"] for item in items}
            res = self.client.send(items, batch_id=f"browser-{uuid.uuid4().hex}")
            if res.get("error"):
                self.log(f"[capture] 投递失败，保留待重试：{res['error']}")
                break
            for result in res.get("results", []):
                if not isinstance(result, dict):
                    continue
                nid = result.get("note_id")
                if not isinstance(nid, str) or nid not in batch or nid not in self.pending_pairs:
                    continue
                status = result.get("status")
                if status in ("created", "queued"):
                    self.new_count += 1
                elif status in ("exists", "skipped"):
                    self.dup_count += 1
                elif status == "rejected":
                    self.rejected.add(nid)
                    del self.pending_pairs[nid]
                    self.log(f"[capture] {nid} 被拒：{result.get('reason')}")
                    continue
                else:
                    continue
                self.seen.add(nid)
                del self.pending_pairs[nid]

    @staticmethod
    def _hold(page) -> None:
        """Keep the page open until the user closes it."""
        while not page.is_closed():
            page.wait_for_timeout(1000)


    @staticmethod
    def _count_cards(page) -> int:
        try:
            return int(
                page.evaluate(
                    "() => document.querySelectorAll('a[href*=\"/explore/\"]').length"
                )
                or 0
            )
        except Exception:
            return -1

    def _summary(self) -> None:
        self.log(
            f"[capture] 诊断：见过 {len(self.api_seen)} 个接口响应，"
            f"其中 {self.body_with_token} 个含 xsec_token，"
            f"{self.body_matched} 个能挖出成对的 (id, token)"
        )
        if self.api_seen:
            for u in sorted(self.api_seen)[:12]:
                self.log(f"[capture]   · {u}")

    def run(self) -> int:
        self.cfg.ensure()
        self.client = IngestClient(self.cfg)
        if not self.client.discover():
            self.log("[capture] 本地服务没在跑。先另开一个终端执行：python3 -m service serve")
            return 2

        with profile_lock(self.profile_dir) as available:
            if not available:
                self.log("[capture] Chrome 正在采集列表或抓取详情，等当前任务结束后重试。")
                return 1
            try:
                return self._run_browser()
            except detail.SiteRestricted as exc:
                self.log(f"[capture] {exc}")
                return 1

    def _run_browser(self) -> int:
        from playwright.sync_api import sync_playwright

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.log(f"[capture] 浏览器配置目录 {self.profile_dir}（登录态只存在这里）")

        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                str(self.profile_dir),
                channel="chrome",
                headless=False,
                viewport={"width": 1280, "height": 900},
            )
            page = None
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                response = page.goto(HOME, wait_until="domcontentloaded")
                check_http_access(response.status if response else None)
                page.wait_for_timeout(1200)
                uid = wait_for_login(page, self.log)
                if not uid:
                    return 1

                page.wait_for_timeout(SETTLE_MS)
                self.log("[capture] 已登录，进入赞过页")
                cdp = ctx.new_cdp_session(page)
                cdp.send("Network.enable")
                cdp.on("Network.responseReceived", self._on_response)
                response = page.goto(LIKES_URL.format(uid=uid), wait_until="domcontentloaded")
                check_http_access(response.status if response else None)
                page.wait_for_timeout(SETTLE_MS + 1200)
                stop_if_restricted(page)
                self._drain(cdp)

                cards = self._count_cards(page)
                self.log(f"[capture] 页面当前可见笔记卡片 {cards} 个，已见过 {len(self.api_seen)} 个接口")
                if cards <= 0 and not self.body_matched:
                    self.log("[capture] 赞过页没有可识别笔记，请确认浏览器处于已登录的赞过列表。")

                return self._scroll_loop(page, cdp)
            finally:
                if self.keep_open and page is not None:
                    self.log("[capture] --keep-open：窗口保留，手动关闭窗口后退出。")
                    try:
                        self._hold(page)
                    except Exception:
                        pass
                try:
                    ctx.close()
                except Exception:
                    pass

    def _scroll_loop(self, page, cdp) -> int:
        doc_h = 0
        idle = 0
        for rnd in range(1, self.max_rounds + 1):
            if page.is_closed():
                self.log("[capture] 页面被关闭，停止。")
                break

            check_http_access(self.blocked_status)
            stop_if_restricted(page)
            try:
                page.mouse.wheel(0, 700)
            except Exception:
                self.log("[capture] 滚动失败，已停止。")
                return 1

            page.wait_for_timeout(2000)
            stop_if_restricted(page)
            fresh = self._drain(cdp)

            try:
                new_h = page.evaluate("document.documentElement.scrollHeight")
                y = page.evaluate("window.scrollY")
            except Exception:
                new_h, y = doc_h, 0
            grew = new_h > doc_h
            doc_h = max(doc_h, new_h)
            self.log(
                f"[capture] #{rnd} 滚动 y={y} 高={new_h} 挖到 {fresh} 条 "
                f"（累计接口 {len(self.api_seen)}）"
            )

            if fresh:
                idle = 0
            elif not grew:
                idle += 1
                self.log(f"[capture] 连续 {idle} 轮没有新条目")
                if idle >= self.idle_limit:
                    self.log("[capture] 认定到底，停止。")
                    break
            else:
                idle = 0

        self.log(
            f"[capture] 结束：新入队或重排 {self.new_count} 条，已受理 {self.dup_count} 条，"
            f"未确认投递 {len(self.pending_pairs)} 条，被拒 {len(self.rejected)} 条。"
        )
        self._summary()
        if self.pending_pairs or self.rejected:
            self.log("[capture] 部分笔记未入队；修正投递错误后重新运行 capture。")
            return 1
        if self.seen:
            self.log("[capture] 关掉浏览器窗口即可；本地服务会继续串行抓正文/OCR/分类。")
        else:
            self.log(
                "[capture] 一条都没拿到。看上面的诊断：接口响应为空=没登录/页面没加载，"
                "有响应但 0 个含 token=列表可能为空，或者返回结构已变化。"
            )
            return 1
        return 0
