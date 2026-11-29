"""把本地人工判定的分类写入 meta 的 system_suggest_* 字段。

与 classify_run.py 的区别：不请求任何 LLM API，分类来自一份本地 TSV
（note_id <tab> 分类 <tab> 置信度）。用于已经逐篇读过、由人直接给出
分类建议的场景。人工字段（human_* / review_status）一律不碰。

用法：

    python3 tools/classify_apply_self.py --src data/tmp/class_self_final.tsv --dry-run
    python3 tools/classify_apply_self.py --src data/tmp/class_self_final.tsv

TSV 必须恰好覆盖 raw/ 下全部 note_*，多一条、少一条都拒绝执行。
model 标记为 "self"（来源是人，不是模型），便于后续抽检区分。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import store  # noqa: E402

MODEL_TAG = "self"


def load_tsv(path: Path) -> dict[str, tuple[str, str]]:
    rows: dict[str, tuple[str, str]] = {}
    for lineno, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            raise ValueError(f"{path}:{lineno} 字段数应为 3，实际 {len(parts)}")
        nid, cat, conf = (p.strip() for p in parts)
        if nid in rows:
            raise ValueError(f"{path}:{lineno} note_id 重复: {nid}")
        if conf not in ("high", "medium", "low"):
            raise ValueError(f"{path}:{lineno} 置信度非法: {conf}")
        if cat and conf == "low":
            raise ValueError(f"{path}:{lineno} 有分类却标 low，置信度不成立")
        rows[nid] = (cat, conf)
    return rows


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="classify_apply_self",
        description="把本地 TSV 分类写入 system_suggest_*（不请求 API，不碰人工字段）。",
    )
    p.add_argument("--src", type=Path, required=True, help="分类 TSV 路径")
    p.add_argument("--data-dir", type=Path, default=ROOT / "data", help="数据根目录")
    p.add_argument("--dry-run", action="store_true", help="只校验并打印，不写")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    raw = args.data_dir / "raw"
    ids = {d.name[len("note_"):] for d in raw.glob("note_*")}
    rows = load_tsv(args.src)

    extra = set(rows) - ids
    missing = ids - set(rows)
    if extra or missing:
        print(f"[apply] TSV 与素材不匹配：多 {len(extra)} 条，少 {len(missing)} 条。", file=sys.stderr)
        print(f"  多: {sorted(extra)[:5]}  少: {sorted(missing)[:5]}", file=sys.stderr)
        return 2

    filled = sum(1 for cat, _ in rows.values() if cat)
    print(f"[apply] {len(rows)} 条：有分类 {filled}，留空 {len(rows) - filled}"
          + ("（dry-run，不写）" if args.dry_run else ""))

    if args.dry_run:
        for nid in sorted(rows)[:5]:
            print(f"  {nid}  {rows[nid][0] or '(空)'}  {rows[nid][1]}")
        return 0

    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    for nid, (cat, conf) in sorted(rows.items()):
        meta = store.read_meta(raw, nid)
        if meta is None:
            print(f"[apply] 找不到 meta: {nid}", file=sys.stderr)
            return 2
        meta["system_suggest_category"] = cat
        meta["system_suggest_confidence"] = conf
        meta["system_suggest_model"] = MODEL_TAG
        meta["system_suggest_at"] = now
        pv = meta.get("pipeline_version", "").split(";")
        pv = [p for p in pv if not p.startswith("llm=")]
        pv.insert(2, f"llm={MODEL_TAG}" if cat else "llm=none")
        meta["pipeline_version"] = ";".join(pv)
        store.write_meta(raw, nid, meta)

    print(f"[apply] 完成，已写 {len(rows)} 条。人工字段未改动。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
