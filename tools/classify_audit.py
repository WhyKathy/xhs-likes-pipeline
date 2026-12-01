"""Sample existing classification suggestions for manual review."""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import store  # noqa: E402

DEFAULT_SEED = 20261129
DEFAULT_COUNT = 30
MIN_USABLE = 0.60
VERDICTS = ("adopt", "rename", "unusable")


def eligible(raw_dir: Path, include_pending: bool = False) -> list[dict]:
    """Return notes with suggestions in stable order for reproducible sampling."""
    out = []
    for d in sorted(raw_dir.glob("note_*")):
        meta = store.read_meta(raw_dir, d.name[len("note_"):])
        if not meta:
            continue
        if not include_pending and meta.get("review_status") != "confirmed":
            continue
        if not (meta.get("system_suggest_category") or "").strip():
            continue
        out.append({
            "note_id": meta.get("note_id"),
            "suggested": meta["system_suggest_category"],
            "confidence": meta.get("system_suggest_confidence", "low"),
            "human_final": meta.get("human_final_category", ""),
            "verdict": "",
        })
    return out


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="classify_audit",
        description="分类建议可用率抽检：sample 生成清单，report 统计判定。",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample", help="生成待判定清单")
    s.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"随机种子（默认 {DEFAULT_SEED}）")
    s.add_argument("--count", type=int, default=DEFAULT_COUNT, help=f"抽样篇数（默认 {DEFAULT_COUNT}）")
    s.add_argument("--data-dir", type=Path, default=ROOT / "data", help="数据根目录")
    s.add_argument("--out", type=Path, default=None, help="输出路径")
    s.add_argument(
        "--include-pending", action="store_true",
        help="连未复核的也抽（LLM 刚补完建议、人工复核未做时用）",
    )
    r = sub.add_parser("report", help="统计判定结果")
    r.add_argument("--src", type=Path, default=None, help="判定清单路径")
    return p.parse_args(argv)


def cmd_sample(args) -> int:
    raw = args.data_dir / "raw"
    pool = eligible(raw, include_pending=args.include_pending)
    if len(pool) < args.count:
        print(
            f"[audit] 已复核且有建议的素材只有 {len(pool)} 篇，抽不出 {args.count} 篇；"
            "不缩小样本凑数。",
            file=sys.stderr,
        )
        return 2
    picked = random.Random(args.seed).sample(pool, args.count)
    doc = {
        "seed": args.seed,
        "count": args.count,
        "verdicts": VERDICTS,
        "items": picked,
    }
    out = args.out or (args.data_dir / "audit" / "classify_sample.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[audit] 已抽 {len(picked)} 篇（seed={args.seed}）→ {out}")
    print("[audit] 请逐篇填 verdict：adopt / rename / unusable；填完跑 report。")
    return 0


def cmd_report(args) -> int:
    src = args.src or (ROOT / "data" / "audit" / "classify_sample.json")
    if not src.exists():
        print(f"[audit] 找不到判定清单: {src}；先跑 sample。", file=sys.stderr)
        return 2
    doc = json.loads(src.read_text(encoding="utf-8"))
    items = doc.get("items") or []
    pending = [i for i in items if not i.get("verdict")]
    if pending:
        print(f"[audit] 还有 {len(pending)} 篇未判定；不出可用率，避免半截数据误导。", file=sys.stderr)
        return 2
    bad = [i for i in items if i["verdict"] not in VERDICTS]
    if bad:
        print(f"[audit] {len(bad)} 篇 verdict 非法（应为 {VERDICTS}）", file=sys.stderr)
        return 2

    n = len(items)
    adopt = sum(1 for i in items if i["verdict"] == "adopt")
    rename = sum(1 for i in items if i["verdict"] == "rename")
    unusable = sum(1 for i in items if i["verdict"] == "unusable")
    low = sum(1 for i in items if i["confidence"] == "low")
    usable_rate = adopt / n
    print(f"样本 {n} 篇（seed={doc.get('seed')}）")
    print(f"可直接采纳 {adopt} / 需改名 {rename} / 不可用 {unusable}")
    print(f"可用率（adopt）: {usable_rate:.1%}  阈值 {MIN_USABLE:.0%}")
    print(f"low 占比: {low / n:.1%}（{low}/{n}，仅记录）")
    ok = usable_rate >= MIN_USABLE
    print(f"AC-8: {'通过' if ok else '未通过'}")
    if not ok:
        print("[audit] 未达标：按流程规范开 bug Issue 挂当前里程碑。", file=sys.stderr)
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return cmd_sample(args) if args.cmd == "sample" else cmd_report(args)


if __name__ == "__main__":
    sys.exit(main())
