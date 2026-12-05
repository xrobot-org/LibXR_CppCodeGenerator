"""scripts/build_pin_data.py：引脚数据生成脚本的临时目录暂存与失败回滚保护测试。
scripts/build_pin_data.py: tests for temp-directory staging and failure preservation.
"""

import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

from fixtures import TestCase
from test_docstrings import REPOSITORY


def load_script():
    """以模块形式加载 scripts/build_pin_data.py。
    Load scripts/build_pin_data.py as a standalone script module.
    """
    spec = importlib.util.spec_from_file_location(
        "build_pin_data", REPOSITORY / "scripts" / "build_pin_data.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AtomicPinDataBuildTests(TestCase):
    """验证 build_pin_data.py 失败时保留旧数据、成功后原子替换并清理过期分片。
    Verify build_pin_data.py preserves old files on failure and replaces/prunes cleanly on success.
    """

    def test_failed_build_preserves_existing_output(self):
        mod = load_script()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_data = root / "st_data"
            st_data.mkdir()
            (st_data / "LICENSE").write_text("BSD", encoding="utf-8")
            out = root / "out"
            out.mkdir()
            stale = out / "stm32-OLD.json.gz"
            stale.write_bytes(b"old-shard")
            old_index = out / "stm32.json.gz"
            old_index.write_bytes(b"old-index")

            with (
                mock.patch.object(mod, "build_stm32", side_effect=RuntimeError("boom")),
                mock.patch.object(
                    sys,
                    "argv",
                    ["build_pin_data.py", "--st-data", str(st_data), "--output", str(out)],
                ),
                self.assertRaises(RuntimeError),
            ):
                mod.main()

            self.assertEqual(stale.read_bytes(), b"old-shard")
            self.assertEqual(old_index.read_bytes(), b"old-index")
            self.assertEqual(
                {p.name for p in out.iterdir()}, {"stm32-OLD.json.gz", "stm32.json.gz"}
            )

    def test_successful_build_replaces_files_and_prunes_stale_shards(self):
        mod = load_script()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_data = root / "st_data"
            st_data.mkdir()
            (st_data / "LICENSE").write_text("BSD-NEW", encoding="utf-8")
            out = root / "out"
            out.mkdir()
            stale = out / "stm32-OLD.json.gz"
            stale.write_bytes(b"old-shard")
            unrelated = out / "hpm.json.gz"
            unrelated.write_bytes(b"keep-hpm")

            fake_index = {"parts": {"STM32F407VG": ["F4", "abc"]}}
            fake_shards = {"F4": {"abc": {"package": "LQFP100", "pins": []}}}
            with (
                mock.patch.object(mod, "build_stm32", return_value=(fake_index, fake_shards)),
                mock.patch.object(
                    sys,
                    "argv",
                    ["build_pin_data.py", "--st-data", str(st_data), "--output", str(out)],
                ),
            ):
                mod.main()

            self.assertFalse(stale.exists())
            self.assertEqual(unrelated.read_bytes(), b"keep-hpm")
            self.assertTrue((out / "stm32.json.gz").is_file())
            self.assertTrue((out / "stm32-F4.json.gz").is_file())
            self.assertEqual((out / "LICENSE-ST.txt").read_text(encoding="utf-8"), "BSD-NEW")

    def test_mid_publish_replace_error_rolls_back_previous_files(self):
        mod = load_script()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            st_data = root / "st_data"
            st_data.mkdir()
            (st_data / "LICENSE").write_text("BSD-NEW", encoding="utf-8")
            out = root / "out"
            out.mkdir()
            stale = out / "stm32-OLD.json.gz"
            stale.write_bytes(b"old-shard")
            old_index = out / "stm32.json.gz"
            old_index.write_bytes(b"old-index")

            fake_index = {"parts": {"STM32F407VG": ["F4", "abc"]}}
            fake_shards = {"F4": {"abc": {"package": "LQFP100", "pins": []}}}
            real_replace = os.replace

            def failing_replace(src, dst):
                if (
                    Path(dst) == out / "stm32.json.gz"
                    and Path(src).name == "stm32.json.gz"
                    and Path(src).read_bytes() != b"old-index"
                ):
                    raise PermissionError("simulated locked target")
                return real_replace(src, dst)

            with (
                mock.patch.object(mod, "build_stm32", return_value=(fake_index, fake_shards)),
                mock.patch.object(mod.os, "replace", side_effect=failing_replace),
                mock.patch.object(
                    sys,
                    "argv",
                    ["build_pin_data.py", "--st-data", str(st_data), "--output", str(out)],
                ),
                self.assertRaises(PermissionError),
            ):
                mod.main()

            self.assertEqual(stale.read_bytes(), b"old-shard")
            self.assertEqual(old_index.read_bytes(), b"old-index")
            self.assertEqual(
                {p.name for p in out.iterdir()}, {"stm32-OLD.json.gz", "stm32.json.gz"}
            )
