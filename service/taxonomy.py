"""Load the shared vocabulary for note categories and topics."""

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
    """Return a category's fallback topic or an empty string."""
    for c in categories(state_dir):
        if c["name"] == category:
            return c.get("default") or (c["topics"][0] if c["topics"] else "")
    return ""


def category_of(topic: str, state_dir: Path | None = None) -> str:
    """Return the category of a known topic or an empty string."""
    t = (topic or "").strip()
    if not t:
        return ""
    for c in categories(state_dir):
        if t in c["topics"]:
            return c["name"]
    return ""


def prompt_block(state_dir: Path | None = None) -> str:
    """Format groups and their allowed topics for the model."""
    return "\n".join(f"{c['name']}：{'、'.join(c['topics'])}" for c in categories(state_dir))
