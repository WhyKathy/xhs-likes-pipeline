import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from service import cli, library
from tests import tmpdir


class ManualImportTest(unittest.TestCase):
    def test_manual_import_is_offline_and_idempotent(self):
        root = Path(tmpdir())
        path = root / "notes.jsonl"
        record = {
            "url": "https://www.xiaohongshu.com/explore/" + "a" * 24 + "?xsec_token=discard",
            "title": "旅行清单",
            "text": "离线归档的测试正文",
        }
        path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
        with patch.dict(os.environ, {"PIPE_DATA_DIR": str(root)}), \
                patch("urllib.request.urlopen", side_effect=AssertionError("offline import")):
            self.assertEqual(cli.main(["db", "add", str(path)]), 0)
            record["text"] = "changed"
            path.write_text(json.dumps(record), encoding="utf-8")
            self.assertEqual(cli.main(["db", "add", str(path)]), 0)
        with library.open_db(root / "state" / "library.sqlite", readonly=True) as conn:
            note = conn.execute("SELECT source_url, raw_text, capture_via FROM notes").fetchone()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)
            self.assertIn("离线归档", note["raw_text"])
            self.assertNotIn("discard", note["source_url"])
            self.assertEqual(note["capture_via"], "manual")

    def test_invalid_input_leaves_data_directory_untouched(self):
        root = Path(tmpdir())
        path = root / "notes.jsonl"
        path.write_text('{"url":"https://example.com/explore/123","title":"t","text":"b"}',
                        encoding="utf-8")
        data = root / "data"
        with patch.dict(os.environ, {"PIPE_DATA_DIR": str(data)}):
            self.assertEqual(cli.main(["db", "add", str(path)]), 1)
        self.assertFalse(data.exists())
