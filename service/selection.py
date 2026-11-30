"""勾选清单：哪些大类要汇总进知识库。

清单是 `data/derived/selection.csv`，一行一个大类，`入库` 列填「是」。
程序只认「是」，填「否」和留空都不进库——这条规则只写一处，别的模块
一律问 `selected()`，不要各自判断字符串。

选择是需求而不是配置：谁入库该由人决定，代码只负责读写清单和照单执行。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

# 清单的列只有这一处定义：kb_build 生成时写同一套，select 改写时不会丢列。
COLUMNS = ["大类", "条数", "正文KB", "主题数", "样例", "入库", "目标目录"]
YES = "是"
NO = "否"

_YES_WORDS = {"是", "y", "yes", "1", "true", "✓", "√"}
_NO_WORDS = {"否", "n", "no", "0", "false", "×", "x"}


def load(path: Path) -> list[dict[str, str]]:
    """读清单。文件不存在返回空表，由调用方决定是重建还是报错。"""
    p = Path(path)
    if not p.exists():
        return []
    with p.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for c in COLUMNS:
            r.setdefault(c, "")
    return rows


def save(path: Path, rows: list[dict[str, str]]) -> None:
    """写清单。固定 utf-8-sig：Excel / Numbers 打开中文不乱码。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    tmp.replace(p)


def is_selected(row: dict[str, str]) -> bool:
    return (row.get("入库") or "").strip() == YES


def selected(rows: list[dict[str, str]]) -> set[str]:
    return {(r.get("大类") or "").strip() for r in rows if is_selected(r)} - {""}


def plan_topics(plan_path: Path) -> dict[str, list[str]]:
    """从汇总计划里取「大类 → 主题列表」，用来补清单的行与主题数。"""
    p = Path(plan_path)
    if not p.exists():
        return {}
    plan = json.loads(p.read_text(encoding="utf-8"))
    out: dict[str, list[str]] = {}
    for pack in plan.get("packs", []):
        cat = pack["category"]
        out.setdefault(cat, [])
        if pack["topic"] not in out[cat]:
            out[cat].append(pack["topic"])
    return out


def plan_counts(plan_path: Path) -> dict[str, int]:
    """按计划统计每个大类参与汇总的条数（分片会重复列出同一主题的条目，去重）。"""
    p = Path(plan_path)
    if not p.exists():
        return {}
    plan = json.loads(p.read_text(encoding="utf-8"))
    seen: dict[str, set[str]] = {}
    for pack in plan.get("packs", []):
        seen.setdefault(pack["category"], set()).update(pack["notes"])
    return {k: len(v) for k, v in seen.items()}


def refresh(rows: list[dict[str, str]], plan_path: Path) -> tuple[list[dict[str, str]], list[str]]:
    """按计划补齐缺失的大类、更新主题数与目标目录，保留已有的「入库」值。

    计划里新出现的大类默认不选：新增内容该由人再确认一次，不能因为跑了一次
    plan 就悄悄进库。返回 (rows, 新增的大类名)。
    """
    topics = plan_topics(plan_path)
    if not topics:
        return rows, []
    counts = plan_counts(plan_path)
    by_cat = {(r.get("大类") or "").strip(): r for r in rows}
    added: list[str] = []
    for cat, tps in topics.items():
        row = by_cat.get(cat)
        if row is None:
            row = {"大类": cat, "正文KB": "", "入库": "", "目标目录": cat}
            rows.append(row)
            by_cat[cat] = row
            added.append(cat)
        if not (row.get("目标目录") or "").strip():
            row["目标目录"] = cat
    for r in rows:
        cat = (r.get("大类") or "").strip()
        if cat in topics:
            r["主题数"] = str(len(topics[cat]))
            r["条数"] = str(counts.get(cat, ""))
    return rows, added


def apply_choice(rows: list[dict[str, str]], cats: set[str], chosen: bool) -> None:
    """把指定大类标成是/否。chosen=False 时其余不动。"""
    for r in rows:
        if (r.get("大类") or "").strip() in cats:
            r["入库"] = YES if chosen else NO


def parse_answer(text: str) -> bool | None:
    """把一次输入翻成三态：True 选、False 不选、None 跳过（回车或看不懂）。"""
    t = (text or "").strip().lower()
    if t in _YES_WORDS:
        return True
    if t in _NO_WORDS:
        return False
    return None


def current_choice(row: dict[str, str]) -> bool:
    """这行当前的取舍。空值按「否」——新增大类默认不入库。"""
    return (row.get("入库") or "").strip() == YES


def prompt_hint(default: bool) -> str:
    """按惯例把默认值写在方括号里：大写那个就是回车的结果。"""
    return "[Y/n]" if default else "[y/N]"


def run_interactive(rows: list[dict[str, str]], ask=input) -> list[dict[str, str]]:
    """逐行问，回车取方括号里大写的那个；q 随时退出，已答的保留。

    提示只用 `[Y/n]` / `[y/N]`，不再写中文——这是 `apt`、`pip uninstall`、
    `gh` 一类命令的通行写法，一眼能看出回车会得到什么。中文「是」「否」
    仍然认，只是不出现在提示里。
    """
    for i, r in enumerate(rows, 1):
        cat = (r.get("大类") or "").strip()
        if not cat:
            continue
        default = current_choice(r)
        head = f"[{i}/{len(rows)}] {cat}  {r.get('条数') or '?'} 条 / {r.get('主题数') or '?'} 主题"
        while True:
            ans = ask(f"{head}\n  入库？{prompt_hint(default)} ").strip()
            if ans.lower() == "q":
                return rows
            v = default if not ans else parse_answer(ans)
            if v is None:
                print("  只认 y / n / q，或直接回车")
                continue
            r["入库"] = YES if v else NO
            break
    return rows
