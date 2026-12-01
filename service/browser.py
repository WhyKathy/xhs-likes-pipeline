"""浏览器驱动采集。

为什么要有这一层：详情页正文由登录后的服务端渲染，裸 HTTP 只有约 37KB 空壳；
列表里每条笔记的 xsec_token 也只出现在页面自己发出的响应里，卡片 href 里没有。
两者都需要一个真实浏览器。这一层把「启动浏览器 → 扫码登录（仅首次）→ 进赞过页
→ 自动下滑 → 读响应 → 收集」收成一条命令。

取数方式：不构造业务请求、不复现 `x-s` 签名，只读页面自己发出的响应——用 CDP 的
`Network.responseReceived` + `Network.getResponseBody`。

凭证边界：登录由用户亲自扫码完成，cookie 落在 `data/browser-profile/`
（独立 user-data-dir，已在 .gitignore 内），不读系统 Chrome 的 profile，
也不把 cookie 导出到任何地方。下次启动直接复用，不必重复登录。
"""

from __future__ import annotations

import base64
import json
import random
import re
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import detail, pacing, store
from .config import MAX_BATCH_ITEMS, Config

# playwright 故意不在模块级导入：没装它的环境仍要能 import 本模块跑解析测试。

HOME = "https://www.xiaohongshu.com/explore"
# 实测（2026-11-28，账号 5ab701a6…）：赞过页的 query 是 tab=liked，不是 tab=likes。
# 写成 likes 不会报错，会安静地落到「笔记」标签——于是采到的是自己发的帖子。
LIKES_URL = "https://www.xiaohongshu.com/user/profile/{uid}?tab=liked"

LIKES_API_PATH = "/api/sns/web/v1/note/like/page"
LIKES_API_HOSTS = {"www.xiaohongshu.com", "edith.xiaohongshu.com"}
HEX_ID = re.compile(r"^[0-9a-fA-F]{16,32}$")

_ID_KEYS = ("note_id", "noteId", "noteIdStr")
_TOKEN_KEYS = ("xsec_token", "xsecToken")

# 登录后再等这么久才动手，避免刚跳转就滚导致首屏请求还没发
SETTLE_MS = 1800


# ---------------------------------------------------------------- 挖掘


def harvest(obj: object, limit: int = 40000) -> dict[str, str]:
    """递归找出所有「同一层同时有 note_id 和 xsec_token」的对象。

    The caller restricts these objects to the liked-notes response.
    """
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
                if isinstance(v, str) and HEX_ID.match(v.strip()):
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


def source_url(note_id: str, token: str) -> str:
    return (
        f"https://www.xiaohongshu.com/explore/{note_id}"
        f"?xsec_token={quote(token, safe='')}&xsec_source=pc_user"
    )


# ---------------------------------------------------------------- 投递


