"""临时目录落点回归测试。

盯的故障：系统 /tmp 不可用时 tempfile 探测会回退到**当前工作目录**建 8 字符
随机名文件，删除又可能被安全策略拦下，于是项目根反复冒出垃圾。此前靠
`.gitignore` 的 `/????????` 兜底掩盖，本测试验证根因已消除、兜底可删。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import tmpdir  # noqa: E402
from service.config import Config  # noqa: E402


class TestTempdirLanding(unittest.TestCase):
    def test_tmpdir_lands_inside_project_test_dir(self):
        p = Path(tmpdir())
        self.assertEqual(p.parent, ROOT / ".test-tmp")
        self.assertTrue(p.is_dir())

    def test_explicit_dir_beats_global_tempdir(self):
        # 即使全局 tempdir 被指向别处（如某次 Config().ensure() 改过），
        # tmpdir() 仍显式落在 .test-tmp，不受覆盖。
        with mock.patch.object(tempfile, "tempdir", str(ROOT)):
            p = Path(tmpdir())
        self.assertEqual(p.parent, ROOT / ".test-tmp")

    def test_default_data_dir_stays_with_the_project(self):
        captured = str(Path(tmpdir()))
        with mock.patch.dict(os.environ, {"PIPE_DATA_DIR": ""}), \
                mock.patch("service.config.Path.cwd", return_value=Path(captured)):
            self.assertEqual(Config().data_dir, ROOT / "data")


    def test_explicit_config_does_not_hijack_global_tempdir(self):
        # 测试里显式传 data_dir 的 Config 不得改全局 tempdir——这是嵌套
        # tmpA/tmp/tmpB 的根源。职责边界：生产进程才由 Config 托管。
        before = tempfile.tempdir
        with tempfile.TemporaryDirectory() as d:
            Config(Path(d)).ensure()
            self.assertEqual(tempfile.tempdir, before)

    def test_no_eight_char_residue_in_project_root(self):
        # 验收项：TMPDIR 置空跑完全量测试后，项目根零新增 8 字符文件。
        # 这里直接断言当前无残留；CI 在 TMPDIR= 下跑全套，若有回退即失败。
        residue = [
            p.name
            for p in ROOT.iterdir()
            if p.is_file() and len(p.name) == 8 and p.name.isalnum()
        ]
        self.assertEqual(residue, [], f"项目根出现临时文件残留: {residue}")


if __name__ == "__main__":
    unittest.main()
