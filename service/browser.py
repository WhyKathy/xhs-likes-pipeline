"""浏览器驱动采集。

为什么要有这一层：油猴脚本要求用户自己装扩展、自己进页面、自己找菜单，
第一次用的人卡在「装了但没生效」上的概率，远高于卡在代码逻辑上。这一层把
「启动浏览器 → 扫码登录 → 进入赞过页 → 下滑 → 收集」收成一条命令。

取数方式与脚本**完全一致**：不构造业务请求、不复现 `x-s` 签名，只旁听页面
自己发出的响应。区别只有旁听点——脚本 hook `window.fetch`，这里用 CDP 的
`Network.responseReceived` + `Network.getResponseBody`。

凭证边界：登录由用户亲自扫码完成，cookie 落在 `data/browser-profile/`
（独立 user-data-dir，已在 .gitignore 内），不读系统 Chrome 的 profile，
也不把 cookie 导出到任何地方。下次启动直接复用，不必重复登录。
"""

from __future__ import annotations

import json
import random
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import Config

HOME = "https://www.xiaohongshu.com/explore"
LIKES_URL = "https://www.xiaohongshu.com/user/profile/{uid}?tab=likes"

API_PAT = re.compile(r"/api/sns/web|edith\.xiaohongshu\.com", re.I)
HEX_ID = re.compile(r"^[0-9a-fA-F]{16,32}$")

_ID_KEYS = ("note_id", "noteId", "noteIdStr")
_TOKEN_KEYS = ("xsec_token", "xsecToken")

# 登录后再等这么久才动手，避免刚跳转就滚导致首屏请求还没发
SETTLE_MS = 1800


# ---------------------------------------------------------------- 挖掘


