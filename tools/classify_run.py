"""Fill missing classification suggestions in existing note archives."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import classifier, pacing, store  # noqa: E402


def note_payload(raw_dir: Path, note_id: str, meta: dict) -> str:
    """Use the same classification input as newly archived notes."""
    d = raw_dir / f"note_{note_id}"
    desc = ""
    for name in ("raw_text.md",):
        p = d / name
        if p.exists():
            desc = p.read_text(encoding="utf-8").strip()
            break
    ocr_text = ""
    p = d / "ocr_text.md"
    if p.exists():
        ocr_text = p.read_text(encoding="utf-8").strip()
    return classifier.build_input(
        title=meta.get("title", ""),
        desc=desc,
        tags=meta.get("tags") or [],
        ocr_text=ocr_text,
        note_type=meta.get("note_type", "image"),
    )


def eligible(raw_dir: Path, force: bool = False) -> list[str]:
    """Select notes with text and, by default, no previous suggestion."""
    out = []
    for d in sorted(raw_dir.glob("note_*")):
        nid = d.name[len("note_"):]
        meta = store.read_meta(raw_dir, nid)
        if not meta:
            continue
        has_input = (d / "raw_text.md").exists() or (d / "ocr_text.md").exists()
        if not has_input:
            continue
        if not force and (meta.get("system_suggest_category") or "").strip():
            continue
        out.append(nid)
    return out


def apply_one(raw_dir: Path, note_id: str, cfg: classifier.LLMConfig) -> dict:
    """Generate one suggestion and report whether it was saved."""
    meta = store.read_meta(raw_dir, note_id)
    if meta is None:
        return {"note_id": note_id, "status": "missing_meta"}
    payload = note_payload(raw_dir, note_id, meta)
    cat, conf, model_note = classifier.suggest(cfg, payload)
    meta["system_suggest_category"] = cat
    meta["system_suggest_confidence"] = conf
    meta["system_suggest_model"] = model_note
    meta["system_suggest_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    # Keep non-model components of the pipeline version.
    pv = meta.get("pipeline_version", "")
    parts = pv.split(";")
    parts = [p for p in parts if not p.startswith("llm=")]
    parts.insert(2, f"llm={cfg.model if cat else 'none'}")
    meta["pipeline_version"] = ";".join(parts)
    store.write_meta(raw_dir, note_id, meta)
    return {"note_id": note_id, "status": "ok", "category": cat, "confidence": conf, "model": model_note}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="classify_run",
        description="给已归档素材补 LLM 分类建议（只写 system_suggest_*，不碰人工字段）。",
    )
    p.add_argument("--data-dir", type=Path, default=ROOT / "data", help="数据根目录")
    p.add_argument("--limit", type=int, default=0, help="只处理前 N 篇（0 = 全部）")
    p.add_argument("--force", action="store_true", help="已有建议也重跑")
    p.add_argument("--dry-run", action="store_true", help="只打印将处理什么，不请求、不写")
    p.add_argument("--pause", type=float, default=0.0, help="每条之间额外等待秒数（默认 0）")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    raw = args.data_dir / "raw"
    if not raw.exists():
        print(f"[classify] 素材目录不存在: {raw}", file=sys.stderr)
        return 2

    cfg = classifier.load_config(args.data_dir / "state")
    if not cfg.configured:
        print(
            "[classify] 未配置 LLM：默认 chatgpt 模式，先跑 python3 -m service llm login "
            "并用 llm models 选模型；改用 key 则设 PIPE_LLM_MODE=api 再配 "
            "PIPE_LLM_BASE_URL / PIPE_LLM_API_KEY / PIPE_LLM_MODEL。"
            "不写空建议、不假装成功。",
            file=sys.stderr,
        )
        return 2

    ids = eligible(raw, force=args.force)
    if args.limit > 0:
        ids = ids[:args.limit]
    if not ids:
        print("[classify] 没有待补建议的素材。")
        return 0

    print(f"[classify] 模型 {cfg.model}，待处理 {len(ids)} 篇" + ("（dry-run）" if args.dry_run else ""))
    if args.dry_run:
        for nid in ids[:10]:
            print(f"  {nid}")
        if len(ids) > 10:
            print(f"  ... 另 {len(ids) - 10} 篇")
        return 0

    ok = 0
    empty = 0
    failed = 0
    for i, nid in enumerate(ids, 1):
        pacing.DOC.wait()
        r = apply_one(raw, nid, cfg)
        if r["status"] != "ok":
            failed += 1
        elif r["category"]:
            ok += 1
        else:
            empty += 1
        if i % 20 == 0 or i == len(ids):
            print(f"[classify] {i}/{len(ids)}  有建议 {ok}  留空 {empty}  异常 {failed}")
        if args.pause > 0 and i < len(ids):
            time.sleep(args.pause)

    print(f"[classify] 完成：有建议 {ok} / 留空 {empty} / 异常 {failed}，共 {len(ids)} 篇")
    print("[classify] 下一步：人工复核确认 review_status / human_final_category，再跑分类抽检。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
