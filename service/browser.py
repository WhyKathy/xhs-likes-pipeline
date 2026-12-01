"""Manage Chrome sessions and read detail pages and their media."""

from __future__ import annotations

import base64
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import detail, pacing, store

HOME = "https://www.xiaohongshu.com/explore"


_UID_JS = """
() => {
  // Unwrap Vue refs to read the actual user object.
  const raw = (x) => (x && typeof x === 'object' && x.__v_isRef
    ? (x._rawValue !== undefined ? x._rawValue : x._value) : x);
  const s = window.__INITIAL_STATE__ || {};
  const u = s.user || {};
  const info = raw(u.userInfo) || raw(u.userPageData) || {};
  const loggedIn = raw(u.loggedIn) === true;
  const uid = info.userId || info.user_id || '';
  if (/^[0-9a-f]{24}$/i.test(String(uid))) return {loggedIn, uid: String(uid).toLowerCase()};
  return {loggedIn, uid: ''};
}
"""


def probe_login(page) -> tuple[bool, str]:
    """Return the login status and user ID read from the page."""
    try:
        r = page.evaluate(_UID_JS) or {}
    except Exception:
        return False, ""
    return bool(r.get("loggedIn")), str(r.get("uid") or "")


def wait_for_login(page, log, timeout_s: int = 300) -> str:
    stop_if_restricted(page, allow_login=True)
    logged, uid = probe_login(page)
    if logged and uid:
        return uid

    log("[capture] 未登录。浏览器窗口里会显示登录二维码，请用小红书 App 扫码。")
    log(f"[capture] 最多等 {timeout_s} 秒……")
    # Some layouts show the QR code only after the login control is opened.
    try:
        page.get_by_text("登录", exact=True).first.click(timeout=2500)
    except Exception:
        pass

    deadline = time.monotonic() + timeout_s
    tick = 0
    while time.monotonic() < deadline:
        page.wait_for_timeout(1500)
        stop_if_restricted(page, allow_login=True)
        tick += 1
        logged, uid = probe_login(page)
        if logged and uid:
            log("[capture] 已登录。")
            return uid
        if tick % 20 == 0:
            log(f"[capture] 仍在等待扫码…… 剩余 {int(deadline - time.monotonic())}s")

    log("[capture] 登录超时。")
    return ""


def classify_guard(raw_url: str, hit: str = "", *, allow_login: bool = False) -> tuple[str, str]:
    """Classify a page as restricted, unavailable, or usable."""
    url = (raw_url or "").lower()
    try:
        sp = urlparse(raw_url or "")
    except ValueError:
        sp = None
    path = (sp.path if sp else "").lower()
    q = parse_qs(sp.query) if sp else {}
    err_code = (q.get("error_code") or [""])[0]
    err_msg = (q.get("error_msg") or [""])[0]
    if not err_msg and "error_msg=" in url:
        try:
            err_msg = unquote(url.split("error_msg=")[1].split("&")[0])
        except (IndexError, ValueError):
            err_msg = ""

    # Some unavailable pages carry a verifyMsg query parameter.
    login_redirect = not allow_login and path.startswith("/website-login")
    if hit or login_redirect or path.startswith(("/verify", "/captcha")):
        return "restricted", f"小红书要求验证或报告访问异常（{hit or path}），已停止自动采集"

    if path.startswith("/404") or err_code == "300031" or "暂时无法浏览" in err_msg:
        return "unavailable", (
            f"笔记不可浏览（error_code={err_code or '-'}，{err_msg or '无说明'}）"
        )
    return "ok", ""


_RESTRICT_JS = """() => {
    const title = document.title || '';
    const text = (document.body?.innerText || '').slice(0, 600);
    const marks = ['安全验证', '请完成验证', '拖动滑块', '人机验证',
                   '访问过于频繁', '操作过于频繁', '当前访问异常',
                   '异常流量', '账号异常提醒', '请稍后再试', '网络环境异常'];
    return marks.find(mark => text.includes(mark) || title.includes(mark)) || '';
}"""


def page_guard(page, *, allow_login: bool = False) -> tuple[str, str]:
    try:
        hit = page.evaluate(_RESTRICT_JS)
    except Exception:
        hit = ""
    return classify_guard(page.url, hit if isinstance(hit, str) else "", allow_login=allow_login)


def stop_if_restricted(page, *, allow_login: bool = False) -> None:
    verdict, reason = page_guard(page, allow_login=allow_login)
    if verdict == "restricted":
        raise detail.SiteRestricted(reason)


def check_http_access(status: int | None) -> None:
    if status in (403, 429):
        raise detail.SiteRestricted(f"小红书返回 HTTP {status}，已停止访问")


def profile_lock(profile_dir: Path):
    return store.file_lock(profile_dir.with_name(profile_dir.name + ".lock"), blocking=False)


