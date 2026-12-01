"""源数据库：把 raw/ 下的素材投影成可查询的结构化表。

Raw files own note content and human review decisions. SQLite also retains
automatic classification for unchanged notes without a human decision.

FTS 用普通虚表（不用 external content）是有意的：external content 模式删除时
必须回传原始字段值，一旦某行正文更新而 FTS 没同步，就留下「查得到旧文、查不到
新文」的脏数据，且很难发现。普通虚表用 rowid 直接 DELETE，代价是正文多存一份
（量级几 MB），换来的是同步逻辑不会错。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterator

from . import store

# 库只收 ok 与 partial 两种：ok 是真拿到了，partial 是正文在、附图或 OCR 缺一部分。
# invalid 与占位页（已删除/私密）没有可查的价值，不入库——判据是 store.DONE_STATUS。

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notes (
  note_id             TEXT PRIMARY KEY,
  title               TEXT NOT NULL,
  author              TEXT,
  note_type           TEXT,
  publish_time        TEXT,
  capture_time        TEXT,
  source_url          TEXT,
  like_count          INTEGER DEFAULT 0,
  collect_count       INTEGER DEFAULT 0,
  comment_count       INTEGER DEFAULT 0,
  image_count         INTEGER DEFAULT 0,
  content_hash        TEXT,
  source_status       TEXT,
  capture_via         TEXT,
  raw_text            TEXT,
  ocr_text            TEXT,
  comments_text       TEXT,
  suggest_category    TEXT,
  suggest_confidence  TEXT,
  suggest_model       TEXT,
  final_category      TEXT,
  review_status       TEXT,
  need_further_process INTEGER,
  pipeline_version    TEXT,
  media_dir           TEXT,
  imported_at         TEXT
);

CREATE TABLE IF NOT EXISTS media (
  note_id   TEXT NOT NULL REFERENCES notes(note_id) ON DELETE CASCADE,
  seq       INTEGER NOT NULL,
  file      TEXT NOT NULL,
  role      TEXT,
  ocr_order INTEGER,
  bytes     INTEGER,
  PRIMARY KEY (note_id, seq)
);

CREATE TABLE IF NOT EXISTS tags (
  note_id TEXT NOT NULL REFERENCES notes(note_id) ON DELETE CASCADE,
  tag     TEXT NOT NULL,
  PRIMARY KEY (note_id, tag)
);

CREATE TABLE IF NOT EXISTS topics (
  topic_key  TEXT PRIMARY KEY,
  category   TEXT NOT NULL,
  md_path    TEXT NOT NULL,
  pack_count INTEGER DEFAULT 0,
  built_at   TEXT
);

CREATE TABLE IF NOT EXISTS note_topics (
  note_id   TEXT NOT NULL REFERENCES notes(note_id) ON DELETE CASCADE,
  topic_key TEXT NOT NULL REFERENCES topics(topic_key) ON DELETE CASCADE,
  role      TEXT DEFAULT 'source',
  PRIMARY KEY (note_id, topic_key)
);

CREATE INDEX IF NOT EXISTS idx_notes_category ON notes(final_category);
CREATE INDEX IF NOT EXISTS idx_notes_review ON notes(review_status);
CREATE INDEX IF NOT EXISTS idx_notes_capture ON notes(capture_time);

CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
  title, raw_text, ocr_text,
  tokenize='trigram'
);
"""

# 只读校验：先卡语句开头，再卡危险词，最后靠 mode=ro 连接兜底。
# 三层是因为任何一层都可能被绕过，而这三层的绕过方式不重叠。
_READONLY_HEAD = re.compile(r"(?is)^\s*(select|with)\b")
_WRITE_WORD = re.compile(
    r"(?i)\b(insert|update|delete|drop|alter|create|attach|detach|pragma|vacuum|reindex|replace)\b"
)


# ---------------------------------------------------------------- 连接与建表


def open_db(path: Path, readonly: bool = False) -> sqlite3.Connection:
    """打开库。readonly=True 时走 SQLite 自身的只读模式，写语句会直接报错。"""
    p = Path(path)
    if readonly:
        if not p.exists():
            raise FileNotFoundError(f"库不存在：{p}（先跑 python3 -m service db import）")
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=15.0)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=15.0)
        conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.commit()


# ---------------------------------------------------------------- 读取素材


def _read_text(path: Path) -> str:
    """读文本文件。缺失返回空串——视频笔记没有 ocr_text.md 是正常的。"""
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError:
        return ""


def _as_int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def topic_key_of(target: str) -> str:
    """`"AI与大模型/面经题库.md"` → `"AI与大模型/面经题库"`。

    migrate_targets 存的是 md 路径（人看得懂、带后缀），note_topics 存的是
    主题键（不带后缀，便于和 topics 表对齐）。转换只在这一处做，避免各调用方
    各写一遍。
    """
    return target[:-3] if target.lower().endswith(".md") else target


