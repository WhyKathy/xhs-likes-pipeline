#!/usr/bin/env python3
"""Apply a complete set of manual review decisions to archived notes.

The JSON array contains note_id, final, verdict, and an optional reason.
A confirmed note requires a final category, and a skipped note leaves it empty.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from service import store  # noqa: E402
from service.config import Config  # noqa: E402


def load_map(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("映射文件必须是 JSON 数组")
    out = {}
    for row in data:
        if not isinstance(row, dict):
            raise ValueError("每条复核记录须为 JSON 对象")
        nid = row.get("note_id", "")
        verdict = row.get("verdict", "")
        final = row.get("final", "")
        if not nid:
            raise ValueError("存在空 note_id")
        if nid in out:
            raise ValueError(f"重复 note_id: {nid}")
        if verdict not in ("confirmed", "skipped"):
            raise ValueError(f"{nid} verdict 非法: {verdict}")
        if verdict == "confirmed" and not final:
            raise ValueError(f"{nid} confirmed 但未给 final")
        if verdict == "skipped" and final:
            raise ValueError(f"{nid} skipped 但给了 final")
        out[nid] = row
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="将人工复核结果写回原始档案")
    ap.add_argument("--map", required=True, help="判定映射 JSON 路径")
    ap.add_argument("--dry-run", action="store_true", help="只校验不写入")
    args = ap.parse_args()

    try:
        mp = load_map(Path(args.map))
    except (ValueError, OSError) as exc:
        print(f"[review] {exc}", file=sys.stderr)
        return 2
    raw = Config().raw_dir
    dirs = sorted(d for d in raw.glob("note_*") if (d / "meta.json").exists())
    actual = {d.name[5:] for d in dirs}
    if set(mp) != actual:
        missing = sorted(actual - set(mp))
        extra = sorted(set(mp) - actual)
        print(f"[review] 映射与素材不一致：缺 {len(missing)}、多 {len(extra)}")
        if missing:
            print("  缺:", missing[:10])
        if extra:
            print("  多:", extra[:10])
        return 2

    now = store.now_iso()
    records = {}
    for directory in dirs:
        note_id = directory.name[5:]
        meta = store.read_meta(raw, note_id)
        if not isinstance(meta, dict):
            print(f"[review] {note_id} 的 meta.json 无效", file=sys.stderr)
            return 2
        records[note_id] = meta
    n_confirm = sum(1 for r in mp.values() if r["verdict"] == "confirmed")
    n_skip = len(mp) - n_confirm
    print(f"[review] {len(mp)} 条：confirmed={n_confirm} skipped={n_skip}")
    if args.dry_run:
        print("[review] dry-run 通过，未写入")
        return 0

    for note_id, meta in records.items():
        decision = mp[note_id]
        meta.update(human_final_category=decision["final"], human_updated_at=now,
                    review_status=decision["verdict"], need_further_process=False)
        store.write_meta(raw, note_id, meta)
    print(f"[review] 已写入 {len(records)} 条，时间 {now}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
