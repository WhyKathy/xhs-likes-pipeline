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

from . import classifier, compose, config, llm, selection, taxonomy, term

ROOT = Path(__file__).resolve().parent.parent

# 键是 --from 的步号（兼容旧用法），显示时从 1 数到 6。
STEPS = {
    0: "环境检查",
    1: "数据入库",
    2: "自动分类",
    3: "勾选与分包",
    4: "LLM 写稿",
    5: "写入知识库",
}
TOTAL = len(STEPS)

class PipelineError(RuntimeError):
    """某一步失败，调用方据此退出。"""


def _run_cmd(argv: list[str], reporter: term.Reporter) -> None:
    """跑一条子命令。子进程的每行输出都缩进，失败说清是哪一步。"""
    parts = [str(a) for a in argv]
    if parts[1:2] == ["-m"]:
        shown = "python -m " + " ".join(parts[2:])
    else:
        shown = "python " + " ".join(parts[1:])
    reporter.detail("$ " + shown)
    try:
        proc = subprocess.Popen(
            argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1,
        )
    except OSError as e:
        raise PipelineError(f"启动失败：{type(e).__name__}") from None
    assert proc.stdout is not None
    for line in proc.stdout:
        reporter.detail(line.rstrip("\n"))
    code = proc.wait()
    if code:
        raise PipelineError(f"子进程退出码 {code}")


def auto_classify(
    db_path: Path,
    state_dir: Path,
    cfg: classifier.LLMConfig,
    chat_fn=None,
    log=None,
) -> dict:
    """把 pending 素材的「主题」翻成大类并确认。

    主题在采集期就定过了（worker 存进 suggest_category），这里绝大多数条目只需查表；
    只有采集时没配 LLM、或模型没挑出来的条目，才补一次调用。
    Returns classified, failed, and lookup counts.
    """
    say = log or (lambda *a: None)
    if not db_path.exists():
        raise PipelineError(f"缺少源数据库：{db_path}，先跑 db import")

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT note_id, title, raw_text, ocr_text, suggest_category, suggest_confidence "
            "FROM notes WHERE review_status = 'pending' "
            "AND (final_category IS NULL OR final_category = '')"
        ).fetchall()
    finally:
        conn.close()

    if chat_fn is None and not cfg.configured and any(
        not taxonomy.category_of(row[4] or "", state_dir) for row in rows
    ):
        hint = ("chatgpt 模式还没登录，先跑 python3 -m service llm login"
                if cfg.mode == "chatgpt" else
                "设置 PIPE_LLM_BASE_URL / PIPE_LLM_API_KEY")
        raise PipelineError(
            f"分类需要 LLM 但没有配置。{hint} 后重跑 --from 2；"
            "或先用 tools/review_apply.py 人工补分类"
        )

    system = classifier.system_prompt(state_dir)
    send = chat_fn or (lambda s, u: llm.chat(cfg, s, u, max_tokens=60, timeout=60))

    out = {"classified": 0, "failed": 0, "lookup": 0}
    updates: list[tuple[str, str, str, str]] = []
    failure = None
    for nid, title, raw, ocr, sug, sug_conf in rows:
        topic = (sug or "").strip()
        conf = (sug_conf or "medium").strip().lower()
        if conf not in ("high", "medium", "low"):
            conf = "medium"
        cat = taxonomy.category_of(topic, state_dir)
        if cat:
            out["lookup"] += 1
        else:
            payload = classifier.build_input(title, raw or "", [], ocr or "", "")
            try:
                topic, conf = classifier.parse_suggestion(send(system, payload), state_dir)
            except llm.LLMError as exc:
                failure = exc
                break
            cat = taxonomy.category_of(topic, state_dir)

        if not cat:
            out["failed"] += 1
            continue
        updates.append((topic, conf, cat, nid))

    if updates:
        conn = sqlite3.connect(db_path)
        try:
            cursor = conn.executemany(
                "UPDATE notes SET suggest_category = ?, suggest_confidence = ?, "
                "final_category = ?, review_status = 'confirmed' WHERE note_id = ? "
                "AND review_status = 'pending' AND (final_category IS NULL OR final_category = '')",
                updates,
            )
            conn.commit()
            out["classified"] = cursor.rowcount
        finally:
            conn.close()
    say(f"分类 {out['classified']} 条（{out['lookup']} 条来自采集期主题），"
        f"未识别 {out['failed']} 条")
    if failure is not None:
        raise PipelineError(f"自动分类中断，已保存 {out['classified']} 条；"
                            f"{failure}。处理后重跑 --from 2") from None
    return out


