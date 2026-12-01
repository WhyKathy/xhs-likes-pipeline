"""运行配置：路径、端口、配对 token。

端口段用 27180–27185（Social-favboard 用 27123–27128，避开它的段，
这样两个工具同时开着也不会互相抢端口）。
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import tempfile
from pathlib import Path

from . import store

APP_ID = "xhs-likes-pipeline"
PORT_RANGE = range(27180, 27186)
MAX_BATCH_ITEMS = 300


class Config:
    def __init__(self, data_dir: Path | None = None):
        env = os.environ.get("PIPE_DATA_DIR")
        project_root = Path(__file__).resolve().parents[1]
        self.data_dir = Path(data_dir).resolve() if data_dir else (project_root / (env or "data")).resolve()
        # 只有无参 Config（生产进程）才托管全局 tempdir。显式传了目录的调用方
        # 自己负责——否则每 new 一个 Config 就把 tempfile.tempdir 改到自己的
        # data/tmp，测试的 mkdtemp 层层嵌套，路径涨到千字符后 sqlite 报
        # "unable to open database file"。
        self._pin_tempdir = data_dir is None and not env
        self.raw_dir = self.data_dir / "raw"
        self.state_dir = self.data_dir / "state"
        self.queue_db = self.state_dir / "queue.sqlite"
        self.library_db = self.state_dir / "library.sqlite"
        self.runtime_file = self.state_dir / "runtime.json"
        self.token = ""

    def ensure(self) -> "Config":
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # 本机 /tmp、/var/tmp 有时不可用（沙箱、安全策略、磁盘清理）。tempfile
        # 探测不到可用目录时会退到**当前工作目录**建 8 字符随机名文件，
        # 于是项目根会莫名多出一堆垃圾——实测一次性出现过 83 个。
        # 把临时目录钉在 data/tmp，不给它回退到 cwd 的机会。
        if self._pin_tempdir:
            tmp = self.data_dir / "tmp"
            tmp.mkdir(parents=True, exist_ok=True)
            tempfile.tempdir = str(tmp)
        return self


def _write_runtime(cfg: Config, port: int | None) -> None:
    """runtime.json 只有三个字段，读写都从这里走。"""
    data = {"app": APP_ID, "token": cfg.token, "port": port}
    store.atomic_write_text(
        cfg.runtime_file, json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    )


def load_or_create_token(cfg: Config) -> str:
    """配对 token 落盘在 data/state/runtime.json。

    为什么要 token：本机端口对任何本地进程可见。不校验等于给所有本机程序
    开了一个"往你的私有素材库写东西"的入口。
    """
    cfg.ensure()
    if cfg.runtime_file.exists():
        try:
            data = json.loads(cfg.runtime_file.read_text(encoding="utf-8"))
            tok = data.get("token")
            if isinstance(tok, str) and len(tok) >= 16:
                cfg.token = tok
                return tok
        except (json.JSONDecodeError, OSError):
            pass

    cfg.token = secrets.token_urlsafe(24)
    _write_runtime(cfg, None)
    return cfg.token


def save_port(cfg: Config, port: int) -> None:
    """端口确定后写回 runtime.json。

    token 正常已由 load_or_create_token 落盘；这里兜底一次，避免把空 token
    写进文件——那会让采集端配对失败，还会在下次启动时静默换掉旧 token。
    """
    if not cfg.token:
        load_or_create_token(cfg)
    _write_runtime(cfg, port)


def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def pick_port(host: str = "127.0.0.1", preferred: int | None = None) -> int:
    """在端口段里挑一个空闲端口。显式指定优先，其次按段顺序。

    只绑 127.0.0.1，不绑 0.0.0.0 —— 这是本地服务，没有理由让局域网能访问。
    """
    if preferred:
        if _port_free(host, preferred):
            return preferred
        raise RuntimeError(f"端口 {preferred} 被占用")
    for p in PORT_RANGE:
        if _port_free(host, p):
            return p
    raise RuntimeError(f"{PORT_RANGE.start}–{PORT_RANGE.stop - 1} 端口段全部被占用")
