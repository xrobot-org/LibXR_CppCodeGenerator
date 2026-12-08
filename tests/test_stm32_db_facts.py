"""STM32 `db/mcu` 窄静态事实表（EXTI IRQ、USB FSDEV/DRD/OTG IRQ 与 PHY 别名）及构建脚本测试。
Tests for narrow static STM32 `db/mcu` fact tables (EXTI IRQs and USB FSDEV/DRD/OTG IRQs & PHY
aliases) and the offline extractor script `scripts/build_stm32_db_facts.py`.
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType
from unittest import mock

from libxr import generator_code_stm32 as gen
from libxr import peripheral_analyzer_stm32 as analyzer
from libxr import stm32_db_facts as facts


def _load_builder_module():
    """加载离线事实表构建脚本模块。
    Load the offline STM32 `db/mcu` fact-table builder script module.
    """
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "build_stm32_db_facts.py"
    spec = importlib.util.spec_from_file_location("build_stm32_db_facts", script_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class Stm32DbFactsTables(unittest.TestCase):
    """静态事实表不变量与生成/解析调用覆盖。
    Static fact-table invariants and generator/analyzer lookup coverage.
    """

    def test_exti_schemes_and_port_gpio_vectors(self):
        valid_schemes = {
            "port_gpio",
            "shared_0_1_2_3_4_15",
            "per_line",
            "split_5_9_10_15",
        }
        self.assertTrue(set(facts.EXTI_SCHEME_BY_FAMILY.values()) <= valid_schemes)
        self.assertTrue(set(facts.EXTI_SCHEME_PART_OVERRIDES.values()) <= valid_schemes)

        self.assertEqual(facts.exti_scheme("STM32H7", "STM32H7R3I8Tx"), "per_line")
        self.assertEqual(facts.exti_scheme("STM32H7", "STM32H743ZITx"), "split_5_9_10_15")
        self.assertEqual(
            facts.exti_scheme("STM32H7", "STM32H745BITx", "CortexM7"), "split_5_9_10_15"
        )
        self.assertEqual(
            facts.exti_scheme("STM32WL", "STM32WL55JCIx", "CortexM0+"), "grouped_1_0_3_2_15_4"
        )
        self.assertEqual(
            facts.exti_scheme("", "STM32WL55JCI6", "CortexM0Plus"), "grouped_1_0_3_2_15_4"
        )
        # port_gpio 家族（WB0/WL3/WL4）由 db 事实表给出允许端口（WB0/WL3: A..B，WL4: A..D）
        self.assertEqual(facts.PORT_GPIO_PORTS_BY_FAMILY["STM32WB0"], ("A", "B"))
        self.assertEqual(facts.PORT_GPIO_PORTS_BY_FAMILY["STM32WL3"], ("A", "B"))
        self.assertEqual(facts.PORT_GPIO_PORTS_BY_FAMILY["STM32WL4"], ("A", "B", "C", "D"))
        self.assertEqual(facts.port_gpio_ports("STM32WL", "STM32WL43CCVx"), ("A", "B", "C", "D"))
        self.assertEqual(facts.port_gpio_ports("", "STM32WB09KEVx"), ("A", "B"))

        for fam in ("STM32WB0", "STM32WL3"):
            self.assertEqual(facts.exti_scheme(fam), "port_gpio")
            self.assertEqual(gen._get_exti_irq(0, "PA0", True, fam), "GPIOA_IRQn")
            self.assertEqual(gen._get_exti_irq(0, "pa0", True, fam), "GPIOA_IRQn")
            self.assertEqual(gen._get_exti_irq(15, "PB15", True, fam), "GPIOB_IRQn")
            with self.assertRaises(gen.LibXRConfigError):
                gen._get_exti_irq(0, "PC0", True, fam)

        self.assertEqual(facts.exti_scheme("STM32WL4"), "port_gpio")
        for port, expected_irq in (
            ("PA0", "GPIOA_IRQn"),
            ("PB1", "GPIOB_IRQn"),
            ("PC2", "GPIOC_IRQn"),
            ("PD3", "GPIOD_IRQn"),
        ):
            self.assertEqual(
                gen._get_exti_irq(int(port[2:]), port, True, "STM32WL4"),
                expected_irq,
            )
        with self.assertRaises(gen.LibXRConfigError):
            gen._get_exti_irq(0, "PE0", True, "STM32WL4")

        for mcu_cfg in (
            {"Family": "STM32WB0", "Type": "STM32WB09KEVx"},
            {"Family": "STM32WL3", "Type": "STM32WL33KCVx"},
            {"Family": "STM32WL4"},
            {"Type": "STM32WB09KEVx"},
        ):
            gen.reset_settings()
            gen.initialize_registry(False)
            code = gen.generate_full_code({"Mcu": mcu_cfg, "Peripherals": {}}, False, "")
            self.assertIn("app_main", code)

        # 仅提供 Mcu.Type 省略 Mcu.Family 时，GPIO 声明路径也能按型号识别 port_gpio 并生成端口 IRQ
        gen.reset_settings()
        gen.initialize_registry(False)
        _, wb0_args = gen.generate_gpio_declaration(
            "PA5",
            {"GPXTI": True},
            {"Mcu": {"Type": "STM32WB09KEVx"}},
        )
        self.assertIn("GPIOA_IRQn", wb0_args)

        gen.reset_settings()
        gen.initialize_registry(False)
        _, wl4_args = gen.generate_gpio_declaration(
            "PD3",
            {"GPXTI": True},
            {"Mcu": {"Type": "STM32WL43CCVx"}},
        )
        self.assertIn("GPIOD_IRQn", wl4_args)

        # Mcu.Family 为宽泛系列（如 STM32WL/STM32WB）时，更具体的 port_gpio 型号前缀仍需覆盖生效
        self.assertEqual(facts.exti_scheme("STM32WL", "STM32WL43CCVx"), "port_gpio")
        self.assertEqual(facts.exti_scheme("STM32WL", "STM32WL33KCVx"), "port_gpio")
        self.assertEqual(facts.exti_scheme("STM32WB", "STM32WB09KEVx"), "port_gpio")
        self.assertEqual(
            gen._get_exti_irq(3, "PD3", True, "STM32WL", "STM32WL43CCVx"),
            "GPIOD_IRQn",
        )
        gen.reset_settings()
        gen.initialize_registry(False)
        _, wl4_broad_args = gen.generate_gpio_declaration(
            "PD3",
            {"GPXTI": True},
            {"Mcu": {"Family": "STM32WL", "Type": "STM32WL43CCVx"}},
        )
        self.assertIn("GPIOD_IRQn", wl4_broad_args)
        with self.assertRaises(gen.LibXRConfigError) as ctx:
            gen._get_exti_irq(0, "PE0", True, "STM32WL", "STM32WL43CCVx")
        self.assertIn("STM32WL43CCVx", str(ctx.exception))

        # STM32WL3（M0+）与 STM32WL4（M33，仅有 ICACHE、无 L1 D-Cache）不应触发未知 D-Cache 告警
        for no_dcache_fam in ("STM32WL3", "STM32WL4"):
            with self.assertNoLogs(level="WARNING"):
                self.assertEqual(gen._dcache_line_size({"Mcu": {"Family": no_dcache_fam}}), 0)
        # exti_scheme 重叠型号前缀按最长前缀优先匹配，即使短前缀插在前面也不误匹配
        with mock.patch.object(
            facts,
            "EXTI_SCHEME_PART_OVERRIDES",
            MappingProxyType({"STM32H7": "split_5_9_10_15", "STM32H7R": "per_line"}),
        ):
            self.assertEqual(facts.exti_scheme("STM32H7", "STM32H7R3I8Tx"), "per_line")

        # 表对象在运行时只读，禁止原地篡改
        for mapping in (
            facts.EXTI_SCHEME_BY_FAMILY,
            facts.EXTI_SCHEME_BY_FAMILY_CONTEXT,
            facts.EXTI_SCHEME_PART_OVERRIDES,
            facts.PORT_GPIO_PORTS_BY_FAMILY,
            facts.FSDEV_IRQ_BY_FAMILY,
            facts.FSDEV_IRQ_PART_OVERRIDES,
            facts.FSDEV_IRQ_REMAP_OVERRIDES,
            facts.OTG_PHY_PARAMETERS,
        ):
            with self.assertRaises(TypeError):
                mapping["__invalid__"] = "value"  # type: ignore[index]

        # port_gpio 家族未开启 GPIOx_IRQn 时应给出警告，开启后不告警
        with self.assertLogs(level="WARNING") as logs:
            analyzer._check_exti_nvic({}, {"PA0": {"Signal": "GPXTI0"}}, "STM32WL3")
        self.assertTrue(any("GPIOA_IRQn" in msg for msg in logs.output), logs.output)
        with self.assertNoLogs(level="WARNING"):
            analyzer._check_exti_nvic(
                {"NVIC.GPIOA_IRQn": "true:0:0:false:false:true"},
                {"PA0": {"Signal": "GPXTI0"}},
                "STM32WL3",
            )
        # 省略 Mcu.Family 仅保留 Mcu.Type/Context 时，_check_exti_nvic 同样能识别 port_gpio 与 WL55 M0+
        with self.assertLogs(level="WARNING") as logs:
            analyzer._check_exti_nvic({}, {"PA0": {"Signal": "GPXTI0"}}, "", "STM32WB09KEVx")
        self.assertTrue(any("GPIOA_IRQn" in msg for msg in logs.output), logs.output)
        self.assertFalse(any("EXTI0_IRQn" in msg for msg in logs.output), logs.output)
        with self.assertNoLogs(level="WARNING"):
            analyzer._check_exti_nvic(
                {"NVIC.GPIOA_IRQn": "true:0:0:false:false:true"},
                {"PA0": {"Signal": "GPXTI0"}},
                "",
                "STM32WB09KEVx",
            )
        with self.assertNoLogs(level="WARNING"):
            analyzer._check_exti_nvic(
                {"NVIC2.EXTI15_4_IRQn": "true:0:0:false:false:true"},
                {"PA5": {"Signal": "GPXTI5"}},
                "",
                "STM32WL55JCI6",
                "CortexM0Plus",
            )

    def test_fsdev_irqs_and_otg_phy_invariants(self):
        expected_fsdev = set(facts.FSDEV_WAKEUP_IRQS)
        for lines in facts.FSDEV_IRQ_BY_FAMILY.values():
            expected_fsdev.update(lines)
        for lines in facts.FSDEV_IRQ_PART_OVERRIDES.values():
            expected_fsdev.update(lines)
        for lines in facts.FSDEV_IRQ_REMAP_OVERRIDES.values():
            expected_fsdev.update(lines)
        self.assertEqual(facts.FSDEV_ALL_IRQS, expected_fsdev)

        for fam in ("STM32C0", "STM32G0", "STM32H5", "STM32U0", "STM32U3", "STM32U5", "STM32WBA"):
            self.assertIn(fam, facts.USB_DRD_FAMILIES)

        self.assertIn("STM32WBA", facts.OTG_MAIN_IRQ_PREFIX_FAMILIES)
        self.assertEqual(facts.OTG_PHY_PARAMETERS["PCD_HS_PHY_EMBEDDED"], "EMBEDDED_HS")
        self.assertEqual(facts.OTG_PHY_PARAMETERS["PCD_PHY_ULPI"], "ULPI")
        self.assertIn("Device_HS", facts.OTG_ULPI_MODES)
        self.assertIn("Internal_Phy_Device", facts.OTG_EMBEDDED_HS_MODES)

        # G0 无 CPN 且仅记录 USB_IRQn 时通过表驱动回退识别 STM32G0B0
        self.assertEqual(
            gen._fsdev_irq_lines(
                "USB_FS",
                {"CodeGenRecorded": True},
                {"USB_IRQn": {"Enabled": True, "Handler": True}},
                "STM32G0",
                "",
            ),
            ("USB_IRQn",),
        )
        # H5 显式 PCD_HS_PHY_EMBEDDED 应映射为 EMBEDDED_HS + 高速
        hw = gen._otg_hardware("USB_OTG_HS", {"phy_itface": "PCD_HS_PHY_EMBEDDED"})
        self.assertEqual(hw["phy"], "EMBEDDED_HS")
        self.assertTrue(hw["high_speed"])

        # 嵌套前缀特例按最长前缀优先匹配，即使字典插入顺序短前缀在前也不得误匹配
        nested = {
            "STM32G0B0": ("USB_IRQn",),
            "STM32G0B0C": ("USB_UCPD1_2_IRQn",),
        }
        self.assertEqual(
            facts.fsdev_part_override_irqs("STM32G0B0CETx", nested),
            ("USB_UCPD1_2_IRQn",),
        )
        self.assertEqual(
            facts.fsdev_part_override_irqs("STM32G0B0KETx", nested),
            ("USB_IRQn",),
        )
        with mock.patch.object(facts, "FSDEV_IRQ_PART_OVERRIDES", MappingProxyType(nested)):
            self.assertEqual(
                gen._fsdev_irq_lines("USB_DRD_FS", {}, None, "STM32G0", "STM32G0B0CETx"),
                ("USB_UCPD1_2_IRQn",),
            )
            self.assertEqual(
                gen._fsdev_irq_lines("USB_DRD_FS", {}, None, "STM32G0", "STM32G0B0KETx"),
                ("USB_IRQn",),
            )
        # 无 CPN 仅靠向量回退遍历 FSDEV_IRQ_PART_OVERRIDES 时，同样必须最长前缀优先
        with mock.patch.object(
            gen,
            "FSDEV_IRQ_PART_OVERRIDES",
            MappingProxyType(
                {
                    "STM32G0B0": ("USB_IRQn",),
                    "STM32G0B0C": ("USB_LP_IRQn",),
                }
            ),
        ):
            self.assertEqual(
                gen._fsdev_irq_lines(
                    "USB_DRD_FS",
                    {"CodeGenRecorded": True},
                    {
                        "USB_IRQn": {"Enabled": True, "Handler": True},
                        "USB_LP_IRQn": {"Enabled": True, "Handler": True},
                    },
                    "STM32G0",
                    "",
                ),
                ("USB_LP_IRQn",),
            )


class BuildStm32DbFactsScript(unittest.TestCase):
    """不依赖本地 CubeMX 安装的最小合成 XML 提取测试。
    Synthetic XML extraction tests that require no local STM32CubeMX installation.
    """

    def test_extracts_exti_and_usb_facts_from_synthetic_xml(self):
        builder = _load_builder_module()
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)
            ip = db / "IP"
            ip.mkdir()

            (ip / "USB-usbfs_v1.0_Cube_Modes.xml").write_text(
                '<IP Name="USB" Version="usbfs_v1.0_Cube">'
                '<RefParameter Name="Instance" DefaultValue="USB_DRD_FS"/>'
                '<RefParameter Name="phy_itface" DefaultValue="PCD_PHY_EMBEDDED">'
                '<PossibleValue Value="PCD_PHY_EMBEDDED"/>'
                "</RefParameter></IP>",
                encoding="utf-8",
            )
            (ip / "USB_OTG_HS-otghs1_v3_0_H5_Cube_Modes.xml").write_text(
                '<IP Name="USB_OTG_HS" Version="otghs1_v3_0_H5_Cube">'
                '<RefParameter Name="phy_itface" DefaultValue="PCD_HS_PHY_EMBEDDED">'
                '<PossibleValue Value="PCD_HS_PHY_EMBEDDED"/>'
                '<PossibleValue Value="PCD_PHY_UTMI"/>'
                "</RefParameter>"
                '<RefMode Name="Internal_Phy_Device">'
                '<Parameter Name="phy_itface"><PossibleValue>PCD_HS_PHY_EMBEDDED</PossibleValue></Parameter>'
                "</RefMode>"
                '<RefMode Name="Device_HS">'
                '<Parameter Name="phy_itface"><PossibleValue>USB_OTG_ULPI_PHY</PossibleValue></Parameter>'
                "</RefMode></IP>",
                encoding="utf-8",
            )
            (ip / "NVIC-STM32F302_Modes.xml").write_text(
                '<IP Name="NVIC" Version="STM32F302">'
                '<RefParameter Name="IRQn">'
                '<PossibleValue Value="EXTI0_IRQn:Y"/>'
                '<PossibleValue Value="EXTI9_5_IRQn:Y"/>'
                '<PossibleValue Value="EXTI15_10_IRQn:Y"/>'
                '<PossibleValue Value="USB_LP_CAN_RX0_IRQn:Y"/>'
                '<PossibleValue Value="USB_HP_CAN_TX_IRQn:Y"/>'
                '<PossibleValue Value="USB_LP_IRQn:Y"/>'
                '<PossibleValue Value="USB_HP_IRQn:Y"/>'
                '<PossibleValue Value="USBWakeUp_RMP_IRQn:Y"/>'
                "</RefParameter></IP>",
                encoding="utf-8",
            )
            (ip / "NVIC-STM32F373_Modes.xml").write_text(
                '<IP Name="NVIC" Version="STM32F373">'
                '<RefParameter Name="IRQn">'
                '<PossibleValue Value="EXTI0_IRQn:Y"/>'
                '<PossibleValue Value="EXTI9_5_IRQn:Y"/>'
                '<PossibleValue Value="EXTI15_10_IRQn:Y"/>'
                '<PossibleValue Value="USB_LP_IRQn:Y"/>'
                '<PossibleValue Value="USB_HP_IRQn:Y"/>'
                "</RefParameter></IP>",
                encoding="utf-8",
            )
            (ip / "NVIC-STM32WBA6_Modes.xml").write_text(
                '<IP Name="NVIC" Version="STM32WBA6">'
                '<RefParameter Name="IRQn">'
                '<PossibleValue Value="EXTI0_IRQn:Y"/>'
                '<PossibleValue Value="EXTI10_IRQn:Y"/>'
                '<PossibleValue Value="EXTI15_IRQn:Y"/>'
                '<PossibleValue Value="USB_DRD_FS_IRQn:Y"/>'
                '<PossibleValue Value="USB_OTG_HS_IRQn:Y"/>'
                "</RefParameter></IP>",
                encoding="utf-8",
            )
            (db / "STM32F302CBTx.xml").write_text(
                '<Mcu Family="STM32F3" RefName="STM32F302CBTx">'
                '<IP Name="USB" Version="usb1_v2_0_STM32F3xx_Cube"/>'
                '<IP Name="NVIC" Version="STM32F302"/>'
                "</Mcu>",
                encoding="utf-8",
            )
            (db / "STM32F302RBTx.xml").write_text(
                '<Mcu Family="STM32F3" RefName="STM32F302RBTx">'
                '<IP Name="USB" Version="usb1_v2_0_STM32F3xx_Cube"/>'
                '<IP Name="NVIC" Version="STM32F302"/>'
                "</Mcu>",
                encoding="utf-8",
            )
            (db / "STM32F373CBTx.xml").write_text(
                '<Mcu Family="STM32F3" RefName="STM32F373CBTx">'
                '<IP Name="USB" Version="usb1_v2_0_STM32F3xx_Cube"/>'
                '<IP Name="NVIC" Version="STM32F373"/>'
                "</Mcu>",
                encoding="utf-8",
            )
            (db / "STM32WBA65RIx.xml").write_text(
                '<Mcu Family="STM32WBA" RefName="STM32WBA65RIx">'
                '<IP Name="USB" Version="usbfs_v1.0_Cube"/>'
                '<IP Name="USB_OTG_HS" Version="otghs1_v3_0_H5_Cube"/>'
                '<IP Name="NVIC" Version="STM32WBA6"/>'
                "</Mcu>",
                encoding="utf-8",
            )

            extracted = builder.extract_facts(str(db))
            self.assertEqual(extracted["exti_scheme_by_family"]["STM32F3"], "split_5_9_10_15")
            self.assertEqual(extracted["exti_scheme_by_family"]["STM32WBA"], "per_line")
            self.assertIn("STM32WBA", extracted["usb_drd_families"])
            self.assertIn("STM32WBA", extracted["otg_main_irq_prefix_families"])
            self.assertEqual(
                extracted["fsdev_irq_by_family"]["STM32F3"],
                ("USB_LP_CAN_RX0_IRQn", "USB_HP_CAN_TX_IRQn"),
            )
            self.assertEqual(
                extracted["fsdev_irq_part_overrides"]["STM32F373"], ("USB_LP_IRQn", "USB_HP_IRQn")
            )
            self.assertEqual(
                extracted["fsdev_irq_remap_overrides"]["STM32F3"], ("USB_LP_IRQn", "USB_HP_IRQn")
            )
            self.assertEqual(extracted["otg_phy_parameters"]["PCD_HS_PHY_EMBEDDED"], "EMBEDDED_HS")
            self.assertIn("Device_HS", extracted["otg_ulpi_modes"])
            self.assertIn("Internal_Phy_Device", extracted["otg_embedded_hs_modes"])

            out_py = db / "out_facts.py"
            self.assertEqual(
                builder.main(["--cubemx-db", str(db), "--output", str(out_py), "--allow-partial"]),
                0,
            )
            self.assertEqual(
                builder.main(
                    ["--cubemx-db", str(db), "--output", str(out_py), "--check", "--allow-partial"]
                ),
                0,
            )
            out_py.write_text("# drift\n", encoding="utf-8")
            self.assertEqual(
                builder.main(
                    ["--cubemx-db", str(db), "--output", str(out_py), "--check", "--allow-partial"]
                ),
                1,
            )

            # 显式列表中的 PCD_PHY_UTMI 仍保持 EMBEDDED_HS
            self.assertEqual(extracted["otg_phy_parameters"]["PCD_PHY_UTMI"], "EMBEDDED_HS")

            # 前缀碰撞细分与 WL55 异核上下文提取测试
            (ip / "NVIC1-STM32WL55_Modes.xml").write_text(
                '<IP Name="NVIC1" Version="STM32WL55"><RefParameter Name="IRQn">'
                '<PossibleValue Value="EXTI0_IRQn:Y"/>'
                '<PossibleValue Value="EXTI9_5_IRQn:Y"/>'
                '<PossibleValue Value="EXTI15_10_IRQn:Y"/>'
                "</RefParameter></IP>",
                encoding="utf-8",
            )
            (ip / "NVIC2-STM32WL55_Modes.xml").write_text(
                '<IP Name="NVIC2" Version="STM32WL55"><RefParameter Name="IRQn">'
                '<PossibleValue Value="EXTI1_0_IRQn:Y"/>'
                '<PossibleValue Value="EXTI3_2_IRQn:Y"/>'
                '<PossibleValue Value="EXTI15_4_IRQn:Y"/>'
                "</RefParameter></IP>",
                encoding="utf-8",
            )
            (db / "STM32WL55JCIx.xml").write_text(
                '<Mcu Family="STM32WL" RefName="STM32WL55JCIx">'
                "<Core>ARM Cortex-M4</Core>"
                "<Core>ARM Cortex-M0+</Core>"
                '<IP Name="NVIC1" Version="STM32WL55"/>'
                '<IP Name="NVIC2" Version="STM32WL55"/>'
                "</Mcu>",
                encoding="utf-8",
            )
            wl_facts = builder.extract_facts(str(db))
            self.assertEqual(
                wl_facts["exti_scheme_by_family_context"][("STM32WL", "CORTEXM0PLUS")],
                "grouped_1_0_3_2_15_4",
            )

            g0_overrides = builder._build_part_overrides(
                [
                    ("STM32G0B0CETx", ("USB_IRQn",)),
                    ("STM32G0C0CETx", ("USB_IRQn",)),
                    ("STM32G0B1CETx", ("USB_UCPD1_2_IRQn",)),
                    ("STM32G0C1CETx", ("USB_UCPD1_2_IRQn",)),
                ],
                ("USB_UCPD1_2_IRQn",),
            )
            self.assertIn("STM32G0B0", g0_overrides)
            self.assertIn("STM32G0C0", g0_overrides)
            self.assertNotIn("STM32G0", g0_overrides)

            # 嵌套前缀特例（如短前缀与长前缀共存）排序输出与回放均须最长前缀在前
            sorted_nested = builder._sorted_part_overrides(
                {"STM32G0B0": ("USB_IRQn",), "STM32G0B0C": ("USB_UCPD1_2_IRQn",)}
            )
            self.assertEqual(list(sorted_nested.keys()), ["STM32G0B0C", "STM32G0B0"])
            nested_overrides = builder._build_part_overrides(
                [
                    ("STM32G0B1CETx", ("USB_UCPD1_2_IRQn",)),
                    ("STM32G0B0KETx", ("USB_IRQn",)),
                    ("STM32G0B0CETx", ("USB_LP_IRQn",)),
                ],
                ("USB_UCPD1_2_IRQn",),
            )
            keys = list(nested_overrides.keys())
            self.assertEqual(nested_overrides["STM32G0B0C"], ("USB_LP_IRQn",))
            self.assertEqual(nested_overrides["STM32G0B0K"], ("USB_IRQn",))
            self.assertEqual(keys, sorted(keys, key=lambda p: (-len(p), p)))

            # 空数据库与不完整数据库均不得覆盖已有事实表，必须抛出 ValueError 并保持原文件不变
            with tempfile.TemporaryDirectory() as empty_tmp:
                empty_db = Path(empty_tmp)
                (empty_db / "IP").mkdir()
                guard_py = empty_db / "existing_facts.py"
                guard_py.write_text("# sentinel\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    builder.main(["--cubemx-db", str(empty_db), "--output", str(guard_py)])
                self.assertEqual(guard_py.read_text(encoding="utf-8"), "# sentinel\n")

            with tempfile.TemporaryDirectory() as partial_tmp:
                partial_db = Path(partial_tmp)
                partial_ip = partial_db / "IP"
                partial_ip.mkdir()
                (partial_ip / "NVIC-STM32F407_Modes.xml").write_text(
                    '<IP Name="NVIC" Version="STM32F407"><RefParameter Name="IRQn">'
                    '<PossibleValue Value="EXTI0_IRQn:Y"/>'
                    '<PossibleValue Value="EXTI9_5_IRQn:Y"/>'
                    '<PossibleValue Value="EXTI15_10_IRQn:Y"/>'
                    "</RefParameter></IP>",
                    encoding="utf-8",
                )
                (partial_db / "STM32F407VGTx.xml").write_text(
                    '<Mcu Family="STM32F4" RefName="STM32F407VGTx">'
                    '<IP Name="NVIC" Version="STM32F407"/>'
                    "</Mcu>",
                    encoding="utf-8",
                )
                guard_py = partial_db / "existing_facts.py"
                guard_py.write_text("# sentinel\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    builder.main(["--cubemx-db", str(partial_db), "--output", str(guard_py)])
                self.assertEqual(guard_py.read_text(encoding="utf-8"), "# sentinel\n")

            with self.assertRaises(ValueError):
                builder.main(["--cubemx-db", str(db), "--output", str(db / "partial.py")])
            with self.assertRaises(ValueError):
                builder.main(["--cubemx-db", str(db), "--allow-partial"])

            # 完整库中哪怕仅删掉单一已支持家族（如 STM32F0）或 FSDEV 唤醒向量（如 USB_FS_WKUP_IRQn），
            # 覆盖校验都必须拒绝覆盖并报错
            baseline_facts = {
                "exti_scheme_by_family": dict(facts.EXTI_SCHEME_BY_FAMILY),
                "exti_scheme_by_family_context": dict(facts.EXTI_SCHEME_BY_FAMILY_CONTEXT),
                "exti_scheme_part_overrides": dict(facts.EXTI_SCHEME_PART_OVERRIDES),
                "port_gpio_ports_by_family": dict(facts.PORT_GPIO_PORTS_BY_FAMILY),
                "usb_drd_families": tuple(facts.USB_DRD_FAMILIES),
                "fsdev_irq_by_family": dict(facts.FSDEV_IRQ_BY_FAMILY),
                "fsdev_irq_part_overrides": dict(facts.FSDEV_IRQ_PART_OVERRIDES),
                "fsdev_irq_remap_overrides": dict(facts.FSDEV_IRQ_REMAP_OVERRIDES),
                "fsdev_wakeup_irqs": tuple(facts.FSDEV_WAKEUP_IRQS),
                "fsdev_irq_fallback_order": tuple(facts.FSDEV_IRQ_FALLBACK_ORDER),
                "fsdev_all_irqs": set(facts.FSDEV_ALL_IRQS),
                "otg_main_irq_prefix_families": tuple(facts.OTG_MAIN_IRQ_PREFIX_FAMILIES),
                "otg_phy_parameters": dict(facts.OTG_PHY_PARAMETERS),
                "otg_ulpi_modes": set(facts.OTG_ULPI_MODES),
                "otg_embedded_hs_modes": set(facts.OTG_EMBEDDED_HS_MODES),
            }
            missing_f0 = dict(baseline_facts)
            missing_f0["exti_scheme_by_family"] = dict(facts.EXTI_SCHEME_BY_FAMILY)
            missing_f0["exti_scheme_by_family"].pop("STM32F0")
            with self.assertRaises(ValueError) as ctx:
                builder._validate_full_db_coverage(missing_f0, str(db))
            self.assertIn("STM32F0", str(ctx.exception))

            missing_wkup = dict(baseline_facts)
            missing_wkup["fsdev_wakeup_irqs"] = tuple(
                irq for irq in facts.FSDEV_WAKEUP_IRQS if irq != "USB_FS_WKUP_IRQn"
            )
            with self.assertRaises(ValueError) as ctx:
                builder._validate_full_db_coverage(missing_wkup, str(db))
            self.assertIn("USB_FS_WKUP_IRQn", str(ctx.exception))

            # 从仓库外符号链接启动构建脚本时，DEFAULT_TARGET 仍须解析为仓库内的真实内置事实表
            with tempfile.TemporaryDirectory() as link_tmp:
                linked_script = Path(link_tmp) / "build_facts_link.py"
                script_src = (
                    Path(__file__).resolve().parents[1] / "scripts" / "build_stm32_db_facts.py"
                )
                try:
                    os.symlink(script_src, linked_script)
                except OSError:
                    pass
                else:
                    spec = importlib.util.spec_from_file_location(
                        "build_stm32_db_facts_linked", linked_script
                    )
                    linked_mod = importlib.util.module_from_spec(spec)
                    assert spec.loader is not None
                    spec.loader.exec_module(linked_mod)
                    real_target = (
                        script_src.parents[1] / "src" / "libxr" / "stm32_db_facts.py"
                    ).resolve()
                    self.assertEqual(Path(linked_mod.DEFAULT_TARGET).resolve(), real_target)
                    before_bytes = real_target.read_bytes()
                    with self.assertRaises(ValueError):
                        linked_mod.main(
                            [
                                "--cubemx-db",
                                str(db),
                                "--output",
                                str(real_target),
                                "--allow-partial",
                            ]
                        )
                    self.assertEqual(real_target.read_bytes(), before_bytes)

            # `--allow-partial` 面对相对路径别名/硬链接/符号链接指向内置目标时，必须拒绝且原文件不被改写
            with tempfile.TemporaryDirectory() as alias_tmp:
                alias_dir = Path(alias_tmp)
                bundled_copy = alias_dir / "bundled_facts.py"
                bundled_copy.write_text("# bundled sentinel\n", encoding="utf-8")
                hardlink_alias = alias_dir / "hardlink_facts.py"
                os.link(bundled_copy, hardlink_alias)
                rel_alias = alias_dir / "sub" / ".." / "bundled_facts.py"
                (alias_dir / "sub").mkdir()
                aliases = [hardlink_alias, rel_alias]
                symlink_alias = alias_dir / "symlink_facts.py"
                try:
                    os.symlink(bundled_copy, symlink_alias)
                except OSError:
                    pass
                else:
                    aliases.append(symlink_alias)
                with mock.patch.object(builder, "DEFAULT_TARGET", str(bundled_copy)):
                    for alias in aliases:
                        with self.assertRaises(ValueError):
                            builder.main(
                                [
                                    "--cubemx-db",
                                    str(db),
                                    "--output",
                                    str(alias),
                                    "--allow-partial",
                                ]
                            )
                        self.assertEqual(
                            bundled_copy.read_text(encoding="utf-8"), "# bundled sentinel\n"
                        )
            sys.stdout.flush()


if __name__ == "__main__":
    unittest.main()
