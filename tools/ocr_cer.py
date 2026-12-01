"""Measure OCR character error rates against reference text."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import ocr  # noqa: E402

GROUPS = ("normal", "lowres", "scaled", "dark")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
MIN_SAMPLES = 20
MAX_MEAN_CER = 0.05
MAX_SINGLE_CER = 0.12


def edit_distance(ref: str, hyp: str) -> int:
    """Compute character-level Levenshtein distance using two rows."""
    if ref == hyp:
        return 0
    if not ref:
        return len(hyp)
    if not hyp:
        return len(ref)
    prev = list(range(len(hyp) + 1))
    for i, rc in enumerate(ref, 1):
        cur = [i] + [0] * len(hyp)
        for j, hc in enumerate(hyp, 1):
            cur[j] = min(
                prev[j] + 1,
                cur[j - 1] + 1,
                prev[j - 1] + (rc != hc),
            )
        prev = cur
    return prev[-1]


def cer(ref: str, hyp: str) -> float:
    """Divide edit distance by reference length, accounting for empty references."""
    ref = (ref or "").strip()
    hyp = (hyp or "").strip()
    if not ref:
        return 1.0 if hyp else 0.0
    return edit_distance(ref, hyp) / len(ref)


def load_samples(root: Path) -> tuple[dict[str, list[tuple[str, str]]], list[str]]:
    """Load image and reference-text pairs and report malformed samples."""
    samples: dict[str, list[tuple[str, str]]] = {g: [] for g in GROUPS}
    problems: list[str] = []
    if not root.exists():
        return samples, [f"标注集目录不存在: {root}"]
    for group in GROUPS:
        d = root / group
        if not d.exists():
            problems.append(f"缺分组目录: {d}")
            continue
        for img in sorted(p for p in d.iterdir() if p.suffix.lower() in IMAGE_EXTS):
            ref_path = img.with_suffix(".txt")
            if not ref_path.exists():
                problems.append(f"缺人工校对文本: {ref_path}")
                continue
            samples[group].append((img, ref_path.read_text(encoding="utf-8")))
    if sum(len(v) for v in samples.values()) == 0:
        problems.append("标注集为空：需要人工放入截图与逐字校对文本，脚本不生成样本")
    return samples, problems


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="ocr_cer",
        description="用固定标注集测 OCR 的字符错误率（AC-7）。",
    )
    p.add_argument(
        "--fixtures", type=Path, default=ROOT / "data" / "audit" / "ocr",
        help="标注集根目录（默认 data/audit/ocr，私有不进仓库）",
    )
    p.add_argument("--json", action="store_true", help="以 JSON 输出，便于存档")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    samples, problems = load_samples(args.fixtures)
    if problems:
        for msg in problems:
            print(f"[cer] {msg}", file=sys.stderr)
        return 2

    normal = samples["normal"]
    if len(normal) < MIN_SAMPLES:
        print(
            f"[cer] normal 组只有 {len(normal)} 张，AC-7 要求固定 {MIN_SAMPLES} 张；"
            "不产出均值，避免样本不足得出误导性结论。",
            file=sys.stderr,
        )
        return 2

    ok, why = ocr.status()
    if not ok:
        print(f"[cer] OCR 不可用: {why}", file=sys.stderr)
        return 3

    report: dict = {"backend": ocr.backend(), "groups": {}, "pass": True}
    for group, pairs in samples.items():
        rows = []
        for img, ref in pairs:
            blocks, note = ocr.run([img])
            hyp = blocks[0][1] if blocks else ""
            value = cer(ref, hyp)
            rows.append({
                "image": img.name,
                "cer": round(value, 4),
                "ref_chars": len(ref.strip()),
                "error_note": note,
            })
        values = [r["cer"] for r in rows]
        report["groups"][group] = {
            "count": len(rows),
            "mean": round(sum(values) / len(values), 4) if values else None,
            "items": rows,
        }

    mean = report["groups"]["normal"]["mean"]
    worst = max((r["cer"] for r in report["groups"]["normal"]["items"]), default=0.0)
    report["mean_cer"] = mean
    report["worst_cer"] = worst
    report["pass"] = mean <= MAX_MEAN_CER and worst <= MAX_SINGLE_CER

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"OCR 后端: {report['backend']}")
        for group, data in report["groups"].items():
            print(f"\n[{group}] {data['count']} 张，均值 CER = {data['mean']}")
            for r in data["items"]:
                print(f"  {r['image']:<20} {r['cer']:.2%}  ({r['ref_chars']} 字)")
        print(f"\nAC-7 均值 ≤ {MAX_MEAN_CER:.0%}、单张 ≤ {MAX_SINGLE_CER:.0%}："
              f"{'通过' if report['pass'] else '未通过'}")

    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