def iter_records(raw_dir: Path) -> Iterator[dict]:
    """逐条读 raw/ 下的素材，产出待写库的记录。

    不做过滤（invalid 也产出），由调用方决定要不要——这样统计里能看到
    「扫了多少、排除了多少」，不会静默丢。
    """
    root = Path(raw_dir)
    if not root.is_dir():
        return
    for d in sorted(root.glob("note_*")):
        meta_path = d / "meta.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        note_id = meta.get("note_id") or d.name[5:]
        if not store.NOTE_ID_RE.match(str(note_id)):
            continue

        media = [m for m in (meta.get("media") or []) if isinstance(m, dict)]
        media_rows = []
        missing = 0
        for seq, m in enumerate(media, 1):
            rel = m.get("file") or ""
            full = d / rel if rel else None
            exists = bool(full and full.is_file())
            if not exists:
                missing += 1
            media_rows.append(
                {
                    "seq": seq,
                    "file": rel,
                    "role": m.get("role"),
                    "ocr_order": m.get("ocr_order"),
                    "bytes": full.stat().st_size if exists else 0,
                }
            )

        status = meta.get("source_status") or "pending"
        # 媒体缺了但 meta 说 ok：库记 partial，不写回 meta。
        # 写回会让「采集时是完整的」这个事实消失，而那是排障要用的。
        if status == "ok" and missing:
            status = "partial"

        nid = str(note_id).lower()
        targets = [t for t in (meta.get("migrate_targets") or []) if isinstance(t, str) and t.strip()]

        yield {
            "note_id": nid,
            "title": meta.get("title") or "",
            "author": meta.get("author_nickname"),
            "note_type": meta.get("note_type"),
            "publish_time": meta.get("publish_time"),
            "capture_time": meta.get("capture_time"),
            "source_url": meta.get("source_url"),
            "like_count": _as_int(meta.get("like_count")),
            "collect_count": _as_int(meta.get("collect_count")),
            "comment_count": _as_int(meta.get("comment_count")),
            "image_count": _as_int(meta.get("image_count")),
            "content_hash": meta.get("content_hash"),
            "source_status": status,
            "capture_via": meta.get("capture_via"),
            "raw_text": _read_text(d / "raw_text.md"),
            "ocr_text": _read_text(d / "ocr_text.md") or None,
            "comments_text": _read_text(d / "comments.md") or None,
            "suggest_category": meta.get("system_suggest_category"),
            "suggest_confidence": meta.get("system_suggest_confidence"),
            "suggest_model": meta.get("system_suggest_model"),
            "final_category": meta.get("human_final_category"),
            "review_status": meta.get("review_status"),
            "need_further_process": 0 if meta.get("need_further_process") is False else 1,
            "pipeline_version": meta.get("pipeline_version"),
            "media_dir": f"raw/note_{nid}",
            "tags": [t for t in (meta.get("tags") or []) if isinstance(t, str) and t.strip()],
            "topics": [topic_key_of(t) for t in targets],
            "media": media_rows,
        }


# ---------------------------------------------------------------- 写库


_COLS = (
    "note_id", "title", "author", "note_type", "publish_time", "capture_time",
    "source_url", "like_count", "collect_count", "comment_count", "image_count",
    "content_hash", "source_status", "capture_via", "raw_text", "ocr_text",
    "comments_text", "suggest_category", "suggest_confidence", "suggest_model",
    "final_category", "review_status", "need_further_process", "pipeline_version",
    "media_dir",
)


def _unchanged(conn: sqlite3.Connection, rec: dict, row: sqlite3.Row | None) -> bool:
    """比对库内现状与待写记录。全等才算没变——只看 content_hash 会漏掉
    「媒体补齐了」「复核状态改了」「映射改了」这三种变化。

    大文本也逐列比：上面的 SELECT * 已经把整行读进内存，跳过它们并不省 IO，
    却会让重跑 OCR / 补评论之后库里的正文永远停在旧版——而 kb_build 是直读
    库里的 raw_text / ocr_text 拼素材的，旧文本会一路流进汇总正文。
    """
    if row is None:
        return False
    for col in _COLS:
        if row[col] != rec[col]:
            return False
    got_media = [r[0] for r in conn.execute(
        "SELECT file FROM media WHERE note_id = ? ORDER BY seq", (rec["note_id"],)
    )]
    if got_media != [m["file"] for m in rec["media"]]:
        return False
    got_topics = [r[0] for r in conn.execute(
        "SELECT topic_key FROM note_topics WHERE note_id = ? ORDER BY topic_key", (rec["note_id"],)
    )]
    if got_topics != sorted(rec["topics"]):
        return False
    got_tags = [r[0] for r in conn.execute(
        "SELECT tag FROM tags WHERE note_id = ? ORDER BY tag", (rec["note_id"],)
    )]
    return got_tags == sorted(rec["tags"])


