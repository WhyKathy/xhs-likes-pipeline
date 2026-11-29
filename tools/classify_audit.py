"""分类建议可用率抽检（AC-8）。

两个子命令：

  sample  从已复核素材里按固定种子随机抽 N 篇，生成待判定清单
  report  读人填完判定的清单，统计可用率与 low 占比

口径固定为三档（判定人只填其中一个）：

  adopt    可直接采纳 —— 建议的大类无需改动即可用
  rename   需改名     —— 方向对但要改成更具体的类
  unusable 不可用     —— 类错了，不能用

可用率 = adopt / 已判定数（AC-8 要求 ≥ 60%）；low 占比只记录，不参与判定。
抽样可复现：按 note_id 排序后用固定 seed 抽，同一份数据 + 同一种子结果一致。

判定记录写在 data/audit/classify_sample.json 的 verdict 字段里——这是人工
劳动产物，脚本不预填、不推断、不伪造。数据目录私有，不随仓库分发。
"""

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
    """有分类建议的素材，按 note_id 排序保证抽样可复现。

    默认只抽已复核的（原口径）。LLM 批量补跑后人工复核尚未做时用
    --include-pending 抽建议本身，把「建议准不准」与「人复核了没」分开测。
    """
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
            "verdict": "",  # 人工填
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
