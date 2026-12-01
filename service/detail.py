"""Parse note details from archived HTML and inspect unauthenticated responses."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

DETAIL_URL = "https://www.xiaohongshu.com/explore/{note_id}?xsec_token={token}&xsec_source={source}"

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(.+?)\s*</script>", re.S)
# Embedded state can contain JavaScript Map literals.
_MAP_LIT = re.compile(r"new Map\(\s*(\[.*?\])?\s*\)", re.S)
_DEAD_MARKERS = (
    "当前笔记暂时无法浏览",
    "笔记不存在",
    "页面不见了",
    "你访问的页面不见了",
)
# Check these only when the page has no note data.
_LOGIN_MARKERS = (
    "扫码登录",
    "手机号登录",
    "登录后查看",
    "请先登录",
    "登录发现更多精彩",
)


class DetailError(Exception):
    """A note fetch or parse error that may be retried."""

    def __init__(self, msg: str, retryable: bool = False):
        super().__init__(msg)
        self.retryable = retryable


class SiteRestricted(Exception):
    """Platform access was restricted. Stop the session and preserve queued jobs."""


class NoteUnavailable(DetailError):
    """An individual note is unavailable, such as a deleted note or an expired link."""


def _query_param(url: str, key: str, default: str) -> str:
    try:
        vals = parse_qs(urlsplit(url).query).get(key) or []
    except ValueError:
        return default
    return vals[0] if vals else default


def token_of(url: str) -> str:
    return _query_param(url, "xsec_token", "")


def source_of(url: str) -> str:
    return _query_param(url, "xsec_source", "pc_user")


def build_url(note_id: str, token: str, source: str = "pc_user") -> str:
    """Encode the entire token so reserved query characters survive."""
    return DETAIL_URL.format(note_id=note_id, token=quote(token, safe=""), source=source)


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
        raise DetailError(
            f"HTTP {e.code}",
            retryable=e.code in (408, 425, 429) or e.code >= 500,
        ) from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise DetailError(f"网络错误: {e}", retryable=True) from e


def _obj_to_pairs(m: re.Match) -> str:
    """Convert a JavaScript Map into an object when every key is a string."""
    args = (m.group(1) or "").strip()
    if not args:
        return "{}"

    try:
        pairs = json.loads(args)
    except json.JSONDecodeError:
        return m.group(0)  # Leave unsupported values for the JSON parser to report.

    if not isinstance(pairs, list):
        return m.group(0)
    obj = {}
    for item in pairs:
        if not (isinstance(item, list) and len(item) == 2 and isinstance(item[0], str)):
            return m.group(0)
        obj[item[0]] = item[1]
    return json.dumps(obj, ensure_ascii=False)


def extract_state(html: str) -> dict:
    """Read the embedded initial state and normalize supported JavaScript literals."""
    m = _STATE_RE.search(html or "")
    if not m:
        raise DetailError("页面内没有 __INITIAL_STATE__", retryable=False)

    blob = m.group(1).strip()
    # Strip the trailing script terminator.
    blob = blob.rstrip().rstrip(";").strip()

    try:
        return json.loads(blob)
    except json.JSONDecodeError:
        pass

    fixed = re.sub(r"\bundefined\b", "null", blob)
    fixed = re.sub(r"\bNaN\b", "null", fixed)
    fixed = re.sub(r"\bInfinity\b", "null", fixed)
    fixed = _MAP_LIT.sub(_obj_to_pairs, fixed)
    try:
        return json.loads(fixed)
    except json.JSONDecodeError as e:
        raise DetailError(f"__INITIAL_STATE__ 无法解析: {e}", retryable=False) from e


def replace_state(html: str, state_json: str) -> str:
    """Replace or insert the embedded state so archived HTML can be reparsed."""
    m = _STATE_RE.search(html or "")
    if m:
        return html[: m.start(1)] + state_json + html[m.end(1):]
    return f"<script>window.__INITIAL_STATE__={state_json}</script>" + (html or "")


def pick_note(state: dict, note_id: str) -> dict:
    """Read the requested note, falling back to any note found for caller validation."""
    note_state = state.get("note") or {}
    detail_map = note_state.get("noteDetailMap") or {}

    node = detail_map.get(note_id)
    if not isinstance(node, dict) and detail_map:
        # The caller checks for a different note ID after a redirect.
        node = next((v for v in detail_map.values() if isinstance(v, dict)), None)

    if isinstance(node, dict):
        note = node.get("note")
        if isinstance(note, dict) and note:
            return note

    # Some pages only expose a noteCard object.
    card = note_state.get("noteCard")
    if isinstance(card, dict) and card:
        return card

    raise DetailError("__INITIAL_STATE__ 内没有 note 数据", retryable=False)


def _num(v: Any) -> int:
    """Normalize interaction counts, including compact counts with Chinese suffixes."""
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
    """Map page-specific flags into the stored note types."""
    t = str(raw or "").lower()
    if t == "video" or has_video:
        return "video"
    if t in ("longtext", "long_text", "article"):
        return "longtext"
    return "image"


def _image_url(item: dict) -> str:
    """Choose the best available URL from an image entry."""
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
    """Return the video URL for metadata."""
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
    """Prefer the supplied title, falling back to the first usable line of text."""
    t = (note.get("title") or "").strip()
    if t:
        return t
    first = (desc or "").strip().split("\n")[0].strip()
    if not first:
        return ""
    first = re.sub(r"^(?:\s*#[^#\n]{1,40}#)+", "", first).strip()
    return first[:80]


def publish_time(note: dict) -> str:
    """Normalize the page's millisecond timestamp or string."""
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
    """Extract a normalized record for the requested note."""
    if not (html or "").strip():
        raise DetailError("空响应", retryable=True)

    state = extract_state(html)

    note = pick_note(state, note_id)

    real_id = str(note.get("noteId") or note.get("note_id") or note_id)
    if real_id != note_id:
        # Never store another note's text under the requested ID.
        raise DetailError(f"详情页 note_id 不匹配（期望 {note_id}，得到 {real_id}）", retryable=False)

    desc = (note.get("desc") or "").strip()
    interact = note.get("interactInfo") or note.get("interact_info") or {}
    ntype = normalize_type(note.get("type"), bool(note.get("video")))

    images = image_urls(note)
    if ntype == "video":
        # Keep only the first image as the video cover.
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
    """Recognize note-unavailable markers even on pages that return HTTP 200."""
    if not html:
        return True
    if "__INITIAL_STATE__" not in html:
        return True
    return any(m in html for m in _DEAD_MARKERS)


def split_url(text: str) -> tuple[str, str, str]:
    """Read the note ID, token, and source from a link or pasted share text."""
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

    return note_id, token_of(url), source_of(url)


def diagnose(html: str, note_id: str) -> dict:
    """Classify a saved detail page without contacting the site."""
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
