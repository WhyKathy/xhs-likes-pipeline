"""知识库汇总：把正文草稿组装成 vault 里的 md，并保护人工补充段。

分工是刻意的：

  程序  frontmatter、段落标记、对账（正文引用的 note_id 是否覆盖计划里的全部）、
        写盘、冲突检测
  人    正文本身

正文不由程序拼装，因为汇总质量取决于「读完几十条笔记后怎么组织观点」，
拼接做不到；但机械部分必须由程序兜住——尤其是不能把人写进去的补充覆盖掉。

md 内两段标记是这套保护的基础：

    <!-- generated:begin --> … <!-- generated:end -->   程序写，重算时整段替换
    <!-- manual:begin -->   … <!-- manual:end -->       人写，重算时原样保留
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path

GEN_BEGIN = "<!-- generated:begin -->"
GEN_END = "<!-- generated:end -->"
MAN_BEGIN = "<!-- manual:begin -->"
MAN_END = "<!-- manual:end -->"

NOTE_ID_RE = re.compile(r"\b[0-9a-f]{24}\b")

MANUAL_STUB = "## 我的补充"

# 冲突类型：说清「为什么没写」，人才能决定要不要强写
CONFLICT_MANUAL_DOC = "manual_doc"      # 文件存在但没有任何标记，判为人工文档
CONFLICT_EDITED = "generated_edited"    # 有标记但 generated 段被手工改过


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha256(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 解析


def parse(text: str) -> dict:
    """切出 frontmatter / generated 段 / manual 段。

    三段都可能缺：新文件没有标记，人工文档一段标记都没有。
    """
    front, rest = "", text
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end >= 0:
            front = text[4:end].strip()
            rest = text[end + 4:]

    def section(begin: str, end_mark: str) -> str:
        i = rest.find(begin)
        if i < 0:
            return ""
        j = rest.find(end_mark, i + len(begin))
        if j < 0:
            return ""
        return rest[i + len(begin):j].strip("\n")

    return {
        "front": front,
        "generated": section(GEN_BEGIN, GEN_END),
        "manual": section(MAN_BEGIN, MAN_END),
        "has_generated": GEN_BEGIN in rest,
        "has_manual": MAN_BEGIN in rest,
    }


def compose(meta: dict, generated: str, manual: str) -> str:
    """按固定版式组装。manual 段为空时留空节，重算时不会把它补成别的内容。"""
    lines = ["---"]
    for k in ("type", "topic", "category", "generated_at", "notes", "generated_hash"):
        if k in meta:
            lines.append(f"{k}: {meta[k]}")
    lines += ["---", GEN_BEGIN, generated.strip("\n"), GEN_END, "", MAN_BEGIN]
    body = manual.strip("\n") or MANUAL_STUB
    lines += [body, MAN_END, ""]
    return "\n".join(lines)


def missing_ids(text: str, note_ids: list[str]) -> list[str]:
    """对账：计划里参与汇总的 note_id，必须都在正文（含来源索引）里出现。

    这是「不丢料」的唯一硬检查。漏了就不能写盘——写进去的 md 看起来完整，
    实际上有一部分素材从此没人知道它被汇总过。
    """
    present = set(NOTE_ID_RE.findall(text))
    return [n for n in note_ids if n not in present]


# ---------------------------------------------------------------- 写盘


def load_state(path: Path) -> dict:
    if not path.exists():
        return {"topics": {}, "conflicts": []}
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"topics": {}, "conflicts": []}
    d.setdefault("topics", {})
    d.setdefault("conflicts", [])
    return d


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def write_one(
    md_path: Path,
    generated: str,
    meta: dict,
    state: dict,
    key: str,
    dry_run: bool = True,
) -> dict:
    """写一份 md。返回 {action, reason}。

    action：created / updated / unchanged / manual_only / conflict / would_*

    判断顺序是有意的：先看正文有没有变，再看 manual 动没动。「正文没变就不写盘」
    必须在时间戳之前判断——否则每跑一次 `generated_at` 都不同，永远判成「内容变了」，
    幂等就没了。
    """
    md_path = Path(md_path)
    now = now_iso()
    new_hash = sha256(generated)

    if not md_path.exists():
        text = compose({**meta, "generated_at": now, "generated_hash": new_hash}, generated, "")
        if not dry_run:
            md_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = md_path.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, md_path)
            # manual_hash 用「写完之后解析出来的内容」算，不能用 MANUAL_STUB 直接算：
            # 落盘时首尾换行会被吃掉，算出来的 hash 和下一次解析的结果对不上，
            # 第二次跑就会误判成「人补过内容」。
            state["topics"][key] = {
                "md_path": str(md_path),
                "generated_hash": new_hash,
                "manual_hash": sha256(parse(text)["manual"]),
                "built_at": now,
            }
        return {"action": "would_create" if dry_run else "created", "reason": "新建"}

    old_text = md_path.read_text(encoding="utf-8")
    parsed = parse(old_text)

    if not parsed["has_generated"]:
        return {
            "action": "conflict",
            "reason": CONFLICT_MANUAL_DOC,
            "detail": "文件存在但无 generated 标记，判为人工文档，不覆盖",
        }

    prev = state["topics"].get(key)
    old_gen_hash = sha256(parsed["generated"])
    cur_manual_hash = sha256(parsed["manual"])

    if prev is None:
        # 没有 state 记录就无法判断这段有没有被人改过。首次纳管：把当前内容记为基线，
        # 允许本次写入并在输出里说明——否则第一次跑永远写不进去。
        state["topics"][key] = {
            "md_path": str(md_path),
            "generated_hash": old_gen_hash,
            "manual_hash": cur_manual_hash,
            "built_at": now,
        }
        baseline = True
    elif prev.get("generated_hash") and prev["generated_hash"] != old_gen_hash:
        return {
            "action": "conflict",
            "reason": CONFLICT_EDITED,
            "detail": "generated 段与上次记录不一致，判为人工改过，不覆盖",
        }
    else:
        baseline = False

    prefix = "baselined+" if baseline else ""

    if new_hash == old_gen_hash:
        if prev is not None and prev.get("manual_hash") != cur_manual_hash:
            if not dry_run:
                state["topics"][key]["manual_hash"] = cur_manual_hash
            return {"action": "manual_only", "reason": "正文未变，仅登记人工补充"}
        return {"action": prefix + "unchanged", "reason": "内容一致，未写盘"}

    text = compose(
        {**meta, "generated_at": now, "generated_hash": new_hash}, generated, parsed["manual"]
    )
    if not dry_run:
        tmp = md_path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, md_path)
        state["topics"][key] = {
            "md_path": str(md_path),
            "generated_hash": new_hash,
            "manual_hash": cur_manual_hash,
            "built_at": now,
        }
    return {
        "action": prefix + ("would_update" if dry_run else "updated"),
        "reason": "替换 generated 段",
    }


def read_selection(path: Path) -> set[str] | None:
    """读勾选清单，返回标了「是」的大类。

    文件不存在时返回 None，表示「没有清单可依」——调用方决定是报错还是放行。
    标「否」和空值都不算选：早期版本用 `in` 判断，结果「否」的行照样汇总，
    等于勾了没用。
    """
    p = Path(path)
    if not p.exists():
        return None
    out: set[str] = set()
    with p.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            cat = (row.get("大类") or "").strip()
            if cat and (row.get("入库") or "").strip() == "是":
                out.add(cat)
    return out


def check_vault(vault: Path, target: str) -> Path:
    """目标目录必须在 vault 内。resolve 后比对前缀，挡住 ../ 与符号链接逃逸。"""
    root = Path(vault).resolve()
    dest = (root / target).resolve()
    if dest != root and root not in dest.parents:
        raise ValueError(f"目标目录逃出 vault：{target}")
    return dest


def slug(topic: str) -> str:
    """主题名转文件名：空白折成下划线，与编排工具保持一致。"""
    return re.sub(r"\s+", "_", topic.strip())


def topics_of(plan: dict) -> dict[tuple[str, str], list[str]]:
    """从计划里还原「(大类, 主题) → note_id 列表」。分片不影响主题归属。"""
    out: dict[tuple[str, str], list[str]] = {}
    for p in plan.get("packs", []):
        key = (p["category"], p["topic"])
        out.setdefault(key, [])
        for nid in p["notes"]:
            if nid not in out[key]:
                out[key].append(nid)
    return out


def build_all(
    plan_path: Path,
    drafts_dir: Path,
    vault: Path,
    state_path: Path,
    dry_run: bool = True,
    only: str | None = None,
    allowed: set[str] | None = None,
    log=None,
) -> dict:
    """遍历计划里的主题，把草稿组装进 vault。

    草稿约定放 `{drafts}/<大类>/<主题>.md`，内容是正文（含来源索引）。
    没有草稿的主题跳过并报出——空的主题不该产出空文件。
    `allowed` 是勾选清单里的大类集合；None 表示不按勾选过滤。
    """
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    state = load_state(Path(state_path))
    state["conflicts"] = []          # 每次跑重新收集，避免历史冲突一直挂着

    counts: dict[str, int] = {}
    details: list[tuple[str, str, str]] = []
    conflicts: list[tuple[str, str]] = []
    no_draft: list[str] = []
    unselected: list[str] = []

    for (cat, topic), note_ids in sorted(topics_of(plan).items()):
        key = f"{cat}/{topic}"
        if only and only != key:
            continue
        if allowed is not None and cat not in allowed:
            unselected.append(key)
            continue
        target_dir = plan.get("targets", {}).get(cat, {}).get("dir") or cat
        draft = Path(drafts_dir) / cat / f"{slug(topic)}.md"

        if not draft.exists():
            no_draft.append(key)
            continue
        body = draft.read_text(encoding="utf-8").strip()
        lost = missing_ids(body, note_ids)
        if lost:
            counts["missing_ids"] = counts.get("missing_ids", 0) + 1
            conflicts.append((key, f"正文漏了 {len(lost)} 条 note_id：{', '.join(lost[:3])}…"))
            continue
        if "[[" in body:
            # vault 里没有单篇文件，[[note_id]] 只会变成一批未创建的红色链接
            counts["wikilink"] = counts.get("wikilink", 0) + 1
            conflicts.append((key, "正文含 [[ ]] 双链；vault 里没有对应文件，回看原文应走数据库"))
            continue

        dest_dir = check_vault(vault, str(target_dir))
        md_path = dest_dir / f"{slug(topic)}.md"
        meta = {
            "type": "xhs_summary",
            "topic": key,
            "category": cat,
            "notes": len(note_ids),
        }
        res = write_one(md_path, body, meta, state, key, dry_run=dry_run)
        counts[res["action"]] = counts.get(res["action"], 0) + 1
        if res["action"] == "conflict":
            conflicts.append((key, res.get("detail") or res["reason"]))
        else:
            details.append((key, res["action"], str(md_path)))

    if not dry_run:
        state["conflicts"] = [{"topic": k, "reason": r} for k, r in conflicts]
        save_state(Path(state_path), state)

    return {
        "counts": counts,
        "details": details,
        "conflicts": conflicts,
        "no_draft": no_draft,
        "unselected": unselected,
        "dry_run": dry_run,
    }
