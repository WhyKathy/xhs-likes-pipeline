"""源数据库的离线单测：导入口径、幂等、重建、检索分流、只读防护。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from service import library, store  # noqa: E402


def make_note(
    raw: Path,
    nid: str,
    *,
    status: str = "ok",
    media: int = 2,
    write_files: bool = True,
    review: str = "confirmed",
    targets: list[str] | None = None,
    title: str = "标题",
    body: str = "正文内容",
) -> Path:
    d = raw / f"note_{nid}"
    (d / "images").mkdir(parents=True, exist_ok=True)
    meta = store.new_meta(nid, f"https://x/{nid}?xsec_token=T", "xhr", "test")
    meta["title"] = title
    meta["source_status"] = status
    meta["image_count"] = media
    meta["review_status"] = review
    meta["human_final_category"] = "测试类"
    meta["migrate_targets"] = targets or []
    meta["media"] = []
    for i in range(1, media + 1):
        rel = f"images/{i:02d}.jpg"
        if write_files:
            (d / rel).write_bytes(b"x")
        meta["media"].append({"file": rel, "role": "image", "ocr_order": i, "source_url": "u"})
    store.write_meta(raw, nid, meta)
    (d / "raw_text.md").write_text(f"{title}\n{body}", encoding="utf-8")
    return d


class LibraryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tmpdir())
        self.raw = self.root / "raw"
        self.raw.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "state" / "library.sqlite"

    def _conn(self):
        return library.open_db(self.db)

    def test_topic_key_strips_md_suffix(self):
        self.assertEqual(library.topic_key_of("AI与大模型/面经题库.md"), "AI与大模型/面经题库")
        self.assertEqual(library.topic_key_of("面试题库"), "面试题库")

    def test_invalid_excluded(self):
        make_note(self.raw, "a" * 24, status="ok")
        make_note(self.raw, "b" * 24, status="invalid")
        st = library.import_notes(self.raw, self.db)
        self.assertEqual(st["scanned"], 2)
        self.assertEqual(st["excluded"], 1)
        self.assertEqual(st["total"], 1)
        conn = self._conn()
        try:
            self.assertIsNone(library.show(conn, "b" * 24))
        finally:
            conn.close()

    def test_non_object_metadata_is_skipped(self):
        note_id = "a" * 24
        directory = make_note(self.raw, note_id)
        (directory / "meta.json").write_text("[]", encoding="utf-8")
        self.assertFalse(store.is_done(self.raw, note_id))
        self.assertEqual(library.import_notes(self.raw, self.db)["total"], 0)

    def test_missing_media_marks_partial(self):
        make_note(self.raw, "c" * 24, status="ok", media=3, write_files=False)
        library.import_notes(self.raw, self.db)
        conn = self._conn()
        try:
            row = library.show(conn, "c" * 24)
        finally:
            conn.close()
        self.assertEqual(row["source_status"], "partial")

    def test_idempotent(self):
        make_note(self.raw, "d" * 24)
        first = library.import_notes(self.raw, self.db)
        second = library.import_notes(self.raw, self.db)
        self.assertEqual(first["imported"], 1)
        self.assertEqual(second["imported"], 0)
        self.assertEqual(second["skipped"], 1)
        conn = self._conn()
        try:
            self.assertEqual(library.stats(conn)["notes"], 1)
        finally:
            conn.close()

    def test_rebuild_resets(self):
        make_note(self.raw, "e" * 24)
        library.import_notes(self.raw, self.db)
        conn = self._conn()
        try:
            conn.execute("INSERT INTO notes(note_id, title) VALUES ('f'*24, '残留')")
            conn.commit()
            self.assertEqual(library.stats(conn)["notes"], 2)
        finally:
            conn.close()
        library.import_notes(self.raw, self.db, rebuild=True)
        conn = self._conn()
        try:
            self.assertEqual(library.stats(conn)["notes"], 1)
        finally:
            conn.close()

    def test_topics_and_media_written(self):
        make_note(
            self.raw, "1" * 24, media=2, targets=["AI与大模型/面经题库.md", "求职与职场/面试技巧.md"]
        )
        library.import_notes(self.raw, self.db)
        conn = self._conn()
        try:
            row = library.show(conn, "1" * 24)
            self.assertEqual(row["topics"], ["AI与大模型/面经题库", "求职与职场/面试技巧"])
            self.assertEqual(len(row["media"]), 2)
            cats = [r[0] for r in conn.execute("SELECT category FROM topics ORDER BY topic_key")]
            self.assertEqual(cats, ["AI与大模型", "求职与职场"])
        finally:
            conn.close()

    def test_cascade_delete(self):
        make_note(self.raw, "2" * 24, targets=["A/B.md"])
        library.import_notes(self.raw, self.db)
        conn = self._conn()
        try:
            conn.execute("DELETE FROM notes WHERE note_id = ?", ("2" * 24,))
            conn.commit()
            self.assertEqual(conn.execute("SELECT count(*) FROM media").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM note_topics").fetchone()[0], 0)
        finally:
            conn.close()

    def test_search_three_chars_uses_fts(self):
        make_note(self.raw, "3" * 24, body="面试里问到命中率下降怎么解决")
        library.import_notes(self.raw, self.db)
        conn = self._conn()
        try:
            got = library.search(conn, "命中率")
        finally:
            conn.close()
        self.assertEqual(len(got), 1)
        self.assertIn("命中率", got[0]["snippet"])

    def test_search_two_chars_falls_back_to_like(self):
        """两字词走 trigram 会返回 0 条，必须退回 LIKE——这条是实测出来的坑。"""
        make_note(self.raw, "4" * 24, body="暖调豆沙色口红试色")
        library.import_notes(self.raw, self.db)
        conn = self._conn()
        try:
            got = library.search(conn, "口红")
        finally:
            conn.close()
        self.assertEqual(len(got), 1, "两字词必须能查到")

    def test_search_quote_in_keyword_does_not_crash(self):
        make_note(self.raw, "5" * 24, body='他说"命中率"很重要')
        library.import_notes(self.raw, self.db)
        conn = self._conn()
        try:
            got = library.search(conn, '命中"率')  # 含引号，直接拼进 MATCH 会语法错
        finally:
            conn.close()
        self.assertIsInstance(got, list)

    def test_show_missing_returns_none(self):
        library.import_notes(self.raw, self.db)
        conn = self._conn()
        try:
            self.assertIsNone(library.show(conn, "9" * 24))
        finally:
            conn.close()

    def test_assert_readonly_rejects_writes(self):
        for bad in [
            "DELETE FROM notes",
            "UPDATE notes SET title='x'",
            "DROP TABLE notes",
            "SELECT 1; DROP TABLE notes",
            "PRAGMA table_info(notes)",
            "ATTACH DATABASE 'x' AS y",
            "",
        ]:
            with self.subTest(sql=bad):
                with self.assertRaises(ValueError):
                    library.assert_readonly(bad)
        self.assertEqual(library.assert_readonly(" select 1 ; "), "select 1")

    def test_run_sql_respects_limit(self):
        for i in range(5):
            make_note(self.raw, f"{i:024x}")
        library.import_notes(self.raw, self.db)
        conn = self._conn()
        try:
            cols, rows = library.run_sql(conn, "SELECT note_id FROM notes ORDER BY note_id", limit=3)
        finally:
            conn.close()
        self.assertEqual(cols, ["note_id"])
        self.assertEqual(len(rows), 3)

    def test_open_readonly_requires_existing_db(self):
        with self.assertRaises(FileNotFoundError):
            library.open_db(self.db, readonly=True)


if __name__ == "__main__":
    unittest.main()
