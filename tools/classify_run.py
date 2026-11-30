"""批量补分类建议：读已归档素材，调 LLM 写回 meta 的 system_suggest_* 字段。

为什么单独做：806 条素材采集时没配 LLM，system_suggest_category 全空。
分类建议是增强项，可以随时补跑，不该跟采集耦合（PRD §6.4）。

用法：

    python3 tools/classify_run.py --dry-run          # 只打印将处理什么，不请求、不写
    python3 tools/classify_run.py --limit 30         # 先跑 30 篇看效果
    python3 tools/classify_run.py                    # 全量

配置（三选一，按优先级）：

    PIPE_LLM_BASE_URL / PIPE_LLM_API_KEY / PIPE_LLM_MODEL   环境变量
    data/state/config.json 的 llm 段                        本地文件

没配置时明确报错退出，不写空建议、不假装成功。人工字段（human_*、
review_status）一律不碰——LLM 只出建议，决定权在人（PRD §8.6）。
重试与写回策略：单条失败留空 + low，记录 model_note，不中断整批；
已写过建议的条目默认跳过（断点续跑），--force 可重跑。
"""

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
    """拼分类输入：标题 + 话题 + 正文 + OCR 文本。与采集链路用同一个 build_input。"""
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
    """有正文或 OCR 文本、且（默认）还没有建议的 note_id，按 id 排序保证可复现。"""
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
    """给单条补建议。返回写回结果，供调用方统计。"""
    meta = store.read_meta(raw_dir, note_id)
    if meta is None:
        return {"note_id": note_id, "status": "missing_meta"}
    payload = note_payload(raw_dir, note_id, meta)
    cat, conf, model_note = classifier.suggest(cfg, payload)
    meta["system_suggest_category"] = cat
    meta["system_suggest_confidence"] = conf
    meta["system_suggest_model"] = model_note
    meta["system_suggest_at"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    # 只更新 pipeline_version 的 llm 段，不碰其它能力位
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

    # 走与采集同一节奏节流：不因为补分类就把接口打爆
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
            empty += 1  # 模型看不准就留空，这是正确行为
        if i % 20 == 0 or i == len(ids):
            print(f"[classify] {i}/{len(ids)}  有建议 {ok}  留空 {empty}  异常 {failed}")
        if args.pause > 0 and i < len(ids):
            time.sleep(args.pause)

    print(f"[classify] 完成：有建议 {ok} / 留空 {empty} / 异常 {failed}，共 {len(ids)} 篇")
    print("[classify] 下一步：人工复核确认 review_status / human_final_category，再跑分类抽检。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
