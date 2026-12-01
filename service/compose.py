"""LLM 写稿：把素材包按主题写成汇总正文，落进 drafts/ 供 summary build 组装。

模型调用统一走 `llm.chat`，本模块只管 prompt、对账、落盘。

三条硬约束（PRD §10.4 / §12.4）：
  1. 对账不过不写盘。参与汇总的 note_id 缺一个都不行，重试一次仍缺就报失败。
  2. 正文禁 [[ ]] 双链。vault 里没有单篇文件，双链只会变成死链。
  3. 不配 LLM 就报错退出，不产空草稿、不假装成功。

草稿存在且对账通过时跳过，不重复烧 token。调用方可用 chat_fn 注入假客户端做测试。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import classifier, llm
from .llm import LLMError as ComposeError  # 历史名称，外部代码与测试按它捕获
from .summary import missing_ids, slug, topics_of

SYSTEM_PROMPT = """你在给一个人的小红书收藏做主题汇总。素材是多条笔记，正文里可能有 OCR 识别出的图片文字。

按五步做，但只输出最终正文，不要输出步骤说明：

1. 逐条读素材，记下每条贡献了什么；重复的合并，独有的保留。
2. 把同一观点合为一个论点，挂多个来源；大纲按知识结构组织，不按笔记顺序流水账。
3. 每个论点后用 [n] 标注来源，[n] 对应文末来源索引。
4. 原帖只给问题不给答案的（面经、求问），补写答案另起一段，以「> 补写：」开头。补写之外不许编内容。
5. 文末写来源索引，每行格式：[n] note_id · 标题。素材里出现的每个 note_id 都必须出现在这里。

硬规则：
- 把 note_id 原样抄进来源索引，不许改写、截断、省略。漏一个整篇作废。
- 数字、模型名、版本号、结论必须能在素材里找到出处；找不到就写定性描述，不要编。
- 素材里互相矛盾的说法并列写，各挂各的来源，不强行统一。
- 不要写 [[ ]] 双链。
- 风格平实：短句，不排比，不用破折号造金句，不写「首先/其次/综上所述」，不解释自己在写什么。
- 输出 Markdown，从 "# 主题名" 开始，到来源索引结束。不要输出 JSON、不要加代码围栏。"""


def _clean(text: str) -> str:
    """去掉模型爱加的代码围栏；正文从 # 开始，前面的客套话一并丢掉。"""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    i = text.find("\n# ")
    if i > 0:
        text = text[i + 1:]
    return text.strip()


def topic_payload(packs: list[Path], topic: str, note_ids: list[str],
                  retry_missing: list[str] | None = None) -> str:
    """把主题的所有分片拼成一次调用的 user 输入。

    分片之间明确标出序号，让模型知道这是同一主题的连续素材，不是各写各的。
    """
    parts = [f"主题：{topic}", f"本次要汇总 {len(note_ids)} 条素材。"]
    for i, p in enumerate(packs, 1):
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        parts.append(f"===== 素材分片 {i}/{len(packs)} =====\n{text}")
    if retry_missing:
        parts.append(
            "上一次输出的来源索引漏了这些 note_id：" + " ".join(retry_missing)
            + "\n这次必须把它们原样写进来源索引，一个都不能少。"
        )
    return "\n\n".join(parts)


def compose_topic(
    packs: list[Path],
    topic: str,
    note_ids: list[str],
    cfg: classifier.LLMConfig,
    draft_path: Path,
    chat_fn=None,
    log=None,
) -> dict:
    """写一个主题。返回 {action, reason, retries, calls}。

    action: skipped / written / failed。失败时不写盘，已有草稿也不动。
    """
    say = log or (lambda *a: None)
    calls = 0

    if draft_path.exists():
        body = draft_path.read_text(encoding="utf-8").strip()
        lost = missing_ids(body, note_ids)
        if not lost and "[[" not in body:
            return {"action": "skipped", "reason": "草稿已存在且对账通过", "retries": 0, "calls": 0}

    send = chat_fn or (lambda sys_, user_: llm.chat(cfg, sys_, user_))
    text, retries = "", 0
    for attempt in range(2):
        calls += 1
        retry = missing_ids(text, note_ids) if text else []
        text = _clean(send(SYSTEM_PROMPT, topic_payload(packs, topic, note_ids, retry)))
        lost = missing_ids(text, note_ids)
        if not lost and "[[" not in text:
            break
        retries = attempt + 1
        if attempt == 0:
            say(f"对账不过（漏 {len(lost)} 条 id／双链），重试一次")

    lost = missing_ids(text, note_ids)
    if lost:
        return {
            "action": "failed",
            "reason": f"漏 {len(lost)} 条 note_id：{', '.join(lost[:3])}…",
            "retries": retries,
            "calls": calls,
        }
    if "[[" in text:
        return {"action": "failed", "reason": "正文含 [[ ]] 双链", "retries": retries, "calls": calls}

    draft_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = draft_path.with_suffix(".md.tmp")
    tmp.write_text(text + "\n", encoding="utf-8")
    os.replace(tmp, draft_path)
    return {"action": "written", "reason": f"{len(text)} 字符", "retries": retries,
            "calls": calls}


def build_drafts(
    plan_path: Path,
    packs_dir: Path,
    drafts_dir: Path,
    cfg: classifier.LLMConfig,
    only: str | None = None,
    chat_fn=None,
    log=None,
) -> dict:
    """按计划写全部主题的草稿。单个主题失败不影响其余。"""
    say = log or (lambda *a: None)
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    topic_ids = topics_of(plan)

    groups: dict[tuple[str, str], list[Path]] = {}
    for cat, topic in topic_ids:
        key = f"{cat}/{topic}"
        if only and only != key:
            continue
        names = [p["pack"] for p in plan["packs"]
                 if p["category"] == cat and p["topic"] == topic]
        groups[(cat, topic)] = [Path(packs_dir) / n for n in names]

    out: dict[str, int] = {}
    failures: list[tuple[str, str]] = []
    for (cat, topic), packs in sorted(groups.items()):
        key = f"{cat}/{topic}"
        ids = topic_ids[(cat, topic)]
        say(f"写稿 {key}（{len(ids)} 条 / {len(packs)} 片）")
        try:
            res = compose_topic(
                packs, topic, ids, cfg,
                Path(drafts_dir) / cat / f"{slug(topic)}.md",
                chat_fn=chat_fn, log=say,
            )
        except ComposeError as e:
            res = {"action": "failed", "reason": str(e), "retries": 0, "calls": 0}
        out[res["action"]] = out.get(res["action"], 0) + 1
        if res["action"] == "failed":
            failures.append((key, res["reason"]))
            say(f"失败：{res['reason']}")
        else:
            say(f"{res['action']}：{res['reason']}")

    return {"counts": out, "failures": failures, "topics": len(groups)}
