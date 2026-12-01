"""Validate archive fields and write the on-disk note format."""

from __future__ import annotations

import errno
import gzip
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 3

DONE_STATUS = ("ok", "partial")

# Accept known hexadecimal note ID variants.
NOTE_ID_RE = re.compile(r"^[0-9a-f]{16,32}$", re.I)

_SEG_BAD = re.compile(r'[<>:"|?*\x00-\x1f]')
_MAX_DEPTH = 3


class ValidationError(ValueError):
    """An invalid archive field input."""


def now_iso() -> str:
    """Return the current timestamp with the local timezone offset."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def validate_note_id(note_id: str) -> str:
    if not isinstance(note_id, str) or not NOTE_ID_RE.fullmatch(note_id):
        raise ValidationError(f"note_id 非法: {note_id!r}（应为 16–32 位十六进制）")
    return note_id.lower()


def validate_target(target: str) -> str:
    """Validate a relative vault target without normalizing user input."""
    if not isinstance(target, str) or not target.strip():
        raise ValidationError("迁移目标不能是空字符串")
    if target != target.strip():
        # Preserve the caller's exact path and reject accidental surrounding whitespace.
        raise ValidationError(f"迁移目标首尾不允许空格: {target!r}")
    t = target

    if t.startswith("/") or t.endswith("/"):
        raise ValidationError(f"迁移目标不能以 / 开头或结尾: {target!r}")
    if t.startswith("\\") or t.endswith("\\"):
        raise ValidationError(f"迁移目标不能以反斜杠开头或结尾: {target!r}")
    if "~" in t or ".." in t:
        raise ValidationError(f"迁移目标不能含 ~ 或 ..: {target!r}")
    if "://" in t or re.match(r"^[a-zA-Z]:", t):
        raise ValidationError(f"迁移目标不能含协议头或盘符: {target!r}")
    if _SEG_BAD.search(t):
        raise ValidationError(f"迁移目标含非法字符: {target!r}")

    parts = t.split("/")
    if len(parts) > _MAX_DEPTH:
        raise ValidationError(f"迁移目标层级不得超过 {_MAX_DEPTH} 层: {target!r}")
    for p in parts:
        if not p.strip():
            raise ValidationError(f"迁移目标含空路径段: {target!r}")
        if p != p.strip():
            raise ValidationError(f"路径段首尾不允许空格: {target!r}")
        if p == ".":
            raise ValidationError(f"迁移目标含 . 路径段: {target!r}")
    return t


def validate_targets(targets: Any) -> list[str]:
    """Reject the entire target list if any entry is invalid."""
    if targets is None:
        return []
    if not isinstance(targets, list):
        raise ValidationError("migrate_targets 必须是数组")
    out: list[str] = []
    for t in targets:
        v = validate_target(t)
        if v not in out:
            out.append(v)
    return out


def content_hash(title: str, desc: str) -> str:
    """Hash title and text independently of expiring media URLs."""
    h = hashlib.sha256()
    h.update((title or "").encode("utf-8"))
    h.update(b"\x00")
    h.update((desc or "").encode("utf-8"))
    return "sha256:" + h.hexdigest()


def note_dir(root: Path, note_id: str) -> Path:
    return Path(root) / f"note_{note_id}"


def images_dir(root: Path, note_id: str) -> Path:
    return note_dir(root, note_id) / "images"


@contextmanager
def file_lock(path: Path, *, blocking: bool = True):
    """Lock a stable on-disk path across processes. Keep the file after unlocking."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
                msvcrt.locking(lock.fileno(), mode, 1)
            else:
                import fcntl

                mode = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
                fcntl.flock(lock.fileno(), mode)
        except OSError as exc:
            if blocking or exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            yield False
            return
        try:
            yield True
        finally:
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def _atomic_write(path: Path, data: str | bytes) -> None:
    """Replace the destination only after the sibling temporary file is complete."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=path.suffix)
    try:
        binary = isinstance(data, bytes)
        mode = "wb" if binary else "w"
        extra = {} if binary else {"encoding": "utf-8", "newline": "\n"}
        with os.fdopen(fd, mode, **extra) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    _atomic_write(path, text)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    _atomic_write(path, data)


def write_meta(root: Path, note_id: str, meta: dict) -> Path:
    p = note_dir(root, note_id) / "meta.json"
    atomic_write_text(p, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    return p


def read_meta(root: Path, note_id: str) -> dict | None:
    p = note_dir(root, note_id) / "meta.json"
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    return meta if isinstance(meta, dict) else None


def is_done(root: Path, note_id: str) -> bool:
    """Check archive status and whether the expected images were recorded."""
    meta = read_meta(root, note_id)
    if not meta or meta.get("note_id") != note_id:
        return False
    status = meta.get("source_status")
    if status not in DONE_STATUS:
        return False

    # The expected images include the cover of a video note.
    if int(meta.get("image_count") or 0) > len(meta.get("media") or []):
        return False
    return True


def new_meta(
    note_id: str,
    source_url: str,
    capture_via: str = "xhr",
    pipeline_version: str = "",
) -> dict:
    """Create a metadata record with defaults in stable field order."""
    return {
        "schema_version": SCHEMA_VERSION,
        "note_id": note_id,
        "source_url": source_url,
        "capture_time": now_iso(),
        "title": "",
        "tags": [],
        "author_nickname": "",
        "note_type": "image",
        "publish_time": "",
        "like_count": 0,
        "collect_count": 0,
        "comment_count": 0,
        "comment_captured_count": 0,
        "image_count": 0,
        "content_hash": "",
        "source_status": "pending",
        "capture_via": capture_via,
        "media": [],
        "system_suggest_category": "",
        "system_suggest_confidence": "low",
        "system_suggest_model": "",
        "system_suggest_at": "",
        "human_final_category": "",
        "human_updated_at": "",
        "review_status": "pending",
        "migrate_targets": [],
        "need_further_process": True,
        "pipeline_version": pipeline_version,
    }


HUMAN_FIELDS = (
    "human_final_category",
    "human_updated_at",
    "review_status",
    "migrate_targets",
    "need_further_process",
)


def merge_preserving_human(old: dict | None, fresh: dict) -> dict:
    """Keep review decisions across repeated archive writes."""
    if not old:
        return fresh
    for k in HUMAN_FIELDS:
        if k in old:
            fresh[k] = old[k]
    return fresh


def write_raw_text(root: Path, note_id: str, title: str, desc: str) -> None:
    """Write the title and body separated by a blank line."""
    body = (desc or "").strip()
    text = f"# {title.strip()}\n\n{body}\n" if title.strip() else f"{body}\n"
    atomic_write_text(note_dir(root, note_id) / "raw_text.md", text)


def write_ocr_text(root: Path, note_id: str, blocks: list[tuple[str, str]]) -> int:
    """Write recognized text in media order with image names."""
    usable = [(f, t) for f, t in blocks if t and t.strip()]
    if not usable:
        p = note_dir(root, note_id) / "ocr_text.md"
        try:
            p.unlink()  # Remove stale OCR output when this run yields no text.
        except OSError:
            pass
        return 0
    parts = []
    for i, (fname, text) in enumerate(usable, 1):
        parts.append(f"## [{i}] {fname}\n\n{text.strip()}\n")
    atomic_write_text(note_dir(root, note_id) / "ocr_text.md", "\n".join(parts))
    return len(usable)


def write_comments(root: Path, note_id: str, comments: list[dict]) -> int:
    if not comments:
        return 0
    lines = ["# 评论摘要", ""]
    for c in comments:
        who = c.get("author") or "匿名"
        like = c.get("like_count") or 0
        tag = "（作者）" if c.get("is_author") else ("（置顶）" if c.get("is_pinned") else "")
        lines.append(f"- **{who}**{tag} · {like} 赞：{(c.get('text') or '').strip()[:300]}")
    atomic_write_text(note_dir(root, note_id) / "comments.md", "\n".join(lines) + "\n")
    return len(comments)


def comments_stash_path(state_dir: Path, note_id: str) -> Path:
    return Path(state_dir) / "comments" / f"{note_id}.json"


def stash_comments(state_dir: Path, note_id: str, comments: list[dict]) -> int:
    p = comments_stash_path(state_dir, note_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps(comments[:20], ensure_ascii=False, indent=2) + "\n")
    return len(comments[:20])


def pop_stashed_comments(state_dir: Path, note_id: str) -> list[dict]:
    """Read and remove staged comments once the note is available."""
    p = comments_stash_path(state_dir, note_id)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []
    finally:
        try:
            p.unlink()
        except OSError:
            pass


def archive_html(root: Path, note_id: str, html: str) -> None:
    """Keep the original HTML as a gzip file for replay."""
    atomic_write_bytes(
        note_dir(root, note_id) / "detail.html.gz",
        gzip.compress(html.encode("utf-8"), compresslevel=6),
    )


def read_archived_html(root: Path, note_id: str) -> str | None:
    p = note_dir(root, note_id) / "detail.html.gz"
    if not p.exists():
        return None
    try:
        return gzip.decompress(p.read_bytes()).decode("utf-8", "replace")
    except (OSError, EOFError):
        return None
