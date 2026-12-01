"""Assemble topic drafts into vault files and preserve user-edited sections."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import store

GEN_BEGIN = "<!-- generated:begin -->"
GEN_END = "<!-- generated:end -->"
MAN_BEGIN = "<!-- manual:begin -->"
MAN_END = "<!-- manual:end -->"

_MARKERS = (GEN_BEGIN, GEN_END, MAN_BEGIN, MAN_END)
_MARKER = re.compile(r"^(" + "|".join(map(re.escape, _MARKERS)) + r")(?=\r?$)", re.M)
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.M | re.S)
_META_KEYS = ("type", "topic", "category", "generated_at", "notes", "generated_hash")
DRAFT_INPUT = "<!-- draft-input: {} -->"
_DRAFT_HEADER = re.compile(r"\A<!-- draft-input: (sha256:[0-9a-f]{64}) -->\r?\n")

NOTE_ID_RE = re.compile(r"\b[0-9a-f]{24}\b")

MANUAL_STUB = "## 我的补充"

CONFLICT_MANUAL_DOC = "manual_doc"
CONFLICT_EDITED = "generated_edited"
CONFLICT_UNTERMINATED = "section_unterminated"


def sha256(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse(text: str) -> dict:
    """Find sections without losing the original Markdown offsets."""
    front = _FRONTMATTER.match(text)
    markers = list(_MARKER.finditer(text, front.end() if front else 0))
    order = tuple(m.group(1) for m in markers)
    parsed = {
        "front": front.group(1).strip() if front else "",
        "front_span": front.span(1) if front else None,
        "has_generated": GEN_BEGIN in order,
        "generated": "" if not markers else None,
        "manual": "" if not markers else None,
    }
    if order == _MARKERS:
        g_begin, g_end, m_begin, m_end = markers
        parsed["generated_span"] = (g_begin.end(), g_end.start())
        parsed["generated"] = text[g_begin.end():g_end.start()].replace("\r\n", "\n").strip("\n")
        parsed["manual"] = text[m_begin.end():m_end.start()].replace("\r\n", "\n").strip("\n")
    return parsed


def _meta_fields(meta: dict) -> dict[str, str]:
    return {key: f"{key}: {meta[key]}" for key in _META_KEYS if key in meta}


def compose(meta: dict, generated: str, manual: str) -> str:
    """Render a new summary."""
    fields = _meta_fields(meta)
    return "\n".join([
        "---", *fields.values(), "---", GEN_BEGIN, generated.strip("\n"), GEN_END,
        "", MAN_BEGIN, manual.strip("\n") or MANUAL_STUB, MAN_END, "",
    ])


def _update_document(text: str, parsed: dict, meta: dict, generated: str) -> str:
    """Replace the generated block and app-owned frontmatter fields only."""
    start, end = parsed["generated_span"]
    newline = "\r\n" if text[start:start + 2] == "\r\n" else "\n"
    body = generated.replace("\n", newline)
    text = text[:start] + newline + body + newline + text[end:]
    fields = _meta_fields(meta)
    span = parsed["front_span"]
    if span is None:
        return newline.join(["---", *fields.values(), "---", ""]) + text
    start, end = span
    kept = []
    for line in text[start:end].splitlines(keepends=True):
        key = line.partition(":")[0]
        if key in fields:
            if fields[key]:
                kept.append(fields[key] + newline)
                fields[key] = ""
        else:
            kept.append(line)
    kept.extend(value + newline for value in fields.values() if value)
    return text[:start] + "".join(kept) + text[end:]


def read_draft(path: Path) -> tuple[str, str]:
    """Return an optional input fingerprint and the Markdown body."""
    text = path.read_text(encoding="utf-8")
    header = _DRAFT_HEADER.match(text)
    if header is None:
        return "", text.strip()
    return header.group(1), text[header.end():].strip()


def missing_ids(text: str, note_ids: list[str]) -> list[str]:
    """Find planned source IDs missing from the draft or its source index."""
    present = set(NOTE_ID_RE.findall(text))
    return [n for n in note_ids if n not in present]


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
    store.atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=1) + "\n")


def write_one(
    md_path: Path,
    generated: str,
    meta: dict,
    state: dict,
    key: str,
    dry_run: bool = True,
) -> dict:
    """Write one topic summary and report its result or conflict."""
    md_path = Path(md_path)
    now = store.now_iso()
    generated = generated.replace("\r\n", "\n").strip("\n")
    if _MARKER.search(generated):
        return {"action": "conflict", "reason": CONFLICT_UNTERMINATED,
                "detail": "新正文含段落标记，不覆盖"}
    new_hash = sha256(generated)
    meta = {**meta, "generated_at": now, "generated_hash": new_hash}

    if not md_path.exists():
        if not dry_run:
            text = compose(meta, generated, "")
            store.atomic_write_text(md_path, text)
            # Hash the parsed manual section so newline normalization matches later runs.
            state["topics"][key] = {
                "md_path": str(md_path),
                "generated_hash": new_hash,
                "manual_hash": sha256(parse(text)["manual"]),
                "built_at": now,
            }
        return {"action": "would_create" if dry_run else "created", "reason": "新建"}

    old_text = md_path.read_bytes().decode("utf-8")
    parsed = parse(old_text)

    if parsed["generated"] is None:
        return {
            "action": "conflict",
            "reason": CONFLICT_UNTERMINATED,
            "detail": "段落标记缺失、重复或顺序错误，边界无法确定，不覆盖",
        }
    if not parsed["has_generated"]:
        return {
            "action": "conflict",
            "reason": CONFLICT_MANUAL_DOC,
            "detail": "文件存在但无 generated 标记，判为人工文档，不覆盖",
        }

    prev = state["topics"].get(key)
    old_gen_hash = sha256(parsed["generated"])
    cur_manual_hash = sha256(parsed["manual"])
    relocated = prev is not None and prev.get("md_path") != str(md_path)

    if prev is None:
        # Adopt an existing generated section as the first baseline.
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
                if relocated:
                    state["topics"][key]["md_path"] = str(md_path)
            return {"action": "manual_only", "reason": "正文未变，仅登记人工补充"}
        # Record the new vault path even if the file content is unchanged.
        if relocated and not dry_run:
            state["topics"][key]["md_path"] = str(md_path)
        return {"action": prefix + "unchanged", "reason": "内容一致，未写盘"}

    if not dry_run:
        text = _update_document(old_text, parsed, meta, generated)
        store.atomic_write_text(md_path, text)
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


def check_vault(vault: Path, target: str) -> Path:
    """Resolve the target and reject paths outside the vault, including symlinks."""
    root = Path(vault).resolve()
    dest = (root / target).resolve()
    if dest != root and root not in dest.parents:
        raise ValueError(f"目标目录逃出 vault：{target}")
    return dest


def slug(topic: str) -> str:
    """Collapse whitespace to underscores for a topic filename."""
    return re.sub(r"\s+", "_", topic.strip())


def topics_of(plan: dict) -> dict[tuple[str, str], list[str]]:
    """Collect source IDs per topic across all packs."""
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
) -> dict:
    """Assemble the planned topic drafts into vault files."""
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    state = load_state(Path(state_path))
    state["conflicts"] = []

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
        _, body = read_draft(draft)
        lost = missing_ids(body, note_ids)
        if lost:
            counts["missing_ids"] = counts.get("missing_ids", 0) + 1
            conflicts.append((key, f"正文漏了 {len(lost)} 条 note_id：{', '.join(lost[:3])}…"))
            continue
        if "[[" in body:
            # Use source links since the vault contains summaries rather than individual notes.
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
