"""OCR 适配层。

两个后端，按可用性自动选：

- **macOS Vision**（`ocrmac`）：系统自带引擎，不用下载模型，Apple Silicon 原生，
  中文识别质量好。默认首选。
- **PaddleOCR**：跨平台兜底。依赖重、首次要拉模型，在 M 系列上装不上的情况不少。

两个都装不上时整条链路仍然要跑通，只是不生成 ocr_text.md、`pipeline_version`
记 `ocr=none`，不把条目打成 partial——OCR 缺失是环境问题，不是这篇笔记的问题。
把它写成一装不上就崩，会让一个"采集工具"变成"OCR 环境配置练习"。
"""

from __future__ import annotations

import threading
from pathlib import Path

_lock = threading.Lock()
_engine = None
_init_error: str | None = None
_initialized = False

# 中文优先。Vision 的语言标识要写全称，'zh-Hans' 是简体。
_VISION_LANGS = ["zh-Hans", "en-US"]


def _vision_available() -> bool:
    try:
        import ocrmac  # noqa: F401
    except Exception:
        return False
    return True


def _paddle_available() -> bool:
    try:
        import paddleocr  # noqa: F401
    except Exception:
        return False
    return True


def available() -> bool:
    return _vision_available() or _paddle_available()


def backend() -> str:
    """当前实际使用的后端名。写进 pipeline_version，日后能分辨数据出自哪套引擎。"""
    if _vision_available():
        return "vision"
    if _paddle_available():
        return "paddle"
    return "none"


def status() -> tuple[bool, str]:
    """返回 (可用, 说明)。用于启动日志和 meta 里的 pipeline_version 备注。"""
    if _vision_available():
        return True, "macOS Vision (ocrmac)"
    if _paddle_available():
        if _init_error:
            return False, f"PaddleOCR 初始化失败: {_init_error}"
        return True, "PaddleOCR"
    return False, "未安装 OCR 后端（pip install ocrmac 即可，macOS 原生、无需模型）"


def _run_vision(paths: list[Path]) -> tuple[list[tuple[str, str]], str]:
    from ocrmac import ocrmac

    out: list[tuple[str, str]] = []
    errors: list[str] = []
    for p in paths:
        p = Path(p)
        try:
            # Vision 自己按阅读顺序返回，不再按 bbox 的 y 重排——
            # 分栏排版下那样做会把左右两列串成一行。
            res = ocrmac.OCR(str(p), language_preference=_VISION_LANGS).recognize()
            lines = [t.strip() for t, _conf, _box in res if t and t.strip()]
            out.append((p.name, "\n".join(lines)))
        except Exception as e:  # 单张失败不影响其它张
            errors.append(f"{p.name}: {str(e)[:80]}")
            out.append((p.name, ""))
    note = "" if not errors else "部分图片 OCR 失败: " + "; ".join(errors[:3])
    return out, note


def _get_paddle():
    global _engine, _init_error, _initialized
    with _lock:
        if _initialized:
            return _engine
        _initialized = True
        try:
            from paddleocr import PaddleOCR

            # use_angle_cls 打开：小红书截图里有相当比例是倾斜拍摄
            _engine = PaddleOCR(use_angle_cls=True, lang="ch", show_log=False)
            return _engine
        except Exception as e:  # 模型下载失败、依赖冲突等，都只降级不抛
            _init_error = str(e)[:200]
            _engine = None
            return None


def _lines_of(result) -> str:
    """把 PaddleOCR 的返回结构摊平成文本。

    不同版本返回格式不同（2.x 是 [[box, (text, score)], ...] 的嵌套列表，
    3.x 变成 dict/对象），这里全部兼容，只取文本部分。
    """
    texts: list[str] = []

    def walk(node):
        if node is None:
            return
        if isinstance(node, str):
            texts.append(node)
            return
        if isinstance(node, (list, tuple)):
            # [box, (text, score)] 这种二元组：第二项是 (str, float)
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
    # 去重但保序：同一行被多模型重复识别的情况确实存在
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

    out: list[tuple[str, str]] = []
    errors: list[str] = []
    for p in paths:
        p = Path(p)
        try:
            res = engine.ocr(str(p), cls=True)
            out.append((p.name, _lines_of(res)))
        except Exception as e:  # 单张失败不影响其它张
            errors.append(f"{p.name}: {str(e)[:80]}")
            out.append((p.name, ""))

    note = "" if not errors else "部分图片 OCR 失败: " + "; ".join(errors[:3])
    return out, note


def run(paths: list[Path]) -> tuple[list[tuple[str, str]], str]:
    """对一批图片做 OCR。

    返回 ([(文件名, 文本)], 说明)。说明非空表示整体没跑成（缺依赖/初始化失败），
    此时调用方应把状态记为 partial 而不是 ok。
    """
    ok, why = status()
    if not ok:
        return [], why

    if _vision_available():
        return _run_vision(paths)
    return _run_paddle(paths)
