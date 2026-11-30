#!/usr/bin/env python3
"""把人工复核判定批量写入 meta 的人工字段。

输入是 JSON 数组，每项：note_id / final / verdict / reason。
verdict = confirmed 时必须给出 final；skipped 时 final 必须为空。
只写 human_* / review_status / need_further_process，不碰 system_suggest_*。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"


def load_map(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("映射文件必须是 JSON 数组")
    out = {}
    for row in data:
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
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--map", required=True, help="判定映射 JSON 路径")
    ap.add_argument("--dry-run", action="store_true", help="只校验不写入")
    args = ap.parse_args()

    mp = load_map(Path(args.map))
    dirs = sorted(d for d in RAW.glob("note_*") if (d / "meta.json").exists())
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

    now = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    n_confirm = sum(1 for r in mp.values() if r["verdict"] == "confirmed")
    n_skip = len(mp) - n_confirm
    print(f"[review] {len(mp)} 条：confirmed={n_confirm} skipped={n_skip}")
    if args.dry_run:
        print("[review] dry-run 通过，未写入")
        return 0

    changed = 0
    for d in dirs:
        nid = d.name[5:]
        row = mp[nid]
        p = d / "meta.json"
        meta = json.loads(p.read_text(encoding="utf-8"))
        meta["human_final_category"] = row["final"]
        meta["human_updated_at"] = now
        meta["review_status"] = row["verdict"]
        meta["need_further_process"] = False
        p.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        changed += 1

    print(f"[review] 已写入 {changed} 条，时间 {now}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
