"""Configure isolated data, pacing, and I/O for the offline test suite."""

import os
import socket
import tempfile
import webbrowser
from pathlib import Path


# Tests use loopback HTTP for the local API and fixtures for platform services.
_connect = socket.socket.connect


def _connect_loopback(sock, address):
    if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError("Tests must mock non-loopback network requests")
    return _connect(sock, address)


def _no_browser(*args, **kwargs):
    raise AssertionError("Tests must mock opening an external browser")


socket.socket.connect = _connect_loopback
webbrowser.open = _no_browser

# Pacing tests use their own fake clock.
for _k in (
    "XHS_NOTES_PER_MIN",
    "XHS_MIN_GAP",
    "XHS_IMAGES_PER_MIN",
    "XHS_MIN_IMG_GAP",
    "XHS_PAUSE_EVERY",
    "XHS_SESSION_MINUTES",
):
    os.environ[_k] = "0"

_TMP = Path(__file__).resolve().parent.parent / ".test-tmp"
_TMP.mkdir(parents=True, exist_ok=True)
tempfile.tempdir = str(_TMP)


def tmpdir() -> str:
    return tempfile.mkdtemp(dir=str(_TMP))
