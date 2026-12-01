"""Read, update and prompt for selected archive categories."""

from __future__ import annotations

import csv
import json
from pathlib import Path

COLUMNS = ["大类", "条数", "正文KB", "主题数", "样例", "入库", "目标目录"]
YES = "是"
NO = "否"

_YES_WORDS = {"是", "y", "yes", "1", "true", "✓", "√"}
_NO_WORDS = {"否", "n", "no", "0", "false", "×", "x"}


def load(path: Path) -> list[dict[str, str]]:
    """Read the selection CSV, returning an empty list if it does not exist."""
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
    """Write the selection CSV with a UTF-8 BOM for spreadsheet readers."""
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


def _load_plan(plan_path: Path) -> dict:
    p = Path(plan_path)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _plan_topics(plan: dict) -> dict[str, list[str]]:
    """Group planned topics by category."""
    out: dict[str, list[str]] = {}
    for pack in plan.get("packs", []):
        tps = out.setdefault(pack["category"], [])
        if pack["topic"] not in tps:
            tps.append(pack["topic"])
    return out


def _plan_counts(plan: dict) -> dict[str, int]:
    """Count unique source notes per category across all packs."""
    seen: dict[str, set[str]] = {}
    for pack in plan.get("packs", []):
        seen.setdefault(pack["category"], set()).update(pack["notes"])
    return {k: len(v) for k, v in seen.items()}


def refresh(rows: list[dict[str, str]], plan_path: Path) -> tuple[list[dict[str, str]], list[str]]:
    """Refresh the planned rows while preserving existing selection values."""
    plan = _load_plan(plan_path)
    topics = _plan_topics(plan)
    if not topics:
        return rows, []
    counts = _plan_counts(plan)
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
    """Set the selection for the given categories."""
    for r in rows:
        if (r.get("大类") or "").strip() in cats:
            r["入库"] = YES if chosen else NO


def parse_answer(text: str) -> bool | None:
    """Return the selected boolean or None for invalid input."""
    t = (text or "").strip().lower()
    if t in _YES_WORDS:
        return True
    if t in _NO_WORDS:
        return False
    return None


def prompt_hint(default: bool) -> str:
    """Mark the default answer with a capital letter."""
    return "[Y/n]" if default else "[y/N]"


def run_interactive(rows: list[dict[str, str]], ask=input) -> list[dict[str, str]]:
    """Prompt for each row, preserving completed answers on early exit."""
    for i, r in enumerate(rows, 1):
        cat = (r.get("大类") or "").strip()
        if not cat:
            continue
        default = is_selected(r)
        head = f"[{i}/{len(rows)}] {cat}  {r.get('条数') or '?'} 条 / {r.get('主题数') or '?'} 主题"
        hint = ""
        while True:
            ans = ask(f"{hint}{head}\n  入库？{prompt_hint(default)} ").strip()
            if ans.lower() == "q":
                return rows
            v = default if not ans else parse_answer(ans)
            if v is not None:
                r["入库"] = YES if v else NO
                break
            hint = "  只认 y / n / q，或直接回车\n"
    return rows
