"""OCR 质量测量：字符错误率（CER）报告（AC-7）。

标注集在 data/audit/ocr/ 下按组放（私有目录，不进仓库）：

    data/audit/ocr/
    ├─ normal/  01.png  01.txt  02.png  02.txt ...   # 印刷体清晰截图（计入均值）
    ├─ lowres/  01.png  01.txt ...                   # 低清，单独统计
    ├─ scaled/  01.png  01.txt ...                   # 截图缩放，单独统计
    └─ dark/    01.png  01.txt ...                   # 深色背景，单独统计

每张图片配一个同名 .txt，内容是**人工逐字校对过**的参考文本。只有 normal 组
计入 AC-7 的均值（≤5%）；其它组只分组统计，不拉高或拉低主指标。手写不在
这个标注集里——它超出「印刷体清晰截图」的适用范围。

参考文本必须与 OCR 独立产生：拿 OCR 自己的输出当参考会自证，CER 虚低到接近 0，
数字没有意义。校对规范见 tests/fixtures/ocr/README.md（仓库只留方法，不放图）。

用法：python3 tools/ocr_cer.py [--fixtures PATH] [--json]

标注集缺失或不足 20 张时脚本明确报错退出，不产出「看着像那么回事」的数字。
"""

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
    """字符级 Levenshtein 距离。两行滚动数组，O(len(ref) * len(hyp))。"""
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
                prev[j] + 1,       # 删除
                cur[j - 1] + 1,    # 插入
                prev[j - 1] + (rc != hc),  # 替换
            )
        prev = cur
    return prev[-1]


def cer(ref: str, hyp: str) -> float:
    """字符错误率 = 编辑距离 / 参考字符数。参考为空时按「识别出了内容」判 1.0。"""
    ref = (ref or "").strip()
    hyp = (hyp or "").strip()
    if not ref:
        return 1.0 if hyp else 0.0
    return edit_distance(ref, hyp) / len(ref)


def load_samples(root: Path) -> tuple[dict[str, list[tuple[str, str]]], list[str]]:
    """按组读 (图片, 参考文本) 对，返回 (样本, 问题列表)。"""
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
