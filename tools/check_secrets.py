#!/usr/bin/env python3
"""Scan source files for credential values before commit."""

from __future__ import annotations

import re
import sys
from pathlib import Path

# Require realistic credential lengths so placeholders do not match.
RULES = (
    (re.compile(r"\ba1=[0-9a-f]{16,}"), "a1 cookie 值"),
    (re.compile(r"\bweb_session=[0-9a-f]{16,}"), "web_session cookie 值"),
    (re.compile(r"\bxsec_token=[A-Za-z0-9_\-%]{32,}"), "xsec_token 实值"),
    (re.compile(r"\bsessionid=[A-Za-z0-9%]{20,}"), "sessionid 值"),
    (re.compile(r"(?i)\bcookie:\s*\S{40,}"), "Cookie 请求头"),
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"), "私钥"),
)

# Fixture files contain credential-like sample values.
SKIP_DIRS = ("tests/fixtures/",)


def scan(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []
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
