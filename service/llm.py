"""Dispatch model requests to the configured provider."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import TYPE_CHECKING

from . import siwc

if TYPE_CHECKING:
    from .classifier import LLMConfig


class LLMError(RuntimeError):
    """Invalid model configuration or a failed request."""


def chat(
    cfg: "LLMConfig",
    system: str,
    user: str,
    temperature: float = 0.0,
    max_tokens: int = 8192,
    timeout: float = 180.0,
) -> str:
    """Send one model request and return the response text."""
    if not cfg.configured:
        if cfg.mode == "chatgpt":
            raise LLMError("chatgpt 模式还没登录：先跑 python3 -m service llm login")
        raise LLMError(
            "需要 LLM 但没有配置。设置 PIPE_LLM_BASE_URL / PIPE_LLM_API_KEY "
            "（或写进 data/state/config.json 的 llm 段）"
        )

    if cfg.mode == "chatgpt":
        try:
            return siwc.chat(system, user, cfg.model, cfg.state_dir, timeout=timeout)
        except siwc.SIWCError as e:
            raise LLMError(str(e)) from None

    body = json.dumps(
        {
            "model": cfg.model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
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
        raise LLMError(f"LLM 返回 HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
        raise LLMError(f"LLM 调用失败：{type(e).__name__}") from None

    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise LLMError("LLM 返回结构不符合预期（缺 choices[0].message.content）") from None
