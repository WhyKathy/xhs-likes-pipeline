#!/usr/bin/env python3
"""提交前闸门（内容）：扫出真正的凭证值。

路径闸门挡的是"文件放错地方"，挡不住"cookie 被贴进 README 的示例里"。
这条规则只认**长到不可能是占位符**的值，避免把 `xsec_token=<token>` 这类
文档示例误判成泄漏。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# 每条都要求足够长的真实值形态；示例里的 `<token>`、`...`、`A B` 不会命中。
RULES = (
    (re.compile(r"\ba1=[0-9a-f]{16,}"), "a1 cookie 值"),
    (re.compile(r"\bweb_session=[0-9a-f]{16,}"), "web_session cookie 值"),
    (re.compile(r"\bxsec_token=[A-Za-z0-9_\-%]{32,}"), "xsec_token 实值"),
    (re.compile(r"\bsessionid=[A-Za-z0-9%]{20,}"), "sessionid 值"),
    (re.compile(r"(?i)\bcookie:\s*\S{40,}"), "Cookie 请求头"),
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"), "私钥"),
)

# 这些目录里的内容天然是"看起来像凭证"的样本。
SKIP_DIRS = ("tests/fixtures/",)


def scan(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []  # 二进制或读不了：路径闸门负责，不在这里报
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        for rx, what in RULES:
            if rx.search(line):
                hits.append(f"{path}:{i}  {what}")
                break
    return hits


def main(argv: list[str]) -> int:
    files = [Path(a) for a in argv if Path(a).is_file()]
    hits: list[str] = []
    for f in files:
        if any(str(f).replace("\\", "/").startswith(d) for d in SKIP_DIRS):
            continue
        hits.extend(scan(f))

    if hits:
        print("\n[pre-commit] 拒绝提交：疑似凭证明文\n", file=sys.stderr)
        for h in hits:
            print(f"  - {h}", file=sys.stderr)
        print(
            "\n换成占位符（如 `<xsec_token>`）再提交。如果这是测试样本，"
            "放到 tests/fixtures/ 下。\n",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
