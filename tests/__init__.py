"""测试包。

运行： python3 -m unittest discover -s tests -t .
"""

import os
import tempfile
from pathlib import Path

# 测试进程里把两条节奏通道关掉。`pacing` 的 wait() 是真 time.sleep：图片通道
# 25 张/分 = 每张 2.4s，一篇 3 图的流程测试光等待就 5s，几十个用例叠起来是
# 几分钟的纯睡；再叠加 worker 软失败路径里的 slowdown(1.5/2.0)，间隔会翻到
# 十几秒。这不产生任何断言价值，只让整套测试看起来像卡死。
#
# 这里在导入 service 之前生效：pacing 的 DOC/IMG 是模块级单例，构造时读环境。
# 只影响测试进程，生产默认值不变。要验证限速本身请用 tests/test_pacing.py，
# 那边自己构造 Pacer + FakeClock，不受这些开关影响。
for _k in (
    "XHS_NOTES_PER_MIN",
    "XHS_MIN_GAP",
    "XHS_IMAGES_PER_MIN",
    "XHS_MIN_IMG_GAP",
    "XHS_PAUSE_EVERY",
    "XHS_SESSION_MINUTES",
):
    os.environ[_k] = "0"

# 系统的 /tmp、/var/tmp 在某些环境里会被锁掉（沙箱、安全策略），此时
# tempfile 探测不到可用目录、TemporaryDirectory() 直接抛 FileNotFoundError，
# 表现为整个测试套件在 setUp 阶段成片 error——看起来像代码坏了，其实是环境。
# 把测试用的临时目录钉在项目内，跟生产代码的行为解耦。
#
# 职责边界：本文件只负责**测试进程**的 tempfile 落点；生产进程的落点由
# Config.ensure() 负责，且只在「无参 Config + 未设 PIPE_DATA_DIR」时托管。
# 两边都不碰对方的目录：单文件直跑 test_*.py 时本文件未必被导入，因此
# 各测试仍显式传 dir 给 mkdtemp，不依赖这里设的全局 tempdir。
_TMP = Path(__file__).resolve().parent.parent / ".test-tmp"
_TMP.mkdir(parents=True, exist_ok=True)
tempfile.tempdir = str(_TMP)


def tmpdir() -> str:
    """测试统一入口：显式落在 .test-tmp，不依赖全局 tempdir 是否被覆盖。

    直接跑单个 test_*.py 时 tests/__init__.py 未必导入；Config().ensure()
    在测试进程里也可能把全局 tempdir 改到 data/tmp。显式 dir 让两种情况下
    临时文件都留在项目内的固定位置，不会回退到 cwd 产生 8 字符垃圾文件。
    """
    return tempfile.mkdtemp(dir=str(_TMP))
