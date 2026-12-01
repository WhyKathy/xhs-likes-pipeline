"""LLM 调用：全项目唯一发请求的地方。

两种模式，调用方不必知道区别：
- **api**：自配兼容 OpenAI 的端点 + key
- **chatgpt**：官方会员 OAuth，走 `siwc`（见 service/siwc.py）

为什么单列一个模块：原先分类与写稿各持一份客户端，一次「补 chatgpt 支持」只改了
写稿那份。分类那份在 chatgpt 模式下把请求发往空 base_url——`Request` 构造时
URL 没有 scheme，直接抛 ValueError——而它的 docstring 还写着「任何失败都不抛
异常」。两条路径各自演化是这类 bug 的固定来源，所以发请求只留一处。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import TYPE_CHECKING

from . import siwc

if TYPE_CHECKING:
    from .classifier import LLMConfig


class LLMError(RuntimeError):
    """配置缺失或调用失败，调用方据此决定退出码。"""


def chat(
    cfg: "LLMConfig",
    system: str,
    user: str,
    temperature: float = 0.0,
    max_tokens: int = 8192,
    timeout: float = 180.0,
) -> str:
    """调一次 chat/completions，返回 content 文本。

    失败一律抛 LLMError，异常文本里不带 key。大素材 + 长输出，默认超时给得宽松；
    分类这种短输出自己传小 timeout 与 max_tokens。
    """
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