def harvest(obj: object, limit: int = 40000) -> dict[str, str]:
    """递归找出所有「同一层同时有 note_id 和 xsec_token」的对象。

    不猜接口路径：路径改得比结构勤。这里认的是结构特征，与油猴脚本同一条规则，
    所以两边挖出来的东西可以互相校验。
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
    from urllib.parse import quote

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
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return {"error": f"HTTP {e.code}", "results": []}
        except (urllib.error.URLError, OSError) as e:
            return {"error": str(e), "results": []}


# ---------------------------------------------------------------- 浏览器


def _logged_in(ctx) -> bool:
    try:
        for c in ctx.cookies():
            if c.get("name") == "web_session" and c.get("value"):
                return True
    except Exception:
        return False
    return False


_UID_JS = """
() => {
  const hit = (v) => typeof v === 'string' && /^[0-9a-f]{24}$/i.test(v);
  const stack = [window.__INITIAL_STATE__];
  const seen = new Set();
  let n = 0;
  while (stack.length && n++ < 200000) {
    const cur = stack.pop();
    if (!cur || typeof cur !== 'object' || seen.has(cur)) continue;
    seen.add(cur);
    for (const k in cur) {
      const v = cur[k];
      if (hit(v) && /user_?id/i.test(k)) return v.toLowerCase();
      if (v && typeof v === 'object') stack.push(v);
    }
  }
  for (const a of document.querySelectorAll('a[href*="/user/profile/"]')) {
    const m = (a.getAttribute('href') || '').match(/\\/user\\/profile\\/([0-9a-f]{24})/i);
    if (m) return m[1].toLowerCase();
  }
  return '';
}
"""


def resolve_user_id(page, log) -> str:
    for attempt in range(3):
        try:
            uid = page.evaluate(_UID_JS) or ""
        except Exception as e:
            uid = ""
            log(f"[capture] 读取用户 id 失败（第 {attempt + 1} 次）：{e}")
        if uid:
            return str(uid)
        page.wait_for_timeout(1200)
    return ""


def wait_for_login(ctx, page, log, timeout_s: int = 300) -> bool:
    if _logged_in(ctx):
        return True
    log("[capture] 未登录。浏览器窗口里会显示登录二维码，请用小红书 App 扫码。")
    log(f"[capture] 最多等 {timeout_s} 秒……")
    deadline = time.monotonic() + timeout_s
    # 顺手点一下「登录」，有些布局下二维码不会自己弹出来
    try:
        page.get_by_text("登录", exact=True).first.click(timeout=2500)
    except Exception:
        pass
    shown = 0
    while time.monotonic() < deadline:
        if _logged_in(ctx):
            log("[capture] 已登录。")
            return True
        page.wait_for_timeout(1500)
        shown += 1
        if shown % 20 == 0:
            left = int(deadline - time.monotonic())
            log(f"[capture] 仍在等待扫码…… 剩余 {left}s")
    log("[capture] 登录超时。")
    return False


class Capturer:
    def __init__(self, cfg: Config, log, max_rounds: int = 400, idle_limit: int = 3):
        self.cfg = cfg
        self.log = log
        self.max_rounds = max_rounds
        self.idle_limit = idle_limit
        self.profile_dir = cfg.data_dir / "browser-profile"
        self.pending_ids: list[str] = []  # CDP requestId 队列
        self.seen: dict[str, str] = {}
        self.new_count = 0
        self.dup_count = 0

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
            if not API_PAT.search(url):
                return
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
                    import base64

                    text = base64.b64decode(text).decode("utf-8", "replace")
                except Exception:
                    continue
            if "xsec_token" not in text:
                continue  # 便宜的预筛：绝大多数响应不含目标字段
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            pairs = harvest(data)
            if not pairs:
                continue
            fresh = {k: v for k, v in pairs.items() if k not in self.seen}
            if fresh:
                self.seen.update(fresh)
                got += len(fresh)
                self._push(fresh)
        return got

    def _push(self, pairs: dict[str, str]) -> None:
        client = self.client
        items = [
            {"note_id": nid, "source_url": source_url(nid, tok), "capture_via": "browser"}
            for nid, tok in pairs.items()
        ]
        res = client.send(items, batch_id=f"browser-{int(time.time())}")
        for r in res.get("results") or []:
            st = r.get("status")
            if st == "created":
                self.new_count += 1
            elif st in ("exists", "skipped"):
                self.dup_count += 1
            else:
                self.log(f"[capture] {r.get('note_id')} 被拒：{r.get('reason')}")
        if res.get("error"):
            self.log(f"[capture] 投递失败：{res['error']}")
        self.log(
            f"[capture] 本轮 +{len(items)} 条｜累计新入库 {self.new_count}"
            f"｜已在库 {self.dup_count}"
        )

    # -------------------------------------------------- 主流程

    def run(self) -> int:
        from playwright.sync_api import sync_playwright

        self.cfg.ensure()
        self.client = IngestClient(self.cfg)
        if not self.client.discover():
            self.log("[capture] 本地服务没在跑。先另开一个终端执行：python3 -m service serve")
            return 2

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
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                cdp = ctx.new_cdp_session(page)
                cdp.send("Network.enable")
                cdp.on("Network.responseReceived", self._on_response)

                page.goto(HOME, wait_until="domcontentloaded")
                if not wait_for_login(ctx, page, self.log):
                    return 1

                page.wait_for_timeout(SETTLE_MS)
                uid = resolve_user_id(page, self.log)
                if not uid:
                    self.log("[capture] 拿不到你的 user id，无法定位赞过页。")
                    return 1

                self.log(f"[capture] 用户 {uid}，进入赞过页")
                page.goto(LIKES_URL.format(uid=uid), wait_until="domcontentloaded")
                page.wait_for_timeout(SETTLE_MS + 1200)
                self._drain(cdp)

                return self._scroll_loop(page, cdp)
            finally:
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
                break

            page.wait_for_timeout(random.randint(1400, 2600))
            fresh = self._drain(cdp)

            try:
                new_h = page.evaluate("document.documentElement.scrollHeight")
            except Exception:
                new_h = doc_h
            grew = new_h > doc_h
            doc_h = max(doc_h, new_h)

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
            f"[capture] 结束：新入库 {self.new_count} 条，已在库 {self.dup_count} 条。"
        )
        self.log("[capture] 关掉浏览器窗口即可；本地服务会继续串行抓正文/OCR/分类。")
        return 0
