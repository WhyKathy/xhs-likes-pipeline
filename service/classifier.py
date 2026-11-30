"""LLM 分类建议。

两条硬约束（PRD §8.6 / §6.4）：
  1. 只出建议，绝不写 human_* 字段
  2. 拿不准时允许返回空分类 + confidence=low，禁止为填满字段强行选类

没有配置 LLM 时不报错、不假装成功：返回空分类 + low，并且在 system_suggest_model 里
写明 "unconfigured"。这比默认给个"其他"更有用——"其他"会被人当成真实建议去复核。
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"

SYSTEM_PROMPT = """你在为一个个人的知识素材库做初步归类。

素材来自小红书点赞的笔记，内容包括技术文章、面试经验、工程踩坑、游戏攻略、生活分享等。

规则：
1. 只输出 JSON，不要任何解释文字，格式：{"category": "分类名", "confidence": "high|medium|low"}
2. category 是你自己拟的中文短标签（2–8 字），例如 "AI Agent"、"FDE工程经验"、"金铲铲阵容"、"日常分享"。
3. 判断依据不足、内容太杂、或只是无信息量的碎片时，category 必须返回空字符串 ""，confidence 返回 "low"。
   宁可返回空，也不要为了有输出而勉强选一个类别——空值会被人复核，错分类会被人误信。
4. 不要输出枚举之外的额外字段。"""


class LLMConfig:
    """两种模式：api（自配兼容端点 + key）/ chatgpt（官方会员 OAuth）。"""

    def __init__(self, base_url: str = "", api_key: str = "", model: str = "",
                 mode: str = "chatgpt", state_dir: Path | None = None):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.mode = mode if mode in ("api", "chatgpt") else "chatgpt"
        self.state_dir = Path(state_dir) if state_dir else None
        self.model = model or ("" if self.mode == "chatgpt" else DEFAULT_MODEL)

    @property
    def configured(self) -> bool:
        if self.mode == "chatgpt":
            from . import siwc
            return bool(self.state_dir and siwc.status(self.state_dir)["logged_in"])
        return bool(self.api_key and self.base_url)


def load_config(state_dir: Path) -> LLMConfig:
    """优先级：环境变量 > data/state/config.json。

    环境变量优先是为了让 CI / 一次性试跑不必动配置文件。
    """
    cfg = {}
    p = Path(state_dir) / "config.json"
    if p.exists():
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            cfg = {}

    llm = cfg.get("llm") or {}
    return LLMConfig(
        base_url=os.environ.get("PIPE_LLM_BASE_URL") or llm.get("base_url") or "",
        api_key=os.environ.get("PIPE_LLM_API_KEY") or llm.get("api_key") or "",
        model=os.environ.get("PIPE_LLM_MODEL") or llm.get("model") or "",
        mode=os.environ.get("PIPE_LLM_MODE") or llm.get("mode") or "chatgpt",
        state_dir=Path(state_dir),
    )


def build_input(title: str, desc: str, tags: list[str], ocr_text: str, note_type: str) -> str:
    """拼分类输入。截断是有意的：长正文后段信息密度低，全塞进去只是烧 token。"""
    parts = [f"标题：{title or '（无）'}"]
    if tags:
        parts.append("话题：" + " ".join("#" + t for t in tags[:10]))
    if desc:
        parts.append("正文：\n" + desc[:2500])
    if ocr_text:
        parts.append(f"图片文字（{note_type}）：\n" + ocr_text[:2000])
    if note_type == "video":
        parts.append("注意：这是视频笔记，正文是作者写的视频文案。")
    return "\n\n".join(parts)


def _extract_json(text: str) -> dict:
    """从模型输出里抓 JSON。不假设模型严格听话。"""
    text = (text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}


def suggest(cfg: LLMConfig, payload: str, timeout: float = 45.0) -> tuple[str, str, str]:
    """返回 (category, confidence, model_note)。

    任何失败都不抛异常：分类是增强项，不该让一次 500 把整条采集判成失败。
    """
    if not cfg.configured:
        return "", "low", "unconfigured"

    body = json.dumps(
        {
            "model": cfg.model,
            "temperature": 0.0,  # 分类要可复现，不要创意
            "max_tokens": 120,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": payload},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        cfg.base_url + "/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg.api_key}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return "", "low", f"{cfg.model}:HTTP{e.code}"
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return "", "low", f"{cfg.model}:error"

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return "", "low", f"{cfg.model}:badshape"

    obj = _extract_json(content)
    cat = obj.get("category")
    conf = obj.get("confidence")

    cat = (cat or "").strip() if isinstance(cat, str) else ""
    conf = (conf or "").strip().lower() if isinstance(conf, str) else ""

    # 模型偶尔会返回 "其他"/"未分类" 这类伪分类，当作空处理
    if cat in ("其他", "未分类", "unknown", "other", "无"):
        cat = ""

    if conf not in ("high", "medium", "low"):
        conf = "low"
    if not cat:
        conf = "low"  # 无分类不可能有高置信，强制对齐

    return cat[:20], conf, cfg.model
