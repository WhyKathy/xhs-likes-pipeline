"""存储层：目录约定、meta 原子写、字段校验。

这一层是整个流水线的契约中心：文件落在哪（目录布局）、写入不会产生半个
文件（原子写）、不合法的字段不落盘（校验前置于落盘），以及按约定格式写
正文 / OCR / 评论 / 原始 HTML 这些附属文件。

不删除任何已有素材：抓取失败只改 source_status，目录保留。
"""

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

# 只有真拿到正文的状态才算处理完毕。partial 是"正文在、附图/OCR/评论缺一部分"，
# 半成品也是成品，不该被反复重抓。
DONE_STATUS = ("ok", "partial")

# note_id 在小红书是 24 位十六进制。放宽到 16–32 位，避免个别形态被误拒。
NOTE_ID_RE = re.compile(r"^[0-9a-f]{16,32}$", re.I)

# 目标路径：A / A/B / A/B/C，相对、无穿越。
_SEG_BAD = re.compile(r'[<>:"|?*\x00-\x1f]')
_MAX_DEPTH = 3


class ValidationError(ValueError):
    """字段不合法。调用方应把它转成 400 / rejected，而不是吞掉。"""


def now_iso() -> str:
    """本地时区的 ISO8601，带偏移。meta 是给人看的，不应该全是 UTC。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def validate_note_id(note_id: str) -> str:
    if not isinstance(note_id, str) or not NOTE_ID_RE.match(note_id):
        raise ValidationError(f"note_id 非法: {note_id!r}（应为 16–32 位十六进制）")
    return note_id.lower()


def validate_target(target: str) -> str:
    """校验单个迁移目标。合法则原样返回，不合法抛 ValidationError。

    规则见 PRD §6.4：不允许绝对路径、穿越、协议头、盘符。
    """
    if not isinstance(target, str) or not target.strip():
        raise ValidationError("迁移目标不能是空字符串")
    if target != target.strip():
        # 不静默 strip：路径段内部的空格是合法的（"AI Agent面试题"），
        # 首尾空格几乎都是手滑，悄悄改掉会让人以为写的是另一个目录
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
    """整组校验：任一项不合法就整体拒绝，不做静默丢弃（PRD §6.4）。"""
    if targets is None:
        return []
    if not isinstance(targets, list):
        raise ValidationError("migrate_targets 必须是数组")
    out: list[str] = []
    for t in targets:
        v = validate_target(t)
        if v not in out:  # 去重但保序
            out.append(v)
    return out


def content_hash(title: str, desc: str) -> str:
    """正文指纹。只算标题 + 正文，不掺图片 URL —— 直链签名会变，掺进去会让 hash 无谓抖动。"""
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
    """先写同目录临时文件再 os.replace。

    直接 open(w) 时若进程被杀，会留下半个文件；而半个 meta.json 比没有 meta.json 更糟 ——
    下次启动无法区分"新条目"和"写坏了的老条目"，幂等判定会失效。
    """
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
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        # meta 坏了不能当成"已存在"跳过，否则这篇永远补不回来。
        return None


def is_done(root: Path, note_id: str) -> bool:
    """幂等判定的唯一依据：meta 可解析，且这条数据本身是可用的。

    `source_status=invalid` 不算完成。之前只看"meta 在不在"，结果踩了一次：
    抓取通道坏掉时，774 条全被写成 invalid 占位；修好通道后重跑，processed
    在 0.0 秒内集体"完成"——因为占位 meta 还在，`is_done` 直接跳过。队列显示
    满了，库里一片空。占位 meta 是"这篇我赞过但现在打不开"的可见性记录，
    不是完成凭据，两件事必须分开判。

    同样地，"图一张都没下到"的 partial 也不算完成。图片不是附件——图里常有
    字，丢了图等于丢了正文的一部分。实测有一批 18 条在某时间窗口里图片全挂，
    被标成 partial 之后就地固化，没有任何人会回来补。

    失效笔记的重复请求由队列控制（invalid → dead，不自动重试，人工 revive），
    不靠这里挡。
    """
    meta = read_meta(root, note_id)
    if not meta or meta.get("note_id") != note_id:
        return False
    status = meta.get("source_status")
    if status not in DONE_STATUS:
        return False

    # 正文说有图、实际没落全：这是缺数据，不是"完成得差一点"。
    # 判据对两种笔记都成立，不再限定图文：视频笔记的 image_count 是封面数（恒 1），
    # media 是封面那一项，所以"封面没下到"同样是 image_count > len(media)。
    # 依据是全量 806 条实测——771 条 ok 的 image_count 与媒体数逐条相等，
    # 没有一条反例，说明这个等式是这个 schema 的不变式。
    # 早先只判图文，导致 27 条视频笔记（403 窗口期采的，0 媒体）被当完成永久固化。
    if int(meta.get("image_count") or 0) > len(meta.get("media") or []):
        return False
    return True


def new_meta(
    note_id: str,
    source_url: str,
    capture_via: str = "xhr",
    pipeline_version: str = "",
) -> dict:
    """按 §6.2 的字段顺序初始化。字段顺序固定，便于人工 diff 与 review 时一眼扫完。"""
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


# 人工字段在流水线重跑时必须原样保留，否则一次重采就把人的判断抹掉了。
HUMAN_FIELDS = (
    "human_final_category",
    "human_updated_at",
    "review_status",
    "migrate_targets",
    "need_further_process",
)


def merge_preserving_human(old: dict | None, fresh: dict) -> dict:
    """重采时保留人工字段。这是"人可以随时重跑"的前提。"""
    if not old:
        return fresh
    for k in HUMAN_FIELDS:
        if k in old:
            fresh[k] = old[k]
    return fresh


def write_raw_text(root: Path, note_id: str, title: str, desc: str) -> None:
    """raw_text.md：首行是标题，空行后是正文。

    标题单独一行而不是拼进正文，是因为二期提取卡片时要把标题当 heading，
    拼在一起就得靠猜哪一行是标题。
    """
    body = (desc or "").strip()
    text = f"# {title.strip()}\n\n{body}\n" if title.strip() else f"{body}\n"
    atomic_write_text(note_dir(root, note_id) / "raw_text.md", text)


def write_ocr_text(root: Path, note_id: str, blocks: list[tuple[str, str]]) -> int:
    """blocks: [(文件名, 文本)]。按 media 顺序拼接，并保留文件名对应关系（PRD §8.4）。

    返回写入的块数。0 表示全部为空，此时不生成文件 —— 一个全空的 ocr_text.md
    会让下游误以为"OCR 跑过且没文字"，与"没跑 OCR"是两件事。
    """
    usable = [(f, t) for f, t in blocks if t and t.strip()]
    if not usable:
        p = note_dir(root, note_id) / "ocr_text.md"
        try:
            p.unlink()  # 上一轮有、这一轮没识别出东西，删掉避免误导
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


# ---------------------------------------------------------------- 评论暂存
#
# 评论的到达顺序无法控制：用户可能先点开笔记滑评论区（此时素材还没采），
# 也可能先采完再点开。前者只能先存着，等 worker 处理这篇时一起写。


def comments_stash_path(state_dir: Path, note_id: str) -> Path:
    return Path(state_dir) / "comments" / f"{note_id}.json"


def stash_comments(state_dir: Path, note_id: str, comments: list[dict]) -> int:
    p = comments_stash_path(state_dir, note_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps(comments[:20], ensure_ascii=False, indent=2) + "\n")
    return len(comments[:20])


def pop_stashed_comments(state_dir: Path, note_id: str) -> list[dict]:
    """取出并删除。取完就删：评论是"能拿到就存"的补充信息，不是必须补齐的东西。"""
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
    """存原始 HTML（gzip）。

    解析规则一定会改（小红书改版是常态），存下来就能就地重解析，
    不必重新请求 —— 重请求等于重新暴露一次风控特征。
    """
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
