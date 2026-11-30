#!/usr/bin/env python3
"""知识库构建流水线：选类 → 分包 → 校验。

三个阶段解耦，任何一步都可单独重跑：

  select  扫描已复核素材，生成大类选择清单（CSV），由人勾选入库与否
  plan    读选择清单，按主题映射把素材打成输入包（超阈值自动分片）
  check   校验汇总产物对输入包的覆盖率与溯源字段

主题划分不靠关键词猜测，只认 data/derived/topic_map.json 的显式映射。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
OUT = ROOT / "data" / "derived"
SELECT_CSV = OUT / "selection.csv"
TOPIC_MAP = OUT / "topic_map.json"
PLAN = OUT / "plan.json"
PACKS = OUT / "packs"

TAG_RE = re.compile(r"#\S+?\[话题\]")
CHUNK_BYTES = 60_000  # 单个输入包上限，超过则分片


def confirmed() -> list[dict]:
    """只取已确认素材，附带正文。"""
    out = []
    for d in sorted(RAW.glob("note_*")):
        p = d / "meta.json"
        if not p.exists():
            continue
        m = json.loads(p.read_text(encoding="utf-8"))
        if m.get("review_status") != "confirmed":
            continue
        parts = []
        for f in ("raw_text.md", "ocr_text.md"):
            q = d / f
            if q.exists():
                t = TAG_RE.sub("", q.read_text(encoding="utf-8")).strip()
                if t:
                    parts.append(t)
        m["_text"] = "\n\n".join(parts)
        m["_dir"] = d
        out.append(m)
    return out


def load_topic_map() -> dict:
    """读主题映射；缺失时按「细类=主题」生成默认表，保证新环境能跑。"""
    if TOPIC_MAP.exists():
        return json.loads(TOPIC_MAP.read_text(encoding="utf-8"))
    cats = defaultdict(list)
    for m in confirmed():
        cats[m.get("human_final_category", "")].append(m.get("system_suggest_category", ""))
    tmap = {}
    for cat, subs in cats.items():
        uniq = sorted({s for s in subs if s})
        tmap[cat] = {"__default__": uniq[0] if uniq else "未归类"}
        for s in uniq:
            tmap[cat][s] = [s]
    TOPIC_MAP.parent.mkdir(parents=True, exist_ok=True)
    TOPIC_MAP.write_text(json.dumps(tmap, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"[kb] 未找到主题映射，已按细类生成默认表：{TOPIC_MAP}")
    return tmap


def cmd_select(args) -> int:
    """生成大类选择清单。默认全部入库，人工改『入库』列即可。"""
    items = confirmed()
    groups = defaultdict(list)
    for m in items:
        groups[m.get("human_final_category", "")].append(m)

    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for g in sorted(groups, key=lambda x: -len(groups[x])):
        ms = groups[g]
        size = sum(len(m["_text"]) for m in ms)
        samples = " / ".join(m.get("title", "")[:18] for m in ms[:3])
        rows.append({
            "大类": g,
            "条数": len(ms),
            "正文KB": round(size / 1024, 1),
            "样例": samples,
            "入库": "是",
            "目标目录": g,
        })
    with SELECT_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"[kb] 已生成 {SELECT_CSV}，{len(rows)} 个大类")
    print(f"[kb] 改『入库』列为 否 即可排除；改『目标目录』可指定知识库路径")
    return 0


def read_selection() -> dict[str, str]:
    if not SELECT_CSV.exists():
        raise SystemExit(f"缺少选择清单：{SELECT_CSV}")
    out = {}
    with SELECT_CSV.open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            flag = (r.get("入库") or "").strip()
            if flag in ("是", "否"):
                out[(r.get("大类") or "").strip()] = (r.get("目标目录") or "").strip()
    return out


def split_by_topic(items: list[dict], tmap: dict) -> tuple[dict[tuple[str, str], list[dict]], list[str]]:
    """按 大类→主题→细类 的显式映射分组。

    空细类（原无建议分类、人工判定的）走 `__default__`；映射里查不到的非空细类
    说明配置漏了，单独报出来，不静默塞进「未归类」。
    """
    sub2topic = {}
    for cat, topics in tmap.items():
        for topic, subs in topics.items():
            if topic == "__default__":
                continue
            for s in subs:
                sub2topic[(cat, s)] = topic
    out = defaultdict(list)
    unmapped = []
    for m in items:
        cat = m.get("human_final_category", "")
        sub = m.get("system_suggest_category", "")
        topic = sub2topic.get((cat, sub))
        if topic is None:
            if sub:
                unmapped.append(f"{cat}/{sub}")
                topic = "未归类"
            else:
                topic = tmap.get(cat, {}).get("__default__") or next(
                    (k for k in tmap.get(cat, {}) if k != "__default__"), "未归类"
                )
        out[(cat, topic)].append(m)
    return out, unmapped


def slug(topic: str) -> str:
    """主题名转文件名：去空格，保留中文与连字符。"""
    return re.sub(r"\s+", "_", topic.strip())


def chunk_items(ms: list[dict], limit: int) -> list[list[dict]]:
    """按字符数贪心装填；单条超限时自己成一片（不再切正文）。"""
    chunks, cur, size = [], [], 0
    for m in ms:
        n = len(m["_text"]) or 1
        if cur and size + n > limit:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(m)
        size += n
    if cur:
        chunks.append(cur)
    return chunks or [[]]


def write_pack(path: Path, cat: str, topic: str, items: list[dict], part: int, total: int) -> None:
    lines = [
        f"# {cat} / {topic}",
        f"# 分片 {part}/{total} · {len(items)} 条 · {sum(len(m['_text']) for m in items)} 字",
        "",
    ]
    for m in items:
        nid = m.get("note_id", "")
        title = (m.get("title") or "").strip()
        tags = " / ".join((m.get("tags") or [])[:6])
        lines.append(f"## [{nid}] {title}")
        if tags:
            lines.append(f"tags: {tags}")
        lines.append("")
        lines.append(m["_text"] or "（无正文）")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def cmd_plan(args) -> int:
    items = confirmed()
    selected = read_selection()
    tmap = load_topic_map()

    keep = [m for m in items if m.get("human_final_category", "") in selected]
    if not keep:
        raise SystemExit("[kb] 没有任何大类被勾选入库")

    grouped, unmapped = split_by_topic(keep, tmap)
    if unmapped:
        print(f"[kb] 注意：{len(unmapped)} 个细类未在 topic_map 中配置，已归入「未归类」")
    if PACKS.exists():
        for p in PACKS.rglob("*.md"):
            p.unlink()
    plan = {"generated_from": len(keep), "targets": {}, "packs": []}

    for (cat, topic), ms in sorted(grouped.items()):
        ms.sort(key=lambda m: m.get("note_id", ""))
        total_bytes = sum(len(m["_text"]) for m in ms)
        chunks = chunk_items(ms, CHUNK_BYTES)
        for i, chunk in enumerate(chunks, 1):
            name = f"{cat}__{slug(topic)}__{i:02d}.md"
            write_pack(PACKS / name, cat, topic, chunk, i, len(chunks))
            plan["packs"].append({
                "pack": name,
                "category": cat,
                "topic": topic,
                "part": i,
                "parts": len(chunks),
                "notes": [m.get("note_id", "") for m in chunk],
                "bytes": sum(len(m["_text"]) for m in chunk),
            })
        plan["targets"].setdefault(cat, {"dir": selected[cat], "topics": []})
        plan["targets"][cat]["topics"].append({
            "topic": topic,
            "notes": len(ms),
            "bytes": total_bytes,
            "parts": len(chunks),
        })

    PLAN.write_text(json.dumps(plan, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"[kb] 选中 {len(selected)} 个大类 / {len(keep)} 条素材")
    for cat, v in plan["targets"].items():
        tb = sum(t["bytes"] for t in v["topics"])
        print(f"  {cat:16s} {len(v['topics']):2d} 个主题  {tb/1024:7.1f} KB  → {v['dir']}")
    print(f"[kb] 输入包 {len(plan['packs'])} 个：{PACKS}")
    print(f"[kb] 计划：{PLAN}")
    return 0


def frontmatter(text: str) -> dict:
    """解析简单 YAML 头；支持 `key:` 后跟多行 `  - item` 列表。"""
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 4)
    if end < 0:
        return {}
    lines = text[4:end].splitlines()
    out: dict[str, str] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            k, v = k.strip(), v.strip()
            if not v:
                items, j = [], i + 1
                while j < len(lines) and lines[j].startswith("  - "):
                    items.append(lines[j][4:].strip())
                    j += 1
                if items:
                    out[k] = ",".join(items)
                    i = j
                    continue
            out[k] = v
        i += 1
    return out


def cmd_check(args) -> int:
    if not PLAN.exists():
        raise SystemExit(f"缺少计划文件：{PLAN}")
    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    missing, partial, skeleton, ok = [], [], [], 0

    by_topic = defaultdict(list)
    for p in plan["packs"]:
        by_topic[(p["category"], p["topic"])].append(p)

    for (cat, topic), packs in by_topic.items():
        md = OUT / cat / f"{slug(topic)}.md"
        if not md.exists():
            missing.append(f"{cat}/{topic}")
            continue
        text = md.read_text(encoding="utf-8")
        fm = frontmatter(text)
        declared = fm.get("note_ids", "")
        need = {n for p in packs for n in p["notes"]}
        if not declared:
            partial.append(f"{cat}/{topic}（缺 note_ids 头）")
            continue
        got = set(re.findall(r"[0-9a-f]{24}", declared))
        lost = need - got
        if lost:
            partial.append(f"{cat}/{topic}（漏 {len(lost)} 条）")
            continue
        body = text[text.find("\n---", 4) + 4:] if text.find("\n---", 4) >= 0 else text
        prose = "\n".join(
            l for l in body.splitlines() if l.strip() and not l.lstrip().startswith("#")
        )
        if len(prose) < 200:
            skeleton.append(f"{cat}/{topic}")
        else:
            ok += 1

    print(f"[kb] 覆盖完成 {ok} / {len(by_topic)} 个主题")
    if missing:
        print(f"  未生成（{len(missing)}）：")
        for x in missing:
            print("   ", x)
    if skeleton:
        print(f"  仅骨架、正文未填（{len(skeleton)}）：")
        for x in skeleton:
            print("   ", x)
    if partial:
        print(f"  覆盖不全（{len(partial)}）：")
        for x in partial:
            print("   ", x)
    return 0 if not missing and not partial and not skeleton else 1


def cmd_scaffold(args) -> int:
    """为每个主题生成 md 骨架。已存在的文件不覆盖。"""
    if not PLAN.exists():
        raise SystemExit(f"缺少计划文件：{PLAN}")
    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    by_topic = defaultdict(list)
    for p in plan["packs"]:
        by_topic[(p["category"], p["topic"])].append(p)

    made = 0
    for (cat, topic), packs in by_topic.items():
        md = OUT / cat / f"{slug(topic)}.md"
        if md.exists():
            continue
        note_ids = [n for p in packs for n in p["notes"]]
        fm = [
            "---",
            f"topic: {topic}",
            f"category: {cat}",
            f"notes: {len(note_ids)}",
            "note_ids:",
        ]
        fm += [f"  - {n}" for n in note_ids]
        fm += [
            f"packs: {', '.join(p['pack'] for p in packs)}",
            f"source_chars: {sum(p['bytes'] for p in packs)}",
            "supplemented: false",
            "---",
            "",
            f"# {topic}",
            "",
            "## 一句话结论",
            "",
            "## 正文",
            "",
            "## 原帖没说清 / 互相矛盾",
            "",
            "## 来源索引",
            "",
        ]
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text("\n".join(fm), encoding="utf-8")
        made += 1
    print(f"[kb] 生成骨架 {made} 份（已存在的跳过）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("select", help="生成大类选择清单")
    sub.add_parser("plan", help="按选择与主题映射生成输入包")
    sub.add_parser("scaffold", help="为每个主题生成 md 骨架")
    sub.add_parser("check", help="校验汇总产物覆盖率")
    args = ap.parse_args()
    return {
        "select": cmd_select,
        "plan": cmd_plan,
        "scaffold": cmd_scaffold,
        "check": cmd_check,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
