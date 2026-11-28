"""OCR 适配层。

PaddleOCR 是可选依赖：装不上（缺 paddle、缺模型、M 系列 CPU 编译问题）时整条链路仍然要跑通，
只是不生成 ocr_text.md、source_status 记为 partial。把 OCR 写成一装不上就崩，
会让一个"采集工具"变成"OCR 环境配置练习"。
"""

from __future__ import annotations

import threading
from pathlib import Path

_lock = threading.Lock()
_engine = None
_init_error: str | None = None
_initialized = False


def available() -> bool:
    """是否装得上 PaddleOCR。只 import，不加载模型（加载要几秒到几十秒）。"""
    try:
        import paddleocr  # noqa: F401
    except Exception:
        return False
    return True


def status() -> tuple[bool, str]:
    """返回 (可用, 说明)。用于启动日志和 meta 里的 pipeline_version 备注。"""
    if not available():
        return False, "未安装 paddleocr（pip install -r requirements-ocr.txt）"
    if _init_error:
        return False, f"PaddleOCR 初始化失败: {_init_error}"
    return True, "ok"


def _get_engine():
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


def run(paths: list[Path]) -> tuple[list[tuple[str, str]], str]:
    """对一批图片做 OCR。

    返回 ([(文件名, 文本)], 说明)。说明非空表示整体没跑成（缺依赖/初始化失败），
    此时调用方应把状态记为 partial 而不是 ok。
    """
    ok, why = status()
    if not ok:
        return [], why

    engine = _get_engine()
    if engine is None:
        return [], f"PaddleOCR 初始化失败: {_init_error}"

    out: list[tuple[str, str]] = []
    errors: list[str] = []
    for p in paths:
        p = Path(p)
        try:
            res = engine.ocr(str(p), cls=True)
            text = _lines_of(res)
            out.append((p.name, text))
        except Exception as e:  # 单张失败不影响其它张
            errors.append(f"{p.name}: {str(e)[:80]}")
            out.append((p.name, ""))

    note = "" if not errors else "部分图片 OCR 失败: " + "; ".join(errors[:3])
    return out, note
