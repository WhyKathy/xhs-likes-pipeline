#!/usr/bin/env python3
"""知识库构建流水线：选类 → 分包 → 骨架 → 校验。

四个阶段解耦，任何一步都可单独重跑：

  select    读源数据库，生成大类选择清单（CSV），由人勾选入库与否
  plan      读选择清单，按主题映射把素材打成输入包（超阈值自动分片）
  scaffold  按计划为每个主题生成 md 骨架
  check     核对进度：给 --vault 时认知识库里的成品，没给只看草稿

数据源是 data/state/library.sqlite，不再扫 data/raw/：字段筛选与统计在库里一句 SQL
就够，扫目录要读 806 个 JSON。库里还没有东西时先跑 python3 -m service db import。

主题划分不靠关键词猜测，只认 data/derived/topic_map.json 的显式映射。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from service import library, selection, taxonomy  # noqa: E402
from service.selection import COLUMNS  # noqa: E402

DATA = Path(os.environ.get("PIPE_DATA_DIR") or ROOT / "data").resolve()
DB = DATA / "state" / "library.sqlite"
OUT = DATA / "derived"
SELECT_CSV = OUT / "selection.csv"
TOPIC_MAP = OUT / "topic_map.json"
PLAN = OUT / "plan.json"
PACKS = OUT / "packs"
DRAFTS = OUT / "drafts"

TAG_RE = re.compile(r"#\S+?\[话题\]")
CHUNK_BYTES = 60_000  # 单个输入包上限，超过则分片

# 库的列名比 meta 字段短（final_category / suggest_category）。下游一律用 meta
# 的名字，这里做一次别名映射——否则每个读取点都要记住两套名字。
META_ALIAS = {
    "human_final_category": "final_category",
    "system_suggest_category": "suggest_category",
    "system_suggest_confidence": "suggest_confidence",
    "author_nickname": "author",
}


def confirmed(db_path: Path | None = None) -> list[dict]:
    """取已确认素材，自带拼好的正文。"""
    db = Path(db_path or DB)
    if not db.exists():
        raise SystemExit(f"缺少源数据库：{db}\n先跑： python3 -m service db import")
    conn = library.open_db(db, readonly=True)
    try:
        tags: dict[str, list[str]] = {}
        for r in conn.execute("SELECT note_id, tag FROM tags ORDER BY note_id, tag"):
            tags.setdefault(r[0], []).append(r[1])
        out = []
        for r in conn.execute(
            "SELECT * FROM notes WHERE review_status = 'confirmed' ORDER BY note_id"
        ):
            d = dict(r)
            for alias, col in META_ALIAS.items():
                d[alias] = d.get(col) or ""
            parts = []
            for key in ("raw_text", "ocr_text"):
                t = TAG_RE.sub("", (d.get(key) or "")).strip()
                if t:
                    parts.append(t)
            d["_text"] = "\n\n".join(parts)
            d["tags"] = tags.get(d["note_id"], [])
            out.append(d)
        return out
    finally:
        conn.close()


TEMPLATE_TOPIC_MAP = ROOT / "templates" / "topic_map.json"


def load_topic_map() -> dict:
    """读主题映射。本地 > 仓库模板 > 按细类兜底，保证新环境 clone 下来就能跑。

    个人改过的映射放在 data/derived/，不进仓库；模板改了只影响使用模板的人。
    只有两者都没有时才从数据反推——反推出来的表按细类切，主题会很碎。
    """
    if TOPIC_MAP.exists():
        return json.loads(TOPIC_MAP.read_text(encoding="utf-8"))
    if TEMPLATE_TOPIC_MAP.exists():
        tmap = json.loads(TEMPLATE_TOPIC_MAP.read_text(encoding="utf-8"))
        print(f"[kb] 本地无主题映射，使用仓库模板：{TEMPLATE_TOPIC_MAP.name}")
        return tmap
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
    print(f"[kb] 本地与模板都没有，已按细类生成默认表：{TOPIC_MAP}")
    return tmap


def cmd_select(args) -> int:
    """生成大类选择清单。已有勾选原样保留，新增大类留空（不选）。

    归类为空的不进清单——没有分类的素材汇不到任何主题，列出来只会让清单多一行
    空大类。已有清单存在时只更新条数与样例，人的勾选和目标目录不动。
    """
    items = confirmed()
    groups: dict[str, list] = defaultdict(list)
    unclassified = 0
    for m in items:
        cat = (m.get("human_final_category") or "").strip()
        if not cat:
            unclassified += 1
            continue
        groups[cat].append(m)

    if not groups:
        print(f"[kb] {len(items)} 条已确认素材都没有分类，清单无从生成")
        print("     先补分类：tools/review_apply.py 写人工类目，或配 LLM 出建议后复核")
        return 2

    prev: dict[str, dict] = {}
    if SELECT_CSV.exists():
        with SELECT_CSV.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                cat = (row.get("大类") or "").strip()
                if cat:
                    prev[cat] = row

    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for g in sorted(groups, key=lambda x: (-len(groups[x]), x)):
        ms = groups[g]
        size = sum(len(m["_text"]) for m in ms)
        samples = " / ".join(m.get("title", "")[:18] for m in ms[:3])
        old = prev.get(g, {})
        rows.append({
            "大类": g,
            "条数": len(ms),
            "正文KB": round(size / 1024, 1),
            "主题数": (old.get("主题数") or "").strip(),
            "样例": samples,
            "入库": (old.get("入库") or "").strip(),
            "目标目录": (old.get("目标目录") or "").strip() or g,
        })
    with SELECT_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(COLUMNS), extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    kept = sum(1 for r in rows if selection.is_selected(r))
    fresh = sum(1 for r in rows if not r["入库"])
    print(f"[kb] 已生成 {SELECT_CSV}，{len(rows)} 个大类")
    if prev:
        print(f"[kb] 沿用原有勾选 {kept} 个，新增 {fresh} 个（默认不选）")
        gone = sorted(set(prev) - set(groups))
        if gone:
            print(f"[kb] 库里已无这些大类，清单里已移除：{'、'.join(gone)}")
    else:
        print(f"[kb] 全部未勾选，逐个勾： python3 -m service select")
    if unclassified:
        print(f"[kb] 另有 {unclassified} 条已确认素材没有分类，不进清单")
    return 0


def read_selection(path: Path | None = None) -> dict[str, str]:
    """读勾选结果，只返回标了「是」的大类。

    「否」和空值都不进计划。早期版本把两种标记都收进字典，下游用 `in` 判断
    是否选中，于是「否」的行照样被汇总——等于勾了没用。
    """
    p = Path(path or SELECT_CSV)
    if not p.exists():
        raise SystemExit(f"缺少选择清单：{p}")
    out: dict[str, str] = {}
    with p.open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            cat = (r.get("大类") or "").strip()
            if not cat:
                continue
            if not selection.is_selected(r):
                continue
            target = (r.get("目标目录") or "").strip()
            out[cat] = target or cat
    return out


def split_by_topic(items: list[dict], tmap: dict) -> tuple[dict[tuple[str, str], list[dict]], list[str]]:
    """按 大类→主题 分组。

    三种输入都要能落位：
      1. 主题名本身就是词表里的主题（采集期归类的产物）→ 直接用它
      2. 老数据里的自由标签（"大模型学习"）→ 查 topic_map 的别名
      3. 都没有 → 落到该大类的 default，并记进 unmapped

    unmapped 只统计真没对上的，不静默塞进「未归类」——它涨起来说明词表漏了东西。
    """
    sub2topic = {}
    for cat, topics in tmap.items():
        for topic, subs in topics.items():
            if topic == "__default__":
                continue
            sub2topic[(cat, topic)] = topic  # 主题名自映射：新数据不用别名表
            for s in subs:
                sub2topic[(cat, s)] = topic
    for cat in taxonomy.names():
        for topic in taxonomy.topics_of(cat):
            sub2topic[(cat, topic)] = topic

    out = defaultdict(list)
    unmapped = []
    for m in items:
        cat = m.get("human_final_category", "")
        sub = m.get("system_suggest_category", "")
        topic = sub2topic.get((cat, sub))
        if topic is None:
            if sub:
                unmapped.append(f"{cat}/{sub}")
            topic = (tmap.get(cat, {}).get("__default__")
                     or taxonomy.default_of(cat)
                     or "未归类")
        out[(cat, topic)].append(m)
    return out, unmapped


def slug(topic: str) -> str:
    """主题名转文件名：去空格，保留中文与连字符。"""
    return re.sub(r"\s+", "_", topic.strip())


def item_cost(m: dict) -> int:
    """单条在包里的实际占用。

    只按正文长度装填会超限：包内每条还有 `## [note_id] 标题`、`tags:`、
    空行这几项固定开销，806 条累积起来是几万字符。实测只算正文时包到过
    62025 字符，超过 60K 上限。
    """
    return (
        len(m.get("_text") or "")
        + len(m.get("note_id", ""))
        + len((m.get("title") or "").strip())
        + sum(len(t) for t in (m.get("tags") or [])[:6])
        + 24
    )


def chunk_items(ms: list[dict], limit: int) -> list[list[dict]]:
    """按实际占用贪心装填；单条超限时自己成一片（不再切正文）。"""
    chunks, cur, size = [], [], 0
    for m in ms:
        n = item_cost(m) or 1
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
    oversized: list[tuple[str, int, str, str]] = []

    for (cat, topic), ms in sorted(grouped.items()):
        ms.sort(key=lambda m: m.get("note_id", ""))
        total_bytes = sum(len(m["_text"]) for m in ms)
        chunks = chunk_items(ms, CHUNK_BYTES)
        for i, chunk in enumerate(chunks, 1):
            if len(chunk) == 1 and item_cost(chunk[0]) > CHUNK_BYTES:
                oversized.append(
                    (chunk[0].get("note_id", ""), len(chunk[0].get("_text") or ""), cat, topic)
                )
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
    if oversized:
        print(f"[kb] 单条超 60K 字符、独占一片（{len(oversized)} 条，不切正文）：")
        for nid, n, cat, topic in oversized:
            print(f"   {nid}  {n} 字符  {cat}/{topic}")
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


GEN_BEGIN = "<!-- generated:begin -->"
GEN_END = "<!-- generated:end -->"


def summary_index(vault: Path) -> dict[tuple[str, str], Path]:
    """扫知识库里由本流水线生成的 md，按 frontmatter 的 topic 建索引。

    只认 `type: xhs_summary`，vault 里其他笔记一概不碰。按 frontmatter 而非目录
    结构定位，换了目标目录也不会失效。
    """
    out: dict[tuple[str, str], Path] = {}
    for md in vault.rglob("*.md"):
        try:
            fm = frontmatter(md.read_text(encoding="utf-8"))
        except OSError:
            continue
        if (fm.get("type") or "").strip() != "xhs_summary":
            continue
        topic = (fm.get("topic") or "").strip()
        if "/" not in topic:
            continue
        cat, name = topic.split("/", 1)
        out[(cat.strip(), name.strip())] = md
    return out


def judge(text: str, need: set[str], is_summary: bool) -> tuple[str, str]:
    """判定一份产物写完没有。返回 (状态, 说明)，状态取 ok / partial / skeleton。

    成品只看 generated 段：manual 段是人写的补充，内容再多也不能证明素材被汇总过。
    """
    if is_summary:
        i, j = text.find(GEN_BEGIN), text.find(GEN_END)
        body = text[i + len(GEN_BEGIN):j] if 0 <= i < j else ""
    else:
        k = text.find("\n---", 4)
        body = text[k + 4:] if text.startswith("---") and k >= 0 else text
    lost = need - set(re.findall(r"[0-9a-f]{24}", body))
    if lost:
        return "partial", f"漏 {len(lost)} 条 note_id"
    prose = "\n".join(
        l for l in body.splitlines() if l.strip() and not l.lstrip().startswith("#")
    )
    if len(prose) < 200:
        return "skeleton", "仅骨架，正文未填"
    return "ok", ""


def cmd_check(args) -> int:
    """核对计划里的主题写完了没有。

    成品在知识库里才算数，草稿只是中间态——删掉草稿不该让进度归零。给 --vault
    时优先认知识库里的成品，没有成品的再看草稿，两者都没有才算没写。
    """
    if not PLAN.exists():
        raise SystemExit(f"缺少计划文件：{PLAN}")
    plan = json.loads(PLAN.read_text(encoding="utf-8"))

    vault_arg = args.vault or os.environ.get("XHS_VAULT")
    vault = Path(os.path.expanduser(vault_arg)).resolve() if vault_arg else None
    if vault and not vault.is_dir():
        raise SystemExit(f"知识库目录不存在：{vault}")
    index = summary_index(vault) if vault else {}

    by_topic = defaultdict(list)
    for p in plan["packs"]:
        by_topic[(p["category"], p["topic"])].append(p)

    in_vault, in_draft = [], []
    missing, skeleton, partial = [], [], []

    for (cat, topic), packs in by_topic.items():
        need = {n for p in packs for n in p["notes"]}
        key = f"{cat}/{topic}"
        reasons: list[str] = []

        mdv = index.get((cat, topic))
        if mdv is not None:
            state, why = judge(mdv.read_text(encoding="utf-8"), need, is_summary=True)
            if state == "ok":
                in_vault.append(key)
                continue
            reasons.append(f"知识库成品{why}")

        md = DRAFTS / cat / f"{slug(topic)}.md"
        if md.exists():
            state, why = judge(md.read_text(encoding="utf-8"), need, is_summary=False)
            if state == "ok":
                in_draft.append(key)
                continue
            reasons.append(f"草稿{why}")

        if not reasons:
            missing.append(key)
        elif all("骨架" in r for r in reasons):
            skeleton.append(f"{key}（{'；'.join(reasons)}）")
        else:
            partial.append(f"{key}（{'；'.join(reasons)}）")

    done = len(in_vault) + len(in_draft)
    print(f"[kb] 完成 {done} / {len(by_topic)} 个主题（知识库 {len(in_vault)}，草稿 {len(in_draft)}）")
    if not vault:
        print("  只看了草稿；加 --vault <知识库路径> 可核对已入库的成品")
    if in_vault:
        print(f"  已入库（{len(in_vault)}）：")
        for x in in_vault:
            print("   ", x)
    if in_draft:
        print(f"  已有草稿、未入库（{len(in_draft)}）：")
        for x in in_draft:
            print("   ", x)
    if missing:
        print(f"  没写（{len(missing)}）：")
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
        md = DRAFTS / cat / f"{slug(topic)}.md"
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
    ck = sub.add_parser("check", help="校验汇总产物覆盖率")
    ck.add_argument("--vault", help="知识库根目录，也可用环境变量 XHS_VAULT；给了就优先认已入库的成品")
    args = ap.parse_args()
    return {
        "select": cmd_select,
        "plan": cmd_plan,
        "scaffold": cmd_scaffold,
        "check": cmd_check,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
