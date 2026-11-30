"""一条命令跑完全流程（PRD §12）。

编排本身不重新实现任何一步，只按固定顺序调用现成命令；唯一内联的是「自动分类」，
因为它要在导入后、勾选前把 pending 素材变成 confirmed，现有命令里没有这个动作。

两个永远不能自动化的动作不在本模块里：Chrome 扫码登录、人在 manual 段写补充。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from . import classifier, compose, config, selection, summary

ROOT = Path(__file__).resolve().parent.parent

STEPS = {
    0: "doctor",
    1: "db import",
    2: "分类建议",
    3: "勾选与分包",
    4: "LLM 写稿",
    5: "写入知识库",
}

CLASSIFY_SYSTEM_HEAD = """你在给个人小红书收藏做归类。只输出 JSON：{"category": "类名", "confidence": "high|medium|low"}。

候选类目（只能从中选一个）：
"""

CLASSIFY_SYSTEM_TAIL = """
规则：
- category 必须是候选类目里的原文，不要自拟、不要写「其他」「未分类」。
- 内容不足或太杂时选最接近的一个，confidence 给 low。
- 不要输出解释文字或额外字段。"""


class PipelineError(RuntimeError):
    """某一步失败，调用方据此退出。"""


def _run_cmd(argv: list[str], step: int, log) -> None:
    """跑一条子命令。失败抛 PipelineError，说清是哪一步。"""
    label = f"[{step}/5] {STEPS[step]}"
    log(f"{label}：{' '.join(argv[1:]) if len(argv) > 1 else ''}")
    try:
        res = subprocess.run(argv, cwd=ROOT, check=False)
    except OSError as e:
        raise PipelineError(f"{label} 启动失败：{type(e).__name__}") from None
    if res.returncode:
        raise PipelineError(f"{label} 失败（退出码 {res.returncode}）")


def _categories(state_dir: Path) -> list[str]:
    """候选类目取仓库模板，本地 categories.json 可覆盖。"""
    local = Path(state_dir).parent / "derived" / "categories.json"
    path = local if local.exists() else ROOT / "templates" / "categories.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return [c["name"] for c in data]


def auto_classify(
    db_path: Path,
    state_dir: Path,
    cfg: classifier.LLMConfig,
    chat_fn=None,
    log=None,
) -> dict:
    """把 pending 且没有最终类目的素材，用 LLM 建议直接确认为最终类目。

    一键模式里人已经用 --all 授权「全部处理」，所以这里不再等人工复核；
    需要改的人可以在写稿前用 tools/review_apply.py 改 human_final_category。
    返回 {classified, skipped, failed}。
    """
    say = log or (lambda *a: None)
    if not db_path.exists():
        raise PipelineError(f"缺少源数据库：{db_path}，先跑 db import")
    if not cfg.configured and chat_fn is None:
        raise PipelineError(
            "分类需要 LLM 但没有配置。设置 PIPE_LLM_BASE_URL / PIPE_LLM_API_KEY "
            "后重跑 --from 2；或先用 tools/review_apply.py 人工补分类"
        )

    cats = _categories(state_dir)
    system = CLASSIFY_SYSTEM_HEAD + "\n".join("- " + c for c in cats) + CLASSIFY_SYSTEM_TAIL
    send = chat_fn or (lambda s, u: compose.chat(cfg, s, u, max_tokens=120, timeout=60))

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT note_id, title, raw_text, ocr_text FROM notes "
            "WHERE review_status = 'pending' AND (final_category IS NULL OR final_category = '')"
        ).fetchall()
    finally:
        conn.close()

    out = {"classified": 0, "skipped": 0, "failed": 0}
    updates: list[tuple[str, str]] = []
    for nid, title, raw, ocr in rows:
        payload = f"标题：{title or '（无）'}\n正文：\n{(raw or '')[:2000]}\n图片文字：\n{(ocr or '')[:1000]}"
        try:
            reply = send(system, payload)
            obj = classifier._extract_json(reply)
            cat = (obj.get("category") or "").strip()
            conf = (obj.get("confidence") or "low").strip().lower()
        except (compose.ComposeError, ValueError, TypeError):
            cat, conf = "", "low"
        if cat not in cats:
            out["failed"] += 1
            continue
        updates.append((cat, conf, nid))
        out["classified"] += 1

    if updates:
        conn = sqlite3.connect(db_path)
        try:
            conn.executemany(
                "UPDATE notes SET suggest_category = ?, suggest_confidence = ?, "
                "final_category = ?, review_status = 'confirmed' WHERE note_id = ?",
                [(c, conf, c, nid) for c, conf, nid in updates],
            )
            conn.commit()
        finally:
            conn.close()
    say(f"    分类 {out['classified']} 条，未识别 {out['failed']} 条")
    return out


def run_all(
    vault: str | Path,
    dry_run: bool = False,
    all_cats: bool = False,
    from_step: int = 0,
    rebuild: bool = False,
    chat_fn=None,
    log=None,
) -> dict:
    """按 0→5 顺序执行。dry_run 只跑到第 3 步，不调 LLM、不写盘。"""
    say = log or (lambda *a: None)
    cfg = config.Config().ensure()
    vault = Path(os.path.expanduser(str(vault))).resolve()
    if not vault.is_dir():
        raise PipelineError(f"知识库目录不存在：{vault}")

    llm = classifier.load_config(cfg.state_dir)
    steps_done: list[int] = []
    stats: dict[str, object] = {}

    if from_step <= 0:
        _run_cmd([sys.executable, "-m", "service", "doctor"], 0, say)
        steps_done.append(0)
    else:
        say(f"[0/5] doctor：跳过（--from {from_step}）")

    if from_step <= 1:
        argv = [sys.executable, "-m", "service", "db", "import"]
        if rebuild:
            argv.append("--rebuild")
        _run_cmd(argv, 1, say)
        steps_done.append(1)
    else:
        say(f"[1/5] db import：跳过（--from {from_step}）")

    if from_step <= 2:
        say("[2/5] 分类建议")
        pending = _count_pending(cfg.library_db)
        if pending == 0:
            say("    没有 pending 素材，跳过")
        else:
            stats["classify"] = auto_classify(
                cfg.library_db, cfg.state_dir, llm, chat_fn=chat_fn, log=say
            )
        steps_done.append(2)
    else:
        say(f"[2/5] 分类建议：跳过（--from {from_step}）")

    if from_step <= 3:
        _run_cmd([sys.executable, str(ROOT / "tools" / "kb_build.py"), "select"], 3, say)
        if all_cats:
            csv_path = cfg.data_dir / "derived" / "selection.csv"
            rows = selection.load(csv_path)
            selection.apply_choice(rows, {r["大类"] for r in rows}, True)
            selection.save(csv_path, rows)
            say(f"    已全选 {len(rows)} 个大类")
        _run_cmd([sys.executable, str(ROOT / "tools" / "kb_build.py"), "plan"], 3, say)
        steps_done.append(3)
    else:
        say(f"[3/5] 勾选与分包：跳过（--from {from_step}）")

    if dry_run:
        say("[dry-run] 到分包为止，未调 LLM、未写知识库")
        return {"dry_run": True, "steps": steps_done, "stats": stats}

    if from_step <= 4:
        say("[4/5] LLM 写稿")
        res = compose.build_drafts(
            cfg.data_dir / "derived" / "plan.json",
            cfg.data_dir / "derived" / "packs",
            cfg.data_dir / "derived" / "drafts",
            llm, chat_fn=chat_fn, log=say,
        )
        stats["compose"] = res["counts"]
        steps_done.append(4)
        if res["failures"]:
            say("    写稿失败的题目：")
            for key, why in res["failures"]:
                say(f"      {key}：{why}")
    else:
        say(f"[4/5] LLM 写稿：跳过（--from {from_step}）")

    if from_step <= 5:
        _run_cmd(
            [sys.executable, "-m", "service", "summary", "build",
             "--vault", str(vault), "--apply"],
            5, say,
        )
        steps_done.append(5)
    else:
        say(f"[5/5] 写入知识库：跳过（--from {from_step}）")

    return {"dry_run": False, "steps": steps_done, "stats": stats,
            "vault": str(vault)}


def _count_pending(db_path: Path) -> int:
    if not Path(db_path).exists():
        return 0
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT count(*) FROM notes WHERE review_status = 'pending' "
            "AND (final_category IS NULL OR final_category = '')"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()
