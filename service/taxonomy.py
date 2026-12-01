"""内容词表：大类与主题的唯一来源。

一个主题只属于一个大类，所以「选中主题」就等于「定下大类」——采集期判一次，
下游查表即可，不需要第二次判断，也就不可能出现主题与大类各说各话。

本地 `data/derived/taxonomy.json` 存在时覆盖仓库模板，改词不必动代码。
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "templates" / "taxonomy.json"

_cache: dict[str, dict] = {}


def _resolve(state_dir: Path | None) -> Path:
    if state_dir is not None:
        local = Path(state_dir).parent / "derived" / "taxonomy.json"
        if local.exists():
            return local
    return TEMPLATE


def load(state_dir: Path | None = None) -> dict:
    p = _resolve(state_dir)
    if str(p) not in _cache:
        _cache[str(p)] = json.loads(p.read_text(encoding="utf-8"))
    return _cache[str(p)]


def categories(state_dir: Path | None = None) -> list[dict]:
    return load(state_dir)["categories"]


def names(state_dir: Path | None = None) -> list[str]:
    return [c["name"] for c in categories(state_dir)]


def topics_of(category: str, state_dir: Path | None = None) -> list[str]:
    for c in categories(state_dir):
        if c["name"] == category:
            return list(c["topics"])
    return []


def default_of(category: str, state_dir: Path | None = None) -> str:
    """该大类没主题可用时的落点。类目不存在返回空串。"""
    for c in categories(state_dir):
        if c["name"] == category:
            return c.get("default") or (c["topics"][0] if c["topics"] else "")
    return ""


def category_of(topic: str, state_dir: Path | None = None) -> str:
    """主题 → 大类。不在词表里返回空串，调用方据此判无效。"""
    t = (topic or "").strip()
    if not t:
        return ""
    for c in categories(state_dir):
        if t in c["topics"]:
            return c["name"]
    return ""


def prompt_block(state_dir: Path | None = None) -> str:
    """喂给模型的清单。每行「大类：主题、主题…」，模型只需挑冒号后的一个词。"""
    return "\n".join(f"{c['name']}：{'、'.join(c['topics'])}" for c in categories(state_dir))