class BrowserFetch:
    """Fetch note details in a Chrome context signed in by the user."""

    def __init__(
        self,
        profile_dir: Path,
        log,
        headless: bool = False,
    ):
        self.profile_dir = profile_dir
        self.log = log
        self.headless = headless
        self._pw = None
        self._ctx = None
        self._page = None
        self._nav_used = 0

    @contextmanager
    def session(self):
        """Own the profile until the same thread closes its browser."""
        with profile_lock(self.profile_dir) as available:
            try:
                yield available
            finally:
                if available:
                    self.close()

    def open(self) -> None:
        from playwright.sync_api import sync_playwright

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        # Retry startup errors even while the app owns the profile.
        for attempt in range(3):
            try:
                self._pw = sync_playwright().start()
                self._ctx = self._pw.chromium.launch_persistent_context(
                    str(self.profile_dir),
                    channel="chrome",
                    headless=self.headless,
                    viewport={"width": 1280, "height": 900},
                )
                self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
                response = self._page.goto(HOME, wait_until="domcontentloaded")
                check_http_access(response.status if response else None)
                self._page.wait_for_timeout(1200)
                break
            except detail.SiteRestricted:
                self.close()
                raise
            except Exception:
                self.close()
                if attempt == 2:
                    raise
                self.log(
                    f"[fetch] 浏览器启动冲突（第 {attempt + 1}/3 次），"
                    "请确认没有外部 Chrome 占用，5 秒后重试"
                )
                time.sleep(5)

        try:
            uid = wait_for_login(self._page, self.log)
        except detail.SiteRestricted:
            self.close()
            raise
        if not uid:
            self.close()
            raise RuntimeError("浏览器未登录，无法抓取详情页")
        self.log("[fetch] 浏览器已登录，详情页改由该上下文抓取（匿名路径已证实不可用）")

    @staticmethod
    def _looks_like_note(html: str) -> bool:
        """Check for a note payload before treating the page as loaded."""
        return bool(html) and ("noteDetailMap" in html or '"noteId"' in html)

    def _wait_rendered(self) -> str:
        """Wait for evidence of content in the DOM or runtime state."""
        js = """() => {
            const box = document.querySelector('#noteContainer') || document.querySelector('.note-container');
            if (box && box.innerText.trim().length > 20) return 'dom';
            try {
                const m = window.__INITIAL_STATE__?.note?.noteDetailMap;
                const size = m instanceof Map ? m.size : (m ? Object.keys(m).length : 0);
                if (size) return 'state';
            } catch (e) {}
            return '';
        }"""
        try:
            handle = self._page.wait_for_function(js, timeout=15000)
            return (handle.json_value() if handle else "") or ""
        except Exception:
            return ""

    # The client fills in the runtime state after rendering the server response.
    # Convert Maps before serialization and preserve undefined fields as null.
    _RUNTIME_NOTE_JS = """() => {
        const seen = new WeakSet();
        const plain = (v) => {
            if (v instanceof Map) {
                const o = {};
                for (const [k, val] of v) o[String(k)] = plain(val);
                return o;
            }
            if (Array.isArray(v)) return v.map(plain);
            if (v && typeof v === 'object') {
                if (seen.has(v)) return null;
                seen.add(v);
                const o = {};
                for (const k of Object.keys(v)) o[k] = plain(v[k]);
                return o;
            }
            return v === undefined ? null : v;
        };
        const nd = window.__INITIAL_STATE__?.note?.noteDetailMap;
        if (!nd) return '';
        const size = nd instanceof Map ? nd.size : Object.keys(nd).length;
        if (!size) return '';
        try {
            return JSON.stringify({note: {noteDetailMap: plain(nd)}});
        } catch (e) {
            return '';
        }
    }"""

    def _check_restricted(self) -> None:
        verdict, reason = page_guard(self._page)
        if verdict == "restricted":
            raise detail.SiteRestricted(reason)
        if verdict == "unavailable":
            raise detail.NoteUnavailable(reason)

    def _content(self, tries: int = 3) -> str:
        """Retry reading the DOM if navigation is still in progress."""
        last = ""
        for _ in range(tries):
            try:
                return self._page.content()
            except Exception as e:
                last = str(e)
                try:
                    self._page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    self._page.wait_for_timeout(800)
        raise detail.DetailError(f"页面持续跳转，读不到内容: {last}", retryable=True)

    def __call__(self, url: str) -> str:
        if self._ctx is None:
            self.open()

        self._pace()

        try:
            response = self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            raise detail.DetailError(f"浏览器导航失败: {e}", retryable=True) from e

        check_http_access(response.status if response else None)
        self._check_restricted()

        ready = self._wait_rendered()
        html = self._content()

        # Keep the runtime state in the saved HTML so it can be reparsed offline.
        try:
            runtime = self._page.evaluate(self._RUNTIME_NOTE_JS) or ""
        except Exception:
            runtime = ""

        if runtime:
            html = detail.replace_state(html, runtime)
        elif not self._looks_like_note(html):
            self._check_restricted()
            raise detail.DetailError(
                f"页面未渲染出正文（判据={ready or 'none'}，{len(html)} 字节）",
                retryable=True,
            )

        self._nav_used += 1
        if self._nav_used == 1:
            self.log(f"[fetch] 导航通道就绪（判据 {ready}，运行时 state {len(runtime)} 字符）")
            self.log(f"[pace] {pacing.describe()}")
        self._after_note()
        return html

    def _pace(self) -> None:
        """Wait for the detail request budget."""
        pacing.DOC.wait()

    def _after_note(self) -> None:
        """Count the completed navigation toward the session break."""
        pacing.DOC.tick()

    def fetch_image(self, url: str) -> tuple[bytes, str]:
        """Fetch a note image using the same Chrome context as the detail page."""
        if self._ctx is None:
            self.open()
        result = self._page.evaluate(
            """async (u) => {
                const r = await fetch(u, {credentials: 'include'});
                const ct = r.headers.get('content-type') || '';
                if (!r.ok) return {status: r.status, ct, b64: ''};
                const bytes = new Uint8Array(await r.arrayBuffer());
                let s = '';
                for (let i = 0; i < bytes.length; i += 0x8000) {
                    s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
                }
                return {status: r.status, ct, b64: btoa(s)};
            }""",
            url,
        )
        if result.get("status") != 200:
            raise RuntimeError(f"浏览器取图 HTTP {result.get('status')}")
        return base64.b64decode(result.get("b64") or ""), result.get("ct") or ""

    def close(self) -> None:
        """Close the context before stopping Playwright. Safe to call more than once."""
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:
                pass
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
        self._ctx = self._pw = self._page = None
