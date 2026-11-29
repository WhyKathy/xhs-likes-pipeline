"""媒体直链下载。

按 PRD §5.3：图片/封面走普通 GET，不带凭证、不带 Referer——
两个参考实现（Obsidian 导入插件、XHS-Downloader）都是这么做的，说明 CDN 侧不校验来源。
如果哪天开始校验，这里会成片失败，特征是"正文成功、图片全 403"，worker 会落到 partial。
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from pathlib import Path

from . import pacing, store

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_EXT_BY_TYPE = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
}


class DownloadError(Exception):
    pass


def _ext_for(content_type: str, url: str) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in _EXT_BY_TYPE:
        return _EXT_BY_TYPE[ct]
    # URL 里显式带后缀时用它；小红书的 CDN 链接通常没有后缀
    for e in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"):
        if url.lower().split("?")[0].endswith(e):
            return ".jpg" if e == ".jpeg" else e
    return ".jpg"


def _validate(data: bytes, ctype: str) -> None:
    if not data:
        raise DownloadError("空响应体")
    # 有些 CDN 在失败时返回 200 + HTML 错误页，按内容类型挡掉，避免存成假图片
    if ctype and not ctype.lower().startswith("image/"):
        raise DownloadError(f"返回的不是图片: {ctype}")


def _save(data: bytes, ctype: str, url: str, dest_dir: Path, index: int) -> tuple[Path, int]:
    ext = _ext_for(ctype, url)
    dest = Path(dest_dir) / f"{index:02d}{ext}"
    store.atomic_write_bytes(dest, data)
    return dest, len(data)


def download(url: str, dest_dir: Path, index: int, timeout: float = 30.0) -> tuple[Path, int]:
    """裸连接下载到 dest_dir/{index:02d}.{ext}。返回 (路径, 字节数)。

    文件名用序号而非原始 hash：序号是 media[] 顺序与 ocr_text.md 段落对应的根基。
    """
    req = urllib.request.Request(
        url, headers={"User-Agent": _UA, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raise DownloadError(f"HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise DownloadError(f"网络错误: {e}") from e

    _validate(data, ctype)
    return _save(data, ctype, url, dest_dir, index)


def download_via(
    url: str,
    dest_dir: Path,
    index: int,
    fetch_bytes,
) -> tuple[Path, int]:
    """走注入的取字节函数（浏览器 context）下载，走同一套校验与落盘。"""
    try:
        data, ctype = fetch_bytes(url)
    except Exception as e:
        raise DownloadError(f"浏览器通道失败: {e}") from e
    _validate(data, ctype)
    return _save(data, ctype, url, dest_dir, index)


# 退避序列（秒）。总窗口约 10s：实测 403 的封锁窗口在秒级，0.6/1.2s 这种
# 短退避落在窗口内，三次尝试全部失败，等于没有重试。
_RETRY_DELAYS = (1.2, 3.0, 6.0)


def download_all(
    urls: list[str],
    dest_dir: Path,
    retries: int = 3,
    fallback=None,
    channel_sink: list[str] | None = None,
) -> tuple[list[tuple[int, Path, str]], list[tuple[int, str, str]]]:
    """按顺序下载全部。单张失败不影响其它（PRD：partial 是正常状态）。

    重试不是可选优化：图片是正文的一部分（图里常有字），一次网络抖动就把
    这张图永久丢掉、只留一个 partial 记录，之后没人会回来补。

    `retries` 是重试次数，实际尝试 = retries + 1。每次重试的等待取
    `_RETRY_DELAYS`，超出长度后沿用最后一个值。

    `fallback(url) -> (bytes, content_type)` 是可选的浏览器通道：裸连接出现
    HTTP 403 时切过去，而不是继续在 403 窗口里重试（实测约 12 分钟自愈，
    但在那之前整篇会落成 partial）。通道也会更广泛地校验防盗链：一旦 CDN
    开始校验 Referer，特征就是"正文成功、图片全 403"，那时裸连接怎么退避
    都救不回来。

    `channel_sink` 收集每张实际用的通道（direct / browser / none），供调用方
    写进 pipeline_version — 日后能回答"这批图是怎么取到的"。

    返回 (成功列表[(序号, 路径, 源URL)], 失败列表[(序号, 源URL, 原因)])。
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    ok: list[tuple[int, Path, str]] = []
    bad: list[tuple[int, str, str]] = []
    for i, u in enumerate(urls, 1):
        # 图片是独立的一条通道：一篇 18 图的笔记原本会在两秒内打 18 个请求，
        # 实测这正是最先被 403 的地方。速率由 pacing.IMG 统一管。
        if i > 1:
            pacing.IMG.wait()
        last: str = ""
        channel = "none"
        for attempt in range(retries + 1):
            try:
                p, _ = download(u, dest_dir, i)
                channel = "direct"
                ok.append((i, p, u))
                break
            except DownloadError as e:
                last = str(e)
                # 403 直接降级，不退避：封锁窗口以分钟计，秒级重试全落在窗口内。
                if fallback is not None and "HTTP 403" in last:
                    try:
                        p, _ = download_via(u, dest_dir, i, fallback)
                        channel = "browser"
                        ok.append((i, p, u))
                        break
                    except DownloadError as e2:
                        last = f"{last}；{e2}"
                if attempt < retries:
                    delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
                    time.sleep(delay)
        else:
            bad.append((i, u, last))
        if channel_sink is not None:
            channel_sink.append(channel)
    return ok, bad
