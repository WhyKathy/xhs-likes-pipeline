"""图片 403 降级测试（#3）。

裸连接 403 时切浏览器通道，而不是在封锁窗口里退避重试。构造 403 用 mock，
不真的访问站点、不真的开浏览器。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import tmpdir  # noqa: E402
from service import downloader  # noqa: E402


def fake_bytes(url: str) -> tuple[bytes, str]:
    return b"\xff\xd8\xff\xe0browserjpeg", "image/jpeg"


class TestBrowserFallback(unittest.TestCase):
    def setUp(self):
        self.dest = Path(tmpdir()) / "images"
        self.channels: list[str] = []

    def _run(self, fallback=fake_bytes):
        return downloader.download_all(
            ["https://cdn.example/a", "https://cdn.example/b"],
            self.dest,
            retries=2,
            fallback=fallback,
            channel_sink=self.channels,
        )

    def test_direct_success_does_not_call_fallback(self):
        def ok(url, dest_dir, index, timeout=30.0):
            p = Path(dest_dir) / f"{index:02d}.jpg"
            p.write_bytes(b"\xff\xd8direct")
            return p, 8

        with mock.patch.object(downloader, "download", side_effect=ok) as dl:
            ok_list, bad_list = self._run()
        self.assertEqual(len(ok_list), 2)
        self.assertEqual(bad_list, [])
        self.assertEqual(self.channels, ["direct", "direct"])

    def test_403_switches_to_browser(self):
        def forbidden(url, dest_dir, index, timeout=30.0):
            raise downloader.DownloadError("HTTP 403")

        with mock.patch.object(downloader, "download", side_effect=forbidden), \
             mock.patch.object(downloader.time, "sleep"):
            ok_list, bad_list = self._run()
        self.assertEqual(len(ok_list), 2)
        self.assertEqual(bad_list, [])
        self.assertEqual(self.channels, ["browser", "browser"])
        for _, path, _ in ok_list:
            self.assertIn(b"browserjpeg", path.read_bytes())

    def test_non_403_keeps_retrying_without_fallback(self):
        def flaky(url, dest_dir, index, timeout=30.0):
            raise downloader.DownloadError("超时")

        fb = mock.Mock(side_effect=fake_bytes)
        with mock.patch.object(downloader, "download", side_effect=flaky), \
             mock.patch.object(downloader.time, "sleep"):
            ok_list, bad_list = self._run(fallback=fb)
        self.assertEqual(ok_list, [])
        self.assertEqual(len(bad_list), 2)
        fb.assert_not_called()
        self.assertEqual(self.channels, ["none", "none"])

    def test_browser_failure_still_bad(self):
        def forbidden(url, dest_dir, index, timeout=30.0):
            raise downloader.DownloadError("HTTP 403")

        def broken(url):
            raise RuntimeError("页面未登录")

        with mock.patch.object(downloader, "download", side_effect=forbidden), \
             mock.patch.object(downloader.time, "sleep"):
            ok_list, bad_list = self._run(fallback=broken)
        self.assertEqual(ok_list, [])
        self.assertEqual(len(bad_list), 2)
        self.assertIn("页面未登录", bad_list[0][2])

    def test_fallback_none_preserves_original_behavior(self):
        def forbidden(url, dest_dir, index, timeout=30.0):
            raise downloader.DownloadError("HTTP 403")

        with mock.patch.object(downloader, "download", side_effect=forbidden), \
             mock.patch.object(downloader.time, "sleep"):
            ok_list, bad_list = downloader.download_all(
                ["https://cdn.example/a"], self.dest, retries=1, channel_sink=self.channels
            )
        self.assertEqual(ok_list, [])
        self.assertEqual(len(bad_list), 1)
        self.assertEqual(self.channels, ["none"])


if __name__ == "__main__":
    unittest.main()
