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


def load_script(name: str = "build_pin_data"):
    """以模块形式加载 scripts/ 下的引脚构建脚本。
    Load a pin-data build script under scripts/ as a standalone module.
    """
    spec = importlib.util.spec_from_file_location(name, REPOSITORY / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HpmPinDataTests(TestCase):
    """验证 build_pin_data_hpm.py 的表头识别、折行名称还原、多球拆分和引脚类型归类。
    Verify build_pin_data_hpm.py header detection, wrapped pin names, multi-ball splitting, and
    pin-type classification.
    """

    def test_hpm_pin_type_classifies_gpio_and_dedicated_pins(self):
        mod = load_script("build_pin_data_hpm")
        cases = {
            "PA00": "GPIO",
            "PY07": "GPIO",
            "RESETN": "Reset",
            "XTALI": "Clock",
            "XTALO": "Clock",
            "WAKEUP": "Wakeup",
            "USB_DP": "USB",
            "USB_DM": "USB",
            "BOOT_MODE0": "Boot",
            "VDD_SOC": "Power",
            "VDD_OTPCAP": "Power",
            "VDD_PMCCAP": "Power",
            "DCDC_GND": "Power",
            "VSS": "Power",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(mod.hpm_pin_type(name), expected)

    def test_pin_table_layout_recognizes_cn_en_and_skips_pioc(self):
        mod = load_script("build_pin_data_hpm")
        cn_pinmux = [
            ["封装", None, None, "", "", "", ""],
            ["LQF\nP_10\n0", "LQF\nP_64", "QFN\n_48", "PIN名称", "数字功能", "模拟功能", "IO电源"],
            ["1", "1", "1", "PA00", "-", "-"],
        ]
        en_pinmux = [
            ["Package", None, None, None, "", "", ""],
            ["LQFP100", "LQFP80", "LQFP64", "QFN48", "PINNAME", "Function", "Analog Function"],
            ["1", "-", "1", "1", "PA00", "-", "-"],
        ]
        pioc_cn = [
            ["封装", None, None, "", "", "", ""],
            ["LQF\nP_10\n0", "LQF\nP_64", "QFN\n_48", "PIN名称", "数字功能", "IO电源", "IO电压/V"],
            ["41", "28", "19", "PY00", "PGPIO_Y_00(ALT0)", "VPMC", ""],
        ]
        self.assertEqual(
            mod._hpm_pin_table_layout(cn_pinmux),
            (["LQFP100", "LQFP64", "QFN48"], 3, 4, 5),
        )
        self.assertEqual(
            mod._hpm_pin_table_layout(en_pinmux),
            (["LQFP100", "LQFP80", "LQFP64", "QFN48"], 4, 5, 6),
        )
        self.assertIsNone(mod._hpm_pin_table_layout(pioc_cn))

    def test_parse_hpm_pin_name_and_split_balls(self):
        mod = load_script("build_pin_data_hpm")
        self.assertEqual(mod._parse_hpm_pin_name("DCDC_GN", "- D"), "DCDC_GND")
        self.assertEqual(mod._parse_hpm_pin_name("VDD_OTPC", "- AP"), "VDD_OTPCAP")
        self.assertEqual(mod._parse_hpm_pin_name("VDD_PMC", "- CAP"), "VDD_PMCCAP")
        self.assertEqual(mod._parse_hpm_pin_name("XTALI", "-"), "XTALI")
        self.assertEqual(mod._parse_hpm_pin_name("PA00", "GPIO_A_00(ALT0)"), "PA00")
        self.assertEqual(mod._split_hpm_balls("5,9,2 8,33, 45"), ["5", "9", "28", "33", "45"])
        self.assertEqual(mod._split_hpm_balls("-"), [])
        self.assertEqual(mod._split_hpm_balls(None), [])

    def test_parse_hpm_analog_joins_wrapped_names_and_keeps_new_signals(self):
        mod = load_script("build_pin_data_hpm")
        self.assertEqual(
            mod._parse_hpm_analog("ADC0_IN1\nACMP_CMP0_I\nNN6\nOPA0\n_INP2\nTSNS0_IN\n-"),
            ["ADC0_IN1", "ACMP_CMP0_INN6", "OPA0_INP2", "TSNS0_IN"],
        )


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
