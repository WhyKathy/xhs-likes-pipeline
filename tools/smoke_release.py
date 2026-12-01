"""Verify a standalone executable from outside its source tree."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path


def main(binary: Path, version: str) -> None:
    sample_source = Path(__file__).resolve().parents[1] / "templates" / "sample-notes.jsonl"
    binary = binary.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="xhs-release-") as scratch:
        work = Path(scratch)
        data = work / "private library"
        vault = work / "vault"
        vault.mkdir()
        sample = work / "notes.jsonl"
        sample.write_bytes(sample_source.read_bytes())

        env = {**os.environ, "PIPE_DATA_DIR": str(data), "PYTHONUTF8": "1"}
        for name in ("PYTHONPATH", "PYTHONHOME", "PIPE_LLM_API_KEY"):
            env.pop(name, None)

        def run(*args: str) -> str:
            outcome = subprocess.run([str(binary), *args], cwd=work, env=env, timeout=90,
                                     text=True, encoding="utf-8", capture_output=True)
            if outcome.returncode:
                raise RuntimeError(outcome.stdout + outcome.stderr)
            return outcome.stdout

        assert run("--version").strip() == version
        assert "新增原始记录 2 条" in run("db", "add", str(sample))
        assert "周末散步路线" in run("db", "search", "周末散步")
        assert "沿河走到老街" in run("db", "show", "000000000000000000000001", "--full")
        assert "新增原始记录 0 条" in run("db", "add", str(sample))
        for path in (data / "raw").glob("note_*/meta.json"):
            meta = json.loads(path.read_text(encoding="utf-8"))
            meta.update(human_final_category="科技数码", review_status="confirmed")
            path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        assert "预演完成" in run("run", "--dry-run", "--all", "--vault", str(vault))
        assert not list(vault.iterdir())
        with closing(sqlite3.connect(data / "state" / "library.sqlite")) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert db.execute("SELECT COUNT(*) FROM notes").fetchone() == (2,)
    print("Standalone version, import, repeat, search, show, and Obsidian dry-run OK")


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
