"""分类抽检工具的离线单测：只验抽样口径与统计逻辑，不读真实 data/。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from service import store  # noqa: E402
from tools import classify_audit as audit  # noqa: E402


def make_pool(root: Path, n: int, reviewed: int, low_every: int = 3) -> None:
    raw = root / "raw"
    for i in range(n):
        nid = f"{i:024x}"
        d = raw / f"note_{nid}"
        d.mkdir(parents=True, exist_ok=True)
        meta = store.new_meta(nid, f"https://x/{nid}?xsec_token=T", "xhr", "test")
        meta["review_status"] = "confirmed" if i < reviewed else "pending"
        meta["system_suggest_category"] = f"类{i % 4}"
        meta["system_suggest_confidence"] = "low" if i % low_every == 0 else "high"
        store.write_meta(raw, nid, meta)


class TestSampling(unittest.TestCase):
    def test_only_reviewed_with_suggestion(self):
        root = Path(tmpdir())
        make_pool(root, 10, 6)
        rows = audit.eligible(root / "raw")
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(r["note_id"] for r in rows))
        self.assertEqual([r["note_id"] for r in rows], sorted(r["note_id"] for r in rows))

    def test_include_pending_allows_unreviewed(self):
        root = Path(tmpdir())
        make_pool(root, 10, 2)
        self.assertEqual(len(audit.eligible(root / "raw")), 2)
        self.assertEqual(len(audit.eligible(root / "raw", include_pending=True)), 10)

    def test_sample_is_reproducible(self):
        root = Path(tmpdir())
        make_pool(root, 40, 40)
        a = audit.parse_args(["sample", "--data-dir", str(root), "--seed", "7", "--count", "30"])
        out_a = root / "a.json"
        out_b = root / "b.json"
        a.out = out_a
        audit.cmd_sample(a)
        b = audit.parse_args(["sample", "--data-dir", str(root), "--seed", "7", "--count", "30"])
        b.out = out_b
        audit.cmd_sample(b)
        self.assertEqual(
            [i["note_id"] for i in json.loads(out_a.read_text())["items"]],
            [i["note_id"] for i in json.loads(out_b.read_text())["items"]],
        )

    def test_insufficient_pool_refuses(self):
        root = Path(tmpdir())
        make_pool(root, 5, 5)
        args = audit.parse_args(["sample", "--data-dir", str(root), "--count", "30"])
        self.assertEqual(audit.cmd_sample(args), 2)
        self.assertFalse((root / "audit" / "classify_sample.json").exists())


class TestReport(unittest.TestCase):
    def _doc(self, verdicts: list[str], low: int = 0) -> Path:
        items = [
            {
                "note_id": f"{i:024x}",
                "suggested": "类A",
                "confidence": "low" if i < low else "high",
                "verdict": v,
            }
            for i, v in enumerate(verdicts)
        ]
        p = Path(tmpdir()) / "sample.json"
        p.write_text(json.dumps({"seed": 1, "count": len(items), "items": items}, ensure_ascii=False))
        return p

    def test_60_percent_is_pass(self):
        src = self._doc(["adopt"] * 18 + ["rename"] * 6 + ["unusable"] * 6, low=5)
        args = audit.parse_args(["report", "--src", str(src)])
        self.assertEqual(audit.cmd_report(args), 0)

    def test_below_threshold_fails(self):
        src = self._doc(["adopt"] * 17 + ["unusable"] * 13)
        args = audit.parse_args(["report", "--src", str(src)])
        self.assertEqual(audit.cmd_report(args), 1)

    def test_pending_refuses_to_report(self):
        src = self._doc(["adopt"] * 10 + [""] * 20)
        args = audit.parse_args(["report", "--src", str(src)])
        self.assertEqual(audit.cmd_report(args), 2)

    def test_invalid_verdict_refuses(self):
        src = self._doc(["maybe"] * 30)
        args = audit.parse_args(["report", "--src", str(src)])
        self.assertEqual(audit.cmd_report(args), 2)

    def test_missing_file_refuses(self):
        args = audit.parse_args(["report", "--src", str(Path(tmpdir()) / "none.json")])
        self.assertEqual(audit.cmd_report(args), 2)


if __name__ == "__main__":
    unittest.main()
