"""Resolve data paths and manage local HTTP pairing."""

from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import tempfile
from pathlib import Path

from . import store

APP_ID = "xhs-likes-pipeline"
LOOPBACK = "127.0.0.1"
PORT_RANGE = range(27180, 27186)
MAX_BATCH_ITEMS = 300


class Config:
    def __init__(self, data_dir: Path | None = None):
        env = os.environ.get("PIPE_DATA_DIR")
        project_root = Path(__file__).resolve().parents[1]
        if getattr(sys, "frozen", False):
            if sys.platform == "darwin":
                default_data = Path.home() / "Library" / "Application Support" / APP_ID
            elif sys.platform == "win32":
                default_data = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_ID
            else:
                default_data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / APP_ID
            base = Path.cwd()
        else:
            default_data = project_root / "data"
            base = project_root
        self.data_dir = Path(data_dir or (base / env if env else default_data)).resolve()
        # Explicit data directories own their temporary paths.
        self._pin_tempdir = data_dir is None and not env
        self.browser_profile = self.data_dir / "browser-profile"
        self.raw_dir = self.data_dir / "raw"
        self.state_dir = self.data_dir / "state"
        self.queue_db = self.state_dir / "queue.sqlite"
        self.library_db = self.state_dir / "library.sqlite"
        self.runtime_file = self.state_dir / "runtime.json"
        self.token = ""

    def ensure(self) -> "Config":
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Prevent tempfile from falling back to the current directory.
        if self._pin_tempdir:
            tmp = self.data_dir / "tmp"
            tmp.mkdir(parents=True, exist_ok=True)
            tempfile.tempdir = str(tmp)
        return self


def _write_runtime(cfg: Config, port: int | None) -> None:
    """Publish the service address and pairing token atomically."""
    data = {"app": APP_ID, "token": cfg.token, "port": port}
    store.atomic_write_text(
        cfg.runtime_file, json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    )


def load_or_create_token(cfg: Config) -> str:
    """Reuse the local pairing token when a valid one exists."""
    cfg.ensure()
    if cfg.runtime_file.exists():
        try:
            data = json.loads(cfg.runtime_file.read_text(encoding="utf-8"))
            tok = data.get("token") if isinstance(data, dict) else None
            if isinstance(tok, str) and len(tok) >= 16:
                cfg.token = tok
                return tok
        except (json.JSONDecodeError, OSError):
            pass

    cfg.token = secrets.token_urlsafe(24)
    _write_runtime(cfg, None)
    return cfg.token


def save_port(cfg: Config, port: int) -> None:
    """Publish the bound port after the service has started listening."""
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


def pick_port(host: str = LOOPBACK, preferred: int | None = None) -> int:
    """Choose the preferred free port or the first available port in the default range."""
    if preferred:
        if _port_free(host, preferred):
            return preferred
        raise RuntimeError(f"端口 {preferred} 被占用")
    for p in PORT_RANGE:
        if _port_free(host, p):
            return p
    raise RuntimeError(f"{PORT_RANGE.start}–{PORT_RANGE.stop - 1} 端口段全部被占用")
