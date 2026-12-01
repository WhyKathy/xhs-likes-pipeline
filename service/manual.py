"""Archive user-supplied note text without a browser or network access."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from . import store


def read_notes(path: Path) -> list[tuple[str, str, str]]:
    """Validate a UTF-8 JSON Lines file before writing any notes."""
    notes = []
    with path.open(encoding="utf-8-sig") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    raise ValueError("每行须为一个 JSON 对象")
                url, title, text = (entry.get(key) for key in ("url", "title", "text"))
                if not all(isinstance(value, str) and value.strip() for value in (url, title, text)):
                    raise ValueError("url、title、text 须为非空字符串")
                parts = urlsplit(url.strip())
                prefix, _, note_id = parts.path.rstrip("/").rpartition("/")
                if (parts.scheme not in ("http", "https")
                        or parts.netloc.lower() not in ("www.xiaohongshu.com", "xiaohongshu.com")
                        or prefix not in ("/explore", "/discovery/item")):
                    raise ValueError("须填写小红书完整笔记链接")
                notes.append((store.validate_note_id(note_id), title.strip(), text.strip()))
            except ValueError as exc:
                raise ValueError(f"第 {line_number} 行：{exc}") from None
    if not notes:
        raise ValueError("JSONL 文件中没有笔记")
    return notes


def archive_notes(raw_dir: Path, notes: list[tuple[str, str, str]]) -> tuple[int, int]:
    """Publish complete note directories and keep existing records intact."""
    work_dir = raw_dir.parent / "tmp"
    work_dir.mkdir(parents=True, exist_ok=True)
    added = 0
    with (
        store.file_lock(raw_dir.parent / "state" / "manual-import.lock"),
        tempfile.TemporaryDirectory(prefix="manual-", dir=work_dir) as scratch,
    ):
        stage = Path(scratch)
        for note_id, title, body in notes:
            destination = store.note_dir(raw_dir, note_id)
            if destination.exists():
                continue
            url = f"https://www.xiaohongshu.com/explore/{note_id}"
            meta = store.new_meta(note_id, url, capture_via="manual")
            meta.update(title=title, note_type="", source_status="ok",
                        content_hash=store.content_hash(title, body))
            store.write_raw_text(stage, note_id, title, body)
            store.write_meta(stage, note_id, meta)
            store.note_dir(stage, note_id).rename(destination)
            added += 1
    return added, len(notes) - added