def run_all(
    vault: str | Path,
    dry_run: bool = False,
    all_cats: bool = False,
    from_step: int = 0,
    rebuild: bool = False,
    chat_fn=None,
    log=None,
    reporter: term.Reporter | None = None,
) -> dict:
    """按 0→5 顺序执行。dry_run 跑完 step 0–3（到勾选与分包），不调 LLM、不写知识库。"""
    report = reporter or term.Reporter.from_log(log)
    cfg = config.Config().ensure()
    vault = Path(os.path.expanduser(str(vault))).resolve()
    if not vault.is_dir():
        raise PipelineError(f"知识库目录不存在：{vault}")

    report.header("小红书收藏 → 知识库", f"目标  {vault}")
    llm_cfg = classifier.load_config(cfg.state_dir)
    steps_done: list[int] = []
    stats: dict[str, object] = {}

    def run(step: int, work):
        """统一包装一步：显示开始/完成/耗时，失败由 Reporter 打叉。"""
        n = step + 1
        if from_step > step:
            report.skip(n, TOTAL, STEPS[step], f"--from {from_step}")
            return None
        with report.step(n, TOTAL, STEPS[step]) as state:
            result = work(state)
            steps_done.append(step)
            return result

    run(0, lambda state: _run_cmd([sys.executable, "-m", "service", "doctor"], report))

    def import_step(state):
        argv = [sys.executable, "-m", "service", "db", "import"]
        if rebuild:
            argv.append("--rebuild")
        _run_cmd(argv, report)

    run(1, import_step)

    def classify_step(state):
        if dry_run:
            state.set("预演，跳过自动分类")
            return
        pending = _count_pending(cfg.library_db)
        if pending == 0:
            state.set("无 pending，无需分类")
            return
        stats["classify"] = auto_classify(
            cfg.library_db, cfg.state_dir, llm_cfg, chat_fn=chat_fn, log=report.detail
        )
        state.set(f"确认 {stats['classify']['classified']} 条")

    run(2, classify_step)

    def select_step(state):
        _run_cmd([sys.executable, str(ROOT / "tools" / "kb_build.py"), "select"], report)
        if all_cats:
            csv_path = cfg.data_dir / "derived" / "selection.csv"
            rows = selection.load(csv_path)
            selection.apply_choice(rows, {r["大类"] for r in rows}, True)
            selection.save(csv_path, rows)
            report.detail(f"已全选 {len(rows)} 个大类")
        _run_cmd([sys.executable, str(ROOT / "tools" / "kb_build.py"), "plan"], report)

    run(3, select_step)

    if dry_run:
        report.skip(5, TOTAL, STEPS[4], "dry-run")
        report.skip(6, TOTAL, STEPS[5], "dry-run")
        report.summary(
            [f"预演完成：{len(steps_done)}/{TOTAL} 步", "未调 LLM、未写知识库"],
            ok=True,
        )
        return {"dry_run": True, "steps": steps_done, "stats": stats}

    def compose_step(state):
        res = compose.build_drafts(
            cfg.data_dir / "derived" / "plan.json",
            cfg.data_dir / "derived" / "packs",
            cfg.data_dir / "derived" / "drafts",
            llm_cfg, chat_fn=chat_fn, log=report.detail,
        )
        stats["compose"] = res["counts"]
        written = res["counts"].get("written", 0)
        skipped = res["counts"].get("skipped", 0)
        failed = len(res["failures"])
        state.set(f"写成 {written} 篇，跳过 {skipped} 篇，失败 {failed} 篇")
        if failed:
            for key, why in res["failures"]:
                report.warn(f"{key}：{why}")
            raise PipelineError(
                f"写成 {written} 篇，跳过 {skipped} 篇，失败 {failed} 篇。"
                "已保留成功草稿，处理后重跑 --from 4 继续写入知识库"
            )

    run(4, compose_step)

    def build_step(state):
        _run_cmd(
            [sys.executable, "-m", "service", "summary", "build",
             "--vault", str(vault), "--apply"],
            report,
        )

    run(5, build_step)

    report.summary([f"全部完成：{len(steps_done)}/{TOTAL} 步", f"知识库  {vault}"])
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
