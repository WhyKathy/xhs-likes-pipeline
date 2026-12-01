"""Request classification suggestions from a fixed taxonomy."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import llm, taxonomy

DEFAULT_MODEL = "gpt-4o-mini"

_PROMPT_HEAD = """你在为一个个人的知识素材库归类。

素材是小红书点赞的笔记。下面每行是「大类：该大类下的主题」。你只做一件事：挑一个最贴切的主题。

"""

_PROMPT_TAIL = """

规则：
1. 只输出 JSON，不要任何解释文字：{"topic": "主题名", "confidence": "high|medium|low"}
2. topic 必须与上面某个主题逐字相同，不要改写、不要自己造词、不要拿大类名顶替。
3. 内容太杂或信息量不足时，topic 返回 ""、confidence 返回 "low"。
   宁可返回空，也不要勉强挑一个——空值会被人复核，错分类会被人误信。
4. 不要输出枚举之外的额外字段。"""


def system_prompt(state_dir: Path | None = None) -> str:
    return _PROMPT_HEAD + taxonomy.prompt_block(state_dir) + _PROMPT_TAIL


class LLMConfig:
    """Model configuration for a compatible API or an existing ChatGPT session."""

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
    """Read configuration, with environment variables taking precedence over the file."""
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
    """Build a bounded prompt from note text and OCR output."""
    parts = [f"标题：{title or '（无）'}"]
    if tags:
        parts.append("话题：" + " ".join("#" + t for t in tags[:10]))
    if desc:
        parts.append("正文：\n" + desc[:2500])
    if ocr_text:
        parts.append("图片文字：\n" + ocr_text[:2000])
    if note_type == "video":
        parts.append("注意：这是视频笔记，正文是作者写的视频文案。")
    return "\n\n".join(parts)


def _extract_json(text: str) -> dict:
    """Find the first JSON object in the model response."""
    if not isinstance(text, str):
        return {}
    text = text.strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}


def parse_suggestion(text: str, state_dir: Path | None) -> tuple[str, str]:
    """Map a model response to a vocabulary topic and confidence."""
    obj = _extract_json(text)
    topic = obj.get("topic") or obj.get("category")
    confidence = obj.get("confidence")
    topic = topic.strip() if isinstance(topic, str) else ""
    confidence = confidence.strip().lower() if isinstance(confidence, str) else "low"
    if not taxonomy.category_of(topic, state_dir):
        return "", "low"
    return topic, confidence if confidence in ("high", "medium", "low") else "low"


def suggest(cfg: LLMConfig, payload: str, timeout: float = 45.0) -> tuple[str, str, str]:
    """Return a validated topic, confidence, and model label."""
    if not cfg.configured:
        return "", "low", "unconfigured"

    try:
        content = llm.chat(
            cfg,
            system_prompt(cfg.state_dir),
            payload,
            temperature=0.0,
            max_tokens=60,
            timeout=timeout,
        )
    except llm.LLMError as e:
        return "", "low", f"{cfg.model}:{e}"

    topic, confidence = parse_suggestion(content, cfg.state_dir)
    return topic, confidence, cfg.model