def _upsert(conn: sqlite3.Connection, rec: dict) -> None:
    nid = rec["note_id"]
    values = [rec[c] for c in _COLS] + [store.now_iso()]
    placeholders = ", ".join("?" for _ in _COLS)
    updates = ", ".join(f"{c}=excluded.{c}" for c in _COLS if c != "note_id")

    conn.execute(
        f"INSERT INTO notes ({', '.join(_COLS)}, imported_at) VALUES ({placeholders}, ?) "
        f"ON CONFLICT(note_id) DO UPDATE SET {updates}, imported_at=excluded.imported_at",
        values,
    )
    rowid = conn.execute("SELECT rowid FROM notes WHERE note_id = ?", (nid,)).fetchone()[0]

    # FTS 用 rowid 对齐 notes，重写前先删旧行，避免同一 note 留两条索引
    conn.execute("DELETE FROM notes_fts WHERE rowid = ?", (rowid,))
    conn.execute(
        "INSERT INTO notes_fts(rowid, title, raw_text, ocr_text) VALUES (?, ?, ?, ?)",
        (rowid, rec["title"] or "", rec["raw_text"] or "", rec["ocr_text"] or ""),
    )

    conn.execute("DELETE FROM media WHERE note_id = ?", (nid,))
    conn.executemany(
        "INSERT INTO media(note_id, seq, file, role, ocr_order, bytes) VALUES (?,?,?,?,?,?)",
        [(nid, m["seq"], m["file"], m["role"], m["ocr_order"], m["bytes"]) for m in rec["media"]],
    )
    conn.execute("DELETE FROM tags WHERE note_id = ?", (nid,))
    conn.executemany(
        "INSERT OR IGNORE INTO tags(note_id, tag) VALUES (?, ?)",
        [(nid, t) for t in rec["tags"]],
    )
    conn.execute("DELETE FROM note_topics WHERE note_id = ?", (nid,))
    for tk in rec["topics"]:
        # 单段目标（"面试题库"）也合法，别因为缺 / 就丢掉
        cat = tk.split("/", 1)[0]
        conn.execute(
            "INSERT OR IGNORE INTO topics(topic_key, category, md_path) VALUES (?, ?, ?)",
            (tk, cat, f"{tk}.md"),
        )
        conn.execute(
            "INSERT OR IGNORE INTO note_topics(note_id, topic_key) VALUES (?, ?)", (nid, tk)
        )


def import_notes(
    raw_dir: Path,
    db_path: Path,
    rebuild: bool = False,
    batch: int = 500,
    log=None,
) -> dict:
    """把 raw/ 导入库。返回计数，调用方负责打印。

    Rebuild replaces the imported rows in one transaction and retains eligible classifications.
    """
    conn = open_db(db_path)
    try:
        ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        existing_classifications = {}
        if rebuild:
            existing_classifications = {
                row["note_id"]: row for row in conn.execute(
                    "SELECT note_id, content_hash, suggest_category, suggest_confidence, "
                    "final_category, review_status FROM notes WHERE review_status = 'confirmed'"
                )
            }
            for table in ("note_topics", "topics", "tags", "media", "notes_fts", "notes"):
                conn.execute(f"DELETE FROM {table}")

        stats = {"scanned": 0, "imported": 0, "skipped": 0, "excluded": 0}
        since_commit = 0
        for rec in iter_records(raw_dir):
            stats["scanned"] += 1
            if rec["source_status"] not in store.DONE_STATUS:
                stats["excluded"] += 1
                continue
            row = existing_classifications.get(rec["note_id"]) if rebuild else conn.execute(
                "SELECT * FROM notes WHERE note_id = ?", (rec["note_id"],)
            ).fetchone()
            # A human decision or a revised note supersedes the stored automatic result.
            if (row is not None and rec["review_status"] == "pending" and not rec["final_category"]
                    and row["review_status"] == "confirmed" and row["final_category"]
                    and row["content_hash"] == rec["content_hash"]):
                for key in ("suggest_category", "suggest_confidence", "final_category", "review_status"):
                    rec[key] = row[key]
            if not rebuild and _unchanged(conn, rec, row):
                stats["skipped"] += 1
            else:
                _upsert(conn, rec)
                stats["imported"] += 1
            since_commit += 1
            if not rebuild and since_commit >= batch:
                conn.commit()
                since_commit = 0
                if log:
                    log(f"  已提交 {stats['scanned']} 条…")
                conn.execute("BEGIN IMMEDIATE")
        conn.commit()
        stats["total"] = conn.execute("SELECT count(*) FROM notes").fetchone()[0]
        return stats
    finally:
        conn.close()


