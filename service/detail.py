"""详情页 HTML 解析：html in，dict out。

HTML 内嵌 `window.__INITIAL_STATE__`，路径 `note.noteDetailMap[note_id].note`，
含 desc / imageList / type / tagList / interactInfo / time / user。解析是纯函数，
可完全离线单测。

注意：早期设想"带 xsec_token 匿名 GET 即可取正文"已被实测推翻——匿名请求只得到
没有 note 节点的空壳。生产抓取一律走 BrowserFetch 的登录态；这里的 fetch_html
仅保留给 probe 诊断和 --no-browser 排查路径。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

DETAIL_URL = "https://www.xiaohongshu.com/explore/{note_id}?xsec_token={token}&xsec_source={source}"

# 桌面 Chrome。不带 UA 的 python-urllib 特征太明显；这不是伪装，是"别用默认值"。
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(.+?)\s*</script>", re.S)
# state 里会混进 `new Map([])` 这类 JS 字面量，不是合法 JSON
_MAP_LIT = re.compile(r"new Map\(\s*(\[.*?\])?\s*\)", re.S)
# 页面失败态：token 过期/笔记私密时服务端会渲染这段话
_DEAD_MARKERS = (
    "当前笔记暂时无法浏览",
    "笔记不存在",
    "页面不见了",
    "你访问的页面不见了",
)
# 登录墙特征。只在"拿不到正文"时才用来区分原因，不是独立的判定依据：
# 正常页面顶栏里也可能出现"登录"字样，拿它当成功/失败判据一定会误判。
_LOGIN_MARKERS = (
    "扫码登录",
    "手机号登录",
    "登录后查看",
    "请先登录",
    "登录发现更多精彩",
)


class DetailError(Exception):
    """详情拿不到。retryable 决定 worker 是重试还是直接记 invalid。"""

    def __init__(self, msg: str, retryable: bool = False):
        super().__init__(msg)
        self.retryable = retryable


class SiteRestricted(Exception):
    """站点把页面转到了验证/登录页——整个会话被风控，不是单条笔记的问题。

    必须和 DetailError 分开：单条失败可以重试或记 dead，但这类失败如果还继续
    逐条请求，只会把登录态标记得更重。上层收到它要立刻停整个消费循环，把作业
    放回队列（不消耗 attempts），冷却后再续。
    """


class NoteUnavailable(DetailError):
    """这条笔记此刻打不开（token 过期 / 已删除 / 300031「当前笔记暂时无法浏览」）。

    为什么单列一类：它长得像风控——同样是 302 到另一个页面——但处置完全相反。
    笔记不可浏览只是这一条的事，记 invalid 等下次采集拿到新 token 再复活；
    把它当风控会让一条过期 token 直接把整个会话停掉，128 条待抓跑不动。
    实测判据：重定向到 `/404?source=/404/sec_xxx&error_code=300031
    &error_msg=当前笔记暂时无法浏览`，页面标题里根本没有验证字样。
    """


def build_url(note_id: str, token: str, source: str = "pc_user") -> str:
    """token 整体编码：它本身可能带 + / = 这些会把 query 拆坏的字符。"""
    return DETAIL_URL.format(note_id=note_id, token=quote(token, safe=""), source=source)


# ---------------------------------------------------------------- 抓取


def fetch_html(url: str, timeout: float = 20.0) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Cache-Control": "no-cache",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            return raw.decode(charset, "replace")
    except urllib.error.HTTPError as e:
        # 429/5xx 是"等一下再来"，403/404 是"这篇没了"，处置完全不同。
        raise DetailError(
            f"HTTP {e.code}",
            retryable=e.code in (408, 425, 429) or e.code >= 500,
        ) from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise DetailError(f"网络错误: {e}", retryable=True) from e


# ---------------------------------------------------------------- 解析


def _obj_to_pairs(m: re.Match) -> str:
    """`new Map([["a",1],["b",2]])` → `{"a":1,"b":2}`。

    只认「键是字符串字面量」的两元组，其余一律不动——赌错一处会把正常数据
    改坏，而这里宁可解析失败给出明确报错，也不能悄悄产出错值。
    """
    args = (m.group(1) or "").strip()
    if not args:
        return "{}"

    try:
        pairs = json.loads(args)
    except json.JSONDecodeError:
        return m.group(0)  # 认不动就原样留着，让后面的 JSON 错误暴露出来

    if not isinstance(pairs, list):
        return m.group(0)
    obj = {}
    for item in pairs:
        if not (isinstance(item, list) and len(item) == 2 and isinstance(item[0], str)):
            return m.group(0)
        obj[item[0]] = item[1]
    return json.dumps(obj, ensure_ascii=False)


def extract_state(html: str) -> dict:
    """从 HTML 里抠出 __INITIAL_STATE__。

    三个坑（都实测踩过）：
      1. 序列化结果里有裸 `undefined`，不是合法 JSON
      2. 结尾可能带 `;` 或后续脚本，不能直接整体 parse
      3. 会混进 `new Map([])` 这类 JS 字面量（2026-11-28 实测）

    第 3 条最阴：`AiNoteDetailStore.noteDetailMap` 是空 `new Map([])`，它让整个
    31KB 的 state 解析失败，而真正要的 `note.noteDetailMap` 就在同一段里、数据
    完好。一个无关的空 Map 把整页数据毙掉，报错还指向 JSON 语法，完全看不出是
    谁干的。所以容错必须覆盖它，不能只处理 undefined。
    """
    m = _STATE_RE.search(html or "")
    if not m:
        raise DetailError("页面内没有 __INITIAL_STATE__", retryable=False)

    blob = m.group(1).strip()
    # 去掉尾部分号；只剥右侧，正文里可能出现 `;`
    blob = blob.rstrip().rstrip(";").strip()

    try:
        return json.loads(blob)
    except json.JSONDecodeError:
        pass

    # 兜底：把 JS 字面量替换成 JSON 合法值。
    fixed = re.sub(r"\bundefined\b", "null", blob)
    fixed = re.sub(r"\bNaN\b", "null", fixed)
    fixed = re.sub(r"\bInfinity\b", "null", fixed)
    fixed = _MAP_LIT.sub(_obj_to_pairs, fixed)
    try:
        return json.loads(fixed)
    except json.JSONDecodeError as e:
        raise DetailError(f"__INITIAL_STATE__ 无法解析: {e}", retryable=False) from e


def replace_state(html: str, state_json: str) -> str:
    """把 HTML 里的 __INITIAL_STATE__ 换成新值；原页没有就前置一段 script。

    浏览器抓取拿到的是运行时对象，而 DOM 里的 script 是 SSR 直出的旧值（常常
    没有 note 节点）。存档要用前者，替换规则属于这一层——不该让调用方去碰
    正则的捕获组边界。
    """
    m = _STATE_RE.search(html or "")
    if m:
        return html[: m.start(1)] + state_json + html[m.end(1):]
    return f"<script>window.__INITIAL_STATE__={state_json}</script>" + (html or "")


def pick_note(state: dict, note_id: str) -> dict:
    """取 note 对象。优先按 note_id 精确取，取不到再退回第一个。

    详情页有时把 note 挂在 noteDetailMap 下，有时挂 noteCard；两种都要认。
    """
    note_state = state.get("note") or {}
    detail_map = note_state.get("noteDetailMap") or {}

    node = detail_map.get(note_id)
    if not isinstance(node, dict) and detail_map:
        # 服务端偶尔回的不是请求的那个 id（重定向/降级），取第一个并让调用方比对
        node = next((v for v in detail_map.values() if isinstance(v, dict)), None)

    if isinstance(node, dict):
        note = node.get("note")
        if isinstance(note, dict) and note:
            return note

    # 兜底：某些页面只有 noteCard
    card = note_state.get("noteCard")
    if isinstance(card, dict) and card:
        return card

    raise DetailError("__INITIAL_STATE__ 内没有 note 数据", retryable=False)


def _num(v: Any) -> int:
    """互动数可能是 1234、'1.2万'、'10+'、''。统一成 int，解析不出来就 0。

    宁可记 0，也不要猜 —— 数字被猜错会直接污染后续"按点赞筛选"的判断。
    """
    if isinstance(v, (int, float)):
        return int(v)
    if not isinstance(v, str):
        return 0
    s = v.strip().replace(",", "")
    if not s:
        return 0
    mult = 1
    if s.endswith("万"):
        mult, s = 10000, s[:-1]
    elif s.endswith("亿"):
        mult, s = 100000000, s[:-1]
    m = re.match(r"^(\d+(?:\.\d+)?)", s)
    if not m:
        return 0
    return int(float(m.group(1)) * mult)


def normalize_type(raw: Any, has_video: bool) -> str:
    """小红书 type 实际是 'normal'（图文）/ 'video'；长文另有标记。

    'normal' 只是"非视频"的意思，映射成 image 才好读。
    """
    t = str(raw or "").lower()
    if t == "video" or has_video:
        return "video"
    if t in ("longtext", "long_text", "article"):
        return "longtext"
    return "image"


def _image_url(item: dict) -> str:
    """从 imageList 的一项里挑一张最合适的 URL。

    优先级：urlDefault（web 默认规格）→ urlPre（预览）→ infoList 里任意 http。
    infoList 有多个规格，取宽度最大的那张——OCR 要的是像素，不是流量。
    """
    for k in ("urlDefault", "url_default", "urlPre", "url"):
        v = item.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v

    best, best_w = "", -1
    for info in item.get("infoList") or item.get("info_list") or []:
        if not isinstance(info, dict):
            continue
        u = info.get("url")
        if not isinstance(u, str) or not u.startswith("http"):
            continue
        w = _num(info.get("width"))
        if w > best_w:
            best, best_w = u, w
    return best


def image_urls(note: dict) -> list[str]:
    out: list[str] = []
    for item in note.get("imageList") or note.get("image_list") or []:
        if isinstance(item, dict):
            u = _image_url(item)
            if u and u not in out:
                out.append(u)
    return out


def video_master_url(note: dict) -> str:
    """视频直链（仅用于记录，一期不下载）。

    一期不做 ASR（N7），存这个字段是为了二期接 ASR 时不必重抓。
    """
    media = ((note.get("video") or {}).get("media") or {}).get("stream") or {}
    for codec in ("h264", "h265", "av1"):
        arr = media.get(codec)
        if isinstance(arr, list):
            for v in arr:
                u = (v or {}).get("masterUrl") or (v or {}).get("master_url")
                if isinstance(u, str) and u.startswith("http"):
                    return u
    return ""


def tags_of(note: dict) -> list[str]:
    out: list[str] = []
    for t in note.get("tagList") or note.get("tag_list") or []:
        name = ""
        if isinstance(t, str):
            name = t
        elif isinstance(t, dict):
            name = t.get("name") or ""
        name = name.strip().lstrip("#")
        if name and name not in out:
            out.append(name)
    return out[:20]


def title_of(note: dict, desc: str) -> str:
    """标题：优先显式 title，其次正文首行。

    小红书 web 端标题常为空（正文即标题），此时取首行并截断——
    不要合成"无标题"，那会让分类器和人工都无从判断。
    """
    t = (note.get("title") or "").strip()
    if t:
        return t
    first = (desc or "").strip().split("\n")[0].strip()
    if not first:
        return ""
    # 去掉首行开头连续的话题标签（#话题# 成对形式），它们不是标题
    first = re.sub(r"^(?:\s*#[^#\n]{1,40}#)+", "", first).strip()
    return first[:80]


def publish_time(note: dict) -> str:
    """发布时间。time 是毫秒时间戳；个别页面给字符串。"""
    raw = note.get("time")
    if isinstance(raw, (int, float)) and raw > 0:
        ts = raw / 1000 if raw > 1e11 else raw
        try:
            return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return ""
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return ""


def parse_detail(html: str, note_id: str) -> dict:
    """HTML → 归一化 notes。

    返回的 dict 与本层之外的字段名解耦：worker 只认这里的键。
    """
    if not (html or "").strip():
        raise DetailError("空响应", retryable=True)

    state = extract_state(html)

    note = pick_note(state, note_id)

    real_id = str(note.get("noteId") or note.get("note_id") or note_id)
    if real_id != note_id:
        # 不静默接受：写错 id 等于把 A 的正文存到 B 的目录里，是最难发现的一类错误
        raise DetailError(f"详情页 note_id 不匹配（期望 {note_id}，得到 {real_id}）", retryable=False)

    desc = (note.get("desc") or "").strip()
    interact = note.get("interactInfo") or note.get("interact_info") or {}
    ntype = normalize_type(note.get("type"), bool(note.get("video")))

    images = image_urls(note)
    if ntype == "video":
        # 视频只留封面一张（imageList 首张）。留全部会让 media[] 与 ocr 顺序失去意义。
        images = images[:1]

    user = note.get("user") or {}
    title = title_of(note, desc)

    if not desc and not title and not images:
        raise DetailError("解析成功但内容全空（疑似占位页）", retryable=False)

    return {
        "note_id": real_id,
        "title": title,
        "desc": desc,
        "tags": tags_of(note),
        "author_nickname": (user.get("nickname") or user.get("nickName") or "").strip(),
        "note_type": ntype,
        "publish_time": publish_time(note),
        "like_count": _num(interact.get("likedCount") or interact.get("liked_count")),
        "collect_count": _num(interact.get("collectedCount") or interact.get("collected_count")),
        "comment_count": _num(interact.get("commentCount") or interact.get("comment_count")),
        "images": images,
        "video_url": video_master_url(note) if ntype == "video" else "",
    }


def is_dead_page(html: str) -> bool:
    """判断是否命中"笔记不可浏览"页面。比 HTTP 状态码可靠：这类页面常返回 200。"""
    if not html:
        return True
    if "__INITIAL_STATE__" not in html:
        return True
    return any(m in html for m in _DEAD_MARKERS)


# ---------------------------------------------------------------- 链接解析


def split_url(text: str) -> tuple[str, str, str]:
    """从链接（或带链接的分享文案）里拆出 (note_id, xsec_token, xsec_source)。

    APP 的"复制链接"给的是整段分享文案，链接夹在中间，所以不能假定输入就是一个 URL。
    token 缺失不报错——由调用方决定这算不算致命（探针要能诊断"缺 token"本身）。
    """
    raw = (text or "").strip()
    m = re.search(r"https?://[^\s\"'<>）)]+", raw)
    url = m.group(0) if m else raw

    hit = re.search(r"/(?:explore|discovery/item)/([0-9a-fA-F]{16,32})", url)
    if not hit:
        hit = re.search(r"\b([0-9a-fA-F]{24})\b", url)
    if not hit:
        if "xhslink.com" in url:
            raise ValueError(
                "这是 xhslink 短链，短链本身不含 note_id（要跳一次才知道）。"
                "请先打开它，再从地址栏复制带 /explore/ 或 /discovery/item/ 的完整链接。"
            )
        raise ValueError("找不到 note_id：链接里应有 /explore/{16–32 位十六进制}")
    note_id = hit.group(1).lower()

    q = parse_qs(urlsplit(url).query)
    token = (q.get("xsec_token") or [""])[0]
    source = (q.get("xsec_source") or ["pc_user"])[0] or "pc_user"
    return note_id, token, source


# ---------------------------------------------------------------- 诊断


def diagnose(html: str, note_id: str) -> dict:
    """对一份详情页 HTML 给出结论。纯函数，不联网，可离线测。

    存在的理由：探针要回答的是"匿名请求到底卡在哪一步"，而不是只回一句"失败"。
    五种结论的处置完全不同——不可浏览该放弃，需登录该改架构，解析失败该改代码。
    """
    if not html:
        return {"verdict": "empty", "detail": "响应体为空", "parsed": None, "login_marker": ""}

    login_marker = next((m for m in _LOGIN_MARKERS if m in html), "")
    parsed, err = None, ""
    try:
        parsed = parse_detail(html, note_id)
    except DetailError as e:
        err = str(e)

    if parsed is not None:
        return {
            "verdict": "ok",
            "detail": "解析成功，正文/图片/互动数齐全",
            "parsed": parsed,
            "login_marker": login_marker,
        }

    dead = next((m for m in _DEAD_MARKERS if m in html), "")
    if dead:
        verdict, detail = "unavailable", f"页面含失效文案「{dead}」"
    elif login_marker:
        verdict, detail = "login_required", f"页面含登录墙特征「{login_marker}」"
    elif "__INITIAL_STATE__" not in html:
        verdict, detail = "no_state", "页面里没有 __INITIAL_STATE__（被拦或前端改版）"
    else:
        verdict, detail = "parse_failed", err or "有 state 但取不到 note 节点"

    return {"verdict": verdict, "detail": detail, "parsed": None, "login_marker": login_marker}