class IngestClient:
    """把挖到的条目投给已经在跑的本地服务。

    不直接写 SQLite：同一份队列被两个进程写，短事务虽然不会坏，但
    「capture 和 serve 谁先启动」会变成排查不完的时序问题。走 HTTP 就只有
    一个写入者，而且复用了服务端那套校验。
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.port = 0
        self.token = ""

    def discover(self) -> bool:
        try:
            data = json.loads(self.cfg.runtime_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        self.port = int(data.get("port") or 0)
        self.token = str(data.get("token") or "")
        if not self.port or not self.token:
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/ping", timeout=3) as r:
                info = json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            return False
        return info.get("app") == "xhs-likes-pipeline"

    def send(self, items: list[dict], batch_id: str) -> dict:
        body = json.dumps({"batch_id": batch_id, "items": items}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/ingest",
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


# ---------------------------------------------------------------- 浏览器


_UID_JS = """
() => {
  // __INITIAL_STATE__ 是 Vue 的响应式对象：真正的值包在 ref 里，
  // 直接读 .userId 读到的是 undefined，必须拆 _rawValue/_value。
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
    """返回 (是否登录, userId)。

    不用 cookie 判断：未登录访客同样会拿到 web_session（本次就是被它骗过一次，
    直接进了赞过页的空标签）。只有页面自己认的登录态才算数。
    """
    try:
        r = page.evaluate(_UID_JS) or {}
    except Exception:
        return False, ""
    return bool(r.get("loggedIn")), str(r.get("uid") or "")


def wait_for_login(page, log, timeout_s: int = 300) -> str:
    logged, uid = probe_login(page)
    if logged and uid:
        return uid

    log("[capture] 未登录。浏览器窗口里会显示登录二维码，请用小红书 App 扫码。")
    log(f"[capture] 最多等 {timeout_s} 秒……")
    # 有些布局下二维码不会自己弹，点一下「登录」把它叫出来
    try:
        page.get_by_text("登录", exact=True).first.click(timeout=2500)
    except Exception:
        pass

    deadline = time.monotonic() + timeout_s
    tick = 0
    while time.monotonic() < deadline:
        page.wait_for_timeout(1500)
        tick += 1
        logged, uid = probe_login(page)
        if logged and uid:
            log("[capture] 已登录。")
            return uid
        if tick % 20 == 0:
            log(f"[capture] 仍在等待扫码…… 剩余 {int(deadline - time.monotonic())}s")

    log("[capture] 登录超时。")
    return ""


def classify_guard(raw_url: str, hit: str = "") -> tuple[str, str]:
    """把「页面现在停在哪」分成三类：restricted / unavailable / ok。

    返回值 (判定, 说明)。抽成纯函数是为了能离线测：这类判据写错了不会报错，
    只会表现为「整轮采集莫名停机」，靠真账号复现一次成本太高。
    """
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

    # 真验证页：正文有验证字样，或路径就是验证/登录入口。
    # 只看路径不看查询串——`/404?...&verifyMsg=` 是错误页的常驻参数，
    # 拿它当「验证」会让一条过期 token 停掉整个会话（实测踩过）。
    if hit or path.startswith(("/verify", "/captcha", "/website-login")):
        return "restricted", f"站点要求验证（命中「{hit or path}」）：{raw_url}"

    # 单条笔记不可浏览：404 落地页，或 300031「当前笔记暂时无法浏览」。
    if path.startswith("/404") or err_code == "300031" or "暂时无法浏览" in err_msg:
        return "unavailable", (
            f"笔记不可浏览（error_code={err_code or '-'}，{err_msg or '无说明'}）"
        )
    return "ok", ""


def _profile_lock(profile_dir: Path):
    return store.file_lock(profile_dir.with_name(profile_dir.name + ".lock"), blocking=False)


class BrowserFetch:
    """用已登录的浏览器上下文抓详情页。

    为什么必须走浏览器（2026-11-28 实测，不是推测）：匿名 GET 带 token 能拿到
    200 和一段 `__INITIAL_STATE__`，但里面**没有 note 节点**——157 篇里 137 篇
    是这个结果，只有 token 恰好新鲜的少数能解析。正文是登录后服务端才渲染的，
    所以「后端裸 HTTP」这条路不成立，必须带上登录态。

    用 context.request 而不是新开标签页导航：它复用该上下文的 cookie，不需要
    复现签名，也不会把 cookie 复制到磁盘之外——凭证始终只在 Chrome 的 profile 里。
    """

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
        with _profile_lock(self.profile_dir) as available:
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
                    args=["--disable-blink-features=AutomationControlled"],
                )
                self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
                self._page.goto(HOME, wait_until="domcontentloaded")
                self._page.wait_for_timeout(1200)
                break
            except Exception:
                self.close()
                if attempt == 2:
                    raise
                self.log(
                    f"[fetch] 浏览器启动冲突（第 {attempt + 1}/3 次），"
                    "请确认没有外部 Chrome 占用，5 秒后重试"
                )
                time.sleep(5)

        uid = wait_for_login(self._page, self.log)
        if not uid:
            self.close()
            raise RuntimeError("浏览器未登录，无法抓取详情页")
        self.log("[fetch] 浏览器已登录，详情页改由该上下文抓取（匿名路径已证实不可用）")

    @staticmethod
    def _looks_like_note(html: str) -> bool:
        """便宜的完整性判据：正文页里一定出现 note 数据节点。

        不能用"有 __INITIAL_STATE__"判断——空壳页面同样有，这正是匿名路径
        吃亏的地方：状态码 200、state 也在，就是没有 note。
        """
        return bool(html) and ("noteDetailMap" in html or '"noteId"' in html)

    def _wait_rendered(self) -> str:
        """等正文真的挂上去，返回命中的判据（dom / state / 空串）。

        为什么不能只等固定时长：详情页是客户端渲染，`domcontentloaded` 时
        只有骨架，正文要等数据回来才进 DOM。实测 1.2s 拿到的仍是 37KB 空壳，
        3s 才是 345KB 完整页——之前 774 条全失败就是卡在这个时长上。
        """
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

    # 从**运行时**的 window.__INITIAL_STATE__ 里取 note 数据。
    #
    # 必须取运行时对象，不能取 page.content() 里的 script 文本：那是 SSR 直出的
    # 原始 state，服务端这次可能压根没填 note（`noteDetailMap` 是空 Map），
    # 真实数据是前端拿到接口响应后写进 JS 对象的。两者的差异是 2026-11-28
    # 一整批抓取失败的根因——判据看运行时（有数据）→ 内容取文本（没数据）。
    #
    # Map 不是 JSON 可序列化的，JSON.stringify 会得到 `{}`，所以先转普通对象。
    # undefined 统一成 null，避免字段在序列化时被静默丢掉。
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

    # 验证页特征。命中就不是"这一篇拿不到"，而是整个会话被风控了：继续逐条
    # 请求只会把登录态标记得更重，所以必须抛 SiteRestricted 让上层停机。
    _RESTRICT_JS = """() => {
        const u = location.href || '';
        const t = document.title || '';
        const b = (document.body && document.body.innerText || '').slice(0, 600);
        const marks = ['安全验证','请完成验证','拖动滑块','人机验证','访问过于频繁',
                       '操作过于频繁','当前访问异常','异常流量','请稍后再试','网络环境异常'];
        const hit = marks.find(m => b.includes(m) || t.includes(m)) || '';
        return {url: u, title: t, hit};
    }"""

    def _check_restricted(self) -> None:
        """区分三种情况：真风控 / 单条笔记不可浏览 / 正常。

        判据见 classify_guard：之前只看整条 URL 里有没有 `verify`，结果被
        `/404?...&verifyMsg=` 这个查询参数骗了——那是「当前笔记暂时无法浏览」
        （error_code=300031）的落地页，不是验证页。误判的代价不是多一条
        invalid，而是整轮采集直接停机：128 条待抓里只要有一条 token 过期，
        队列就再也推不动。
        """
        try:
            r = self._page.evaluate(self._RESTRICT_JS) or {}
        except Exception:
            return

        verdict, why = classify_guard(r.get("url") or "", (r.get("hit") or "").strip())
        if verdict == "restricted":
            raise detail.SiteRestricted(why)
        if verdict == "unavailable":
            raise detail.NoteUnavailable(why)

    def _content(self, tries: int = 3) -> str:
        """读 DOM。页面在跳转时 content() 会直接抛异常，等一下再读。

        风控生效时服务端会把详情页转走，导航一直不停，重试也拿不到——那种情况
        由 _check_restricted 提前拦住，不走这里。
        """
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

        # 刻意不再走 context.request：它的 TLS 指纹不是 Chrome 的，实测被
        # ECONNRESET 直接重置，而同一时刻 page.goto 畅通。用它只会白耗额度、
        # 再退回导航，等于每篇多送一次可疑请求。
        self._pace()

        try:
            self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            raise detail.DetailError(f"浏览器导航失败: {e}", retryable=True) from e

        # 先看是不是被转到了验证页，再决定要不要继续读内容
        self._check_restricted()

        ready = self._wait_rendered()
        html = self._content()

        # 用运行时 state 替换 DOM 里那一段 SSR 文本，让存档的 HTML 自带真数据。
        # 这样做而不是另起一套 DOM 解析：解析层只认 __INITIAL_STATE__，改一处
        # 就够，而且存下来的 HTML 之后 reparse 仍然可用。
        try:
            runtime = self._page.evaluate(self._RUNTIME_NOTE_JS) or ""
        except Exception:
            runtime = ""

        if runtime:
            html = detail.replace_state(html, runtime)
        elif not self._looks_like_note(html):
            # 运行时没有 note，DOM 也没有：先排除被转走（风控），再判空壳。
            # 这两件事的处置完全不同——空壳值得重试，被风控要立刻停。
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
        """发请求前先过速率闸门（见 pacing 模块）。

        这里不再自己算 sleep：固定延时控制不了速率——单条处理变快（视频笔记
        只有 1 个媒体、无 OCR，3.7s 就结束）时，延时会直接被处理时间吞掉，
        实测吞吐会从 7 条/分钟涨到 16 条/分钟。速率要按"每分钟多少次"定，
        再倒推等待。
        """
        pacing.DOC.wait()

    def _after_note(self) -> None:
        """一篇处理完之后：记一次，到点做长停顿。"""
        pacing.DOC.tick()

    def fetch_image(self, url: str) -> tuple[bytes, str]:
        """在已登录页面里取图片字节，给下载器的 403 降级通道用。

        刻意用 page.evaluate 里的 fetch，而不是 context.request：后者的 TLS
        指纹不是 Chrome 的，实测会被 ECONNRESET 直接重置（见 __call__ 注
        释）。页面内 fetch 的指纹、cookie 与 Referer 都是浏览器自身的，
        既能在 CDN 开始校验来源时通过，也不会把凭证复制到服务代码里。

        返回 (bytes, content_type)；HTTP 非 200 抛异常，由调用方记原因。
        """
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
        """先关上下文再停 playwright；幂等，启动重试循环里会反复调用。"""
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
        self.profile_dir = cfg.data_dir / "browser-profile"
        self.pending_ids: list[str] = []  # CDP requestId 队列
        self.seen: set[str] = set()
        self.pending_pairs: dict[str, str] = {}
        self.rejected: set[str] = set()
        self.new_count = 0
        self.dup_count = 0
        # 诊断计数。采集"静默成功 0 条"是最难查的故障：分不清是没登录、
        # 接口没发、还是挖掘规则没命中。这三个数能把三种情况分开。
        self.api_seen: set[str] = set()
        self.body_with_token = 0
        self.body_matched = 0

    # -------------------------------------------------- CDP 旁听

    def _on_response(self, params: dict) -> None:
        """只记 requestId，不在这里读 body。

        sync API 在事件回调里再调一次驱动，容易踩到重入问题；把"记下来"和
        "取内容"分开，主循环统一取，代价是多一次往返，稳定性换得回来。
        """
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
            rid = params.get("requestId")
            if rid:
                self.pending_ids.append(rid)
        except Exception:
            pass

    def _drain(self, cdp) -> int:
        got = 0
        while self.pending_ids:
            rid = self.pending_ids.pop(0)
            try:
                body = cdp.send("Network.getResponseBody", {"requestId": rid})
            except Exception:
                continue  # body 已被回收，跳过
            text = body.get("body") or ""
            if body.get("base64Encoded"):
                try:
                    text = base64.b64decode(text).decode("utf-8", "replace")
                except Exception:
                    continue
            if not any(key in text for key in _TOKEN_KEYS):
                continue  # 便宜的预筛：绝大多数响应不含目标字段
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
        self._push()
        return got

    def _push(self) -> None:
        pairs = list(self.pending_pairs.items())
        for offset in range(0, len(pairs), MAX_BATCH_ITEMS):
            items = [
                {"note_id": nid, "source_url": source_url(nid, tok), "capture_via": "browser"}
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
        """窗口留在原地等用户关，用于人工核对页面到底加载成了什么。"""
        while not page.is_closed():
            page.wait_for_timeout(1000)

    # -------------------------------------------------- 主流程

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

        with _profile_lock(self.profile_dir) as available:
            if not available:
                self.log("[capture] Chrome 正在采集列表或抓取详情，等当前任务结束后重试。")
                return 1
            return self._run_browser()

    def _run_browser(self) -> int:
        from playwright.sync_api import sync_playwright

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.log(f"[capture] 浏览器配置目录 {self.profile_dir}（登录态只存在这里）")

        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                str(self.profile_dir),
                channel="chrome",          # 用系统 Chrome，不额外下 chromium
                headless=False,
                viewport={"width": 1280, "height": 900},
                args=["--disable-blink-features=AutomationControlled"],
            )
            page = None
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(HOME, wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
                uid = wait_for_login(page, self.log)
                if not uid:
                    return 1

                page.wait_for_timeout(SETTLE_MS)
                self.log(f"[capture] 用户 {uid}，进入赞过页")
                cdp = ctx.new_cdp_session(page)
                cdp.send("Network.enable")
                cdp.on("Network.responseReceived", self._on_response)
                page.goto(LIKES_URL.format(uid=uid), wait_until="domcontentloaded")
                page.wait_for_timeout(SETTLE_MS + 1200)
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

            # 鼠标先随机挪一下，再滚：纯 scrollTo 不产生鼠标事件，太不像人
            try:
                page.mouse.move(
                    random.randint(300, 900), random.randint(200, 700), steps=random.randint(3, 8)
                )
                page.mouse.wheel(0, random.randint(500, 900))
            except Exception as e:
                self.log(f"[capture] 滚动失败：{e}")
                return 1

            page.wait_for_timeout(random.randint(1400, 2600))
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