# ---------------------------------------------------------------- 查询


def fts_query(keyword: str) -> str:
    """把用户输入变成 FTS5 查询串。

    不转义会炸：`agent - 面试` 里的 `-` 被当成 NOT 运算符，`"` 直接语法错。
    用双引号包成短语，内部双引号翻倍即可。
    """
    return '"' + keyword.replace('"', '""') + '"'


def search(conn: sqlite3.Connection, keyword: str, limit: int = 20) -> list[dict]:
    """关键词检索。≥3 字走 FTS5，<3 字退回 LIKE。

    为什么要分流：trigram 分词按三字滑窗建索引，两字查询 MATCH 返回 0 条
    （实测，不是慢）。中文两字词很常见，只能走 LIKE 全表扫。
    """
    kw = keyword.strip()
    if not kw:
        return []
    if len(kw) >= 3:
        rows = conn.execute(
            "SELECT n.note_id, n.title, n.final_category, n.capture_time "
            "FROM notes_fts f JOIN notes n ON n.rowid = f.rowid "
            "WHERE notes_fts MATCH ? ORDER BY rank LIMIT ?",
            (fts_query(kw), limit),
        ).fetchall()
    else:
        like = f"%{kw}%"
        rows = conn.execute(
            "SELECT note_id, title, final_category, capture_time FROM notes "
            "WHERE title LIKE ? OR raw_text LIKE ? OR ocr_text LIKE ? "
            "ORDER BY capture_time DESC LIMIT ?",
            (like, like, like, limit),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["snippet"] = _snippet(conn, d["note_id"], kw)
        out.append(d)
    return out


def _snippet(conn: sqlite3.Connection, note_id: str, kw: str, width: int = 40) -> str:
    """命中片段。取第一处出现，前后各留一点上下文。"""
    row = conn.execute(
        "SELECT raw_text, ocr_text FROM notes WHERE note_id = ?", (note_id,)
    ).fetchone()
    if not row:
        return ""
    for text in (row["raw_text"], row["ocr_text"]):
        if not text:
            continue
        i = text.find(kw)
        if i >= 0:
            start = max(0, i - width)
            end = min(len(text), i + len(kw) + width)
            return ("…" if start else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")
    return ""


def show(conn: sqlite3.Connection, note_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM notes WHERE note_id = ?", (note_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["tags"] = [r[0] for r in conn.execute(
        "SELECT tag FROM tags WHERE note_id = ? ORDER BY tag", (note_id,)
    )]
    d["topics"] = [r[0] for r in conn.execute(
        "SELECT topic_key FROM note_topics WHERE note_id = ? ORDER BY topic_key", (note_id,)
    )]
    d["media"] = [dict(r) for r in conn.execute(
        "SELECT seq, file, role, ocr_order, bytes FROM media WHERE note_id = ? ORDER BY seq",
        (note_id,),
    )]
    return d


def assert_readonly(sql: str) -> str:
    """只读校验。接受单条 SELECT / WITH，其余一律拒绝。"""
    s = sql.strip().rstrip(";").strip()
    if not s:
        raise ValueError("SQL 为空")
    if ";" in s:
        raise ValueError("只接受单条语句")
    if not _READONLY_HEAD.match(s):
        raise ValueError("只接受 SELECT 或 WITH 开头的查询")
    m = _WRITE_WORD.search(s)
    if m:
        raise ValueError(f"查询里不允许出现 {m.group(1).upper()}")
    return s


def run_sql(conn: sqlite3.Connection, sql: str, limit: int = 50) -> tuple[list[str], list[dict]]:
    s = assert_readonly(sql)
    cur = conn.execute(s)
    cols = [c[0] for c in cur.description or []]
    rows = [dict(r) for r in cur.fetchmany(limit)]
    return cols, rows


def stats(conn: sqlite3.Connection) -> dict:
    q = lambda sql: conn.execute(sql).fetchone()[0]
    return {
        "notes": q("SELECT count(*) FROM notes"),
        "media": q("SELECT count(*) FROM media"),
        "tags": q("SELECT count(*) FROM tags"),
        "topics": q("SELECT count(*) FROM topics"),
        "confirmed": q("SELECT count(*) FROM notes WHERE review_status = 'confirmed'"),
        "pending": q("SELECT count(*) FROM notes WHERE review_status = 'pending'"),
        "skipped": q("SELECT count(*) FROM notes WHERE review_status = 'skipped'"),
        "with_ocr": q("SELECT count(*) FROM notes WHERE ocr_text IS NOT NULL"),
        "bytes_text": q("SELECT coalesce(sum(length(raw_text)) + sum(length(ocr_text)), 0) FROM notes"),
    }
