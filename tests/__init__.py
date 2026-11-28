"""测试包。

运行： python3 -m unittest discover -s tests -t .
"""

import tempfile
from pathlib import Path

# 系统的 /tmp、/var/tmp 在某些环境里会被锁掉（沙箱、安全策略），此时
# tempfile 探测不到可用目录、TemporaryDirectory() 直接抛 FileNotFoundError，
# 表现为整个测试套件在 setUp 阶段成片 error——看起来像代码坏了，其实是环境。
# 把测试用的临时目录钉在项目内，跟生产代码的行为解耦。
_TMP = Path(__file__).resolve().parent.parent / ".test-tmp"
_TMP.mkdir(parents=True, exist_ok=True)
tempfile.tempdir = str(_TMP)
