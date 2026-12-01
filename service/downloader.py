"""Download, validate, and atomically store note images."""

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
    for e in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"):
        if url.lower().split("?")[0].endswith(e):
            return ".jpg" if e == ".jpeg" else e
    return ".jpg"


def _validate(data: bytes, ctype: str) -> None:
    if not data:
        raise DownloadError("空响应体")
    # Reject HTML error pages returned with a successful HTTP status.
    if ctype and not ctype.lower().startswith("image/"):
        raise DownloadError(f"返回的不是图片: {ctype}")


def _save(data: bytes, ctype: str, url: str, dest_dir: Path, index: int) -> Path:
    ext = _ext_for(ctype, url)
    dest = Path(dest_dir) / f"{index:02d}{ext}"
    store.atomic_write_bytes(dest, data)
    return dest


def download(url: str, dest_dir: Path, index: int, timeout: float = 30.0) -> Path:
    """Fetch one image directly and return its saved path."""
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
) -> Path:
    """Fetch bytes through an injected transport and run the same validation."""
    try:
        data, ctype = fetch_bytes(url)
    except Exception as e:
        raise DownloadError(f"浏览器通道失败: {e}") from e
    _validate(data, ctype)
    return _save(data, ctype, url, dest_dir, index)


_RETRY_DELAYS = (1.2, 3.0, 6.0)


def download_all(
    urls: list[str],
    dest_dir: Path,
    retries: int = 3,
    fallback=None,
    channel_sink: list[str] | None = None,
) -> tuple[list[tuple[int, Path, str]], list[tuple[int, str, str]]]:
    """Download images in order and report failures per image."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    ok: list[tuple[int, Path, str]] = []
    bad: list[tuple[int, str, str]] = []
    for i, u in enumerate(urls, 1):
        if i > 1:
            pacing.IMG.wait()
        path: Path | None = None
        last: str = ""
        channel = "none"
        for attempt in range(retries + 1):
            try:
                path = download(u, dest_dir, i)
                channel = "direct"
                break
            except DownloadError as e:
                last = str(e)
                if fallback is not None and "HTTP 403" in last:
                    try:
                        path = download_via(u, dest_dir, i, fallback)
                        channel = "browser"
                    except DownloadError as e2:
                        last = f"{last}；{e2}"
                    break
                if attempt < retries:
                    time.sleep(_RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)])
        if path is None:
            bad.append((i, u, last))
        else:
            ok.append((i, path, u))
        if channel_sink is not None:
            channel_sink.append(channel)
    return ok, bad
