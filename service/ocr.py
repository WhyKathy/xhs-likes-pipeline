"""Select an optional OCR backend and normalize its outputs."""

from __future__ import annotations

import importlib
import threading
from pathlib import Path

_lock = threading.Lock()
_engine = None
_init_error: str | None = None
_initialized = False

_VISION_LANGS = ["zh-Hans", "en-US"]


def _installed(module: str) -> bool:
    try:
        importlib.import_module(module)
    except Exception:
        return False
    return True


def _vision_available() -> bool:
    return _installed("ocrmac")


def _paddle_available() -> bool:
    return _installed("paddleocr")


def backend() -> str:
    """Return the backend identifier stored in note metadata."""
    if _vision_available():
        return "vision"
    if _paddle_available():
        return "paddle"
    return "none"


def status() -> tuple[bool, str]:
    """Report OCR availability and a display message."""
    if _vision_available():
        return True, "macOS Vision (ocrmac)"
    if _paddle_available():
        if _init_error:
            return False, f"PaddleOCR 初始化失败: {_init_error}"
        return True, "PaddleOCR"
    return False, "未安装 OCR 后端（pip install ocrmac 即可，macOS 原生、无需模型）"


def _run_each(paths: list[Path], recognize) -> tuple[list[tuple[str, str]], str]:
    """Keep result positions aligned with input images even when one image fails."""
    out: list[tuple[str, str]] = []
    errors: list[str] = []
    for p in paths:
        p = Path(p)
        try:
            out.append((p.name, recognize(p)))
        except Exception as e:
            errors.append(f"{p.name}: {str(e)[:80]}")
            out.append((p.name, ""))
    note = "" if not errors else "部分图片 OCR 失败: " + "; ".join(errors[:3])
    return out, note


def _run_vision(paths: list[Path]) -> tuple[list[tuple[str, str]], str]:
    from ocrmac import ocrmac

    def recognize(p: Path) -> str:
        # Keep Vision reading order, including in multi-column images.
        res = ocrmac.OCR(str(p), language_preference=_VISION_LANGS).recognize()
        return "\n".join(t.strip() for t, _conf, _box in res if t and t.strip())

    return _run_each(paths, recognize)


def _get_paddle():
    global _engine, _init_error, _initialized
    with _lock:
        if _initialized:
            return _engine
        _initialized = True
        try:
            from paddleocr import PaddleOCR

            _engine = PaddleOCR(use_angle_cls=True, lang="ch", show_log=False)
            return _engine
        except Exception as e:
            _init_error = str(e)[:200]
            _engine = None
            return None


def _lines_of(result) -> str:
    """Flatten the supported PaddleOCR result formats into text lines."""
    texts: list[str] = []

    def walk(node):
        if node is None:
            return
        if isinstance(node, str):
            texts.append(node)
            return
        if isinstance(node, (list, tuple)):
            # PaddleOCR detection item: [coordinates, (text, score)].
            if (
                len(node) == 2
                and isinstance(node[1], (list, tuple))
                and len(node[1]) == 2
                and isinstance(node[1][0], str)
            ):
                texts.append(node[1][0])
                return
            for c in node:
                walk(c)
            return
        if isinstance(node, dict):
            for k in ("rec_texts", "text", "transcription", "rec_text"):
                v = node.get(k)
                if isinstance(v, list):
                    texts.extend(str(x) for x in v)
                    return
                if isinstance(v, str):
                    texts.append(v)
                    return
            for v in node.values():
                if isinstance(v, (list, dict)):
                    walk(v)

    walk(result)
    seen, out = set(), []
    for t in texts:
        t = t.strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return "\n".join(out)


def _run_paddle(paths: list[Path]) -> tuple[list[tuple[str, str]], str]:
    engine = _get_paddle()
    if engine is None:
        return [], f"PaddleOCR 初始化失败: {_init_error}"
    return _run_each(paths, lambda p: _lines_of(engine.ocr(str(p), cls=True)))


def run(paths: list[Path]) -> tuple[list[tuple[str, str]], str]:
    """Recognize text in a list of images."""
    ok, why = status()
    if not ok:
        return [], why

    if _vision_available():
        return _run_vision(paths)
    return _run_paddle(paths)
