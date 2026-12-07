#!/usr/bin/env python3
"""从 STM32CubeMX `db/mcu` XML 提取窄静态事实表，生成 `src/libxr/stm32_db_facts.py`。
Extract narrow static fact tables (EXTI IRQs and USB FSDEV/DRD/OTG IRQs & PHY aliases)
from an STM32CubeMX `db/mcu` directory into `src/libxr/stm32_db_facts.py`.

本脚本仅离线更新内置事实表，运行时 `libxr` 不依赖本地 CubeMX 安装。
This script runs offline to refresh the bundled tables; runtime `libxr` never reads CubeMX XMLs.
"""

from __future__ import annotations

import argparse
import difflib
import glob
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict

DEFAULT_TARGET = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "src",
    "libxr",
    "stm32_db_facts.py",
)

# 历史 HAL/CubeMX PHY 参数别名（CubeMX 6.19 部分 XML 仅保留旧枚举中的一项或换用了新枚举）。
_LEGACY_OTG_PHY_PARAMETERS = {
    "PCD_PHY_ULPI": "ULPI",
    "PCD_PHY_UTMI": "EMBEDDED_HS",
}
_LEGACY_OTG_EMBEDDED_HS_MODES = ("OTG/Dual-Role-Device-HS",)
_LEGACY_FSDEV_WAKEUP_IRQS = ("USB_WKUP_IRQn",)


def _local_tag(elem: ET.Element) -> str:
    """剥离 XML 命名空间前缀。
    Strip the XML namespace prefix from an element tag.
    """
    return elem.tag.rsplit("}", 1)[-1]


def _default_cubemx_db() -> str:
    """推测本机 STM32CubeMX `db/mcu` 默认路径。
    Locate the local STM32CubeMX `db/mcu` directory from env vars or default install paths.
    """
    candidates = [os.environ.get("STM32CUBEMX_DB", "")]
    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        program_files = os.environ.get("PROGRAMFILES", "")
        candidates.extend(
            [
                os.path.join(local_appdata, "Programs", "STM32CubeMX", "db", "mcu"),
                os.path.join(
                    program_files, "STMicroelectronics", "STM32Cube", "STM32CubeMX", "db", "mcu"
                ),
            ]
        )
    else:
        home = os.path.expanduser("~")
        candidates.extend(
            [
                os.path.join(home, "STM32CubeMX", "db", "mcu"),
                "/opt/st/stm32cubemx/db/mcu",
            ]
        )
    for candidate in candidates:
        if candidate and os.path.isdir(candidate):
            return os.path.abspath(candidate)
    raise FileNotFoundError(
        "Unable to locate STM32CubeMX db/mcu directory; pass --cubemx-db or set STM32CUBEMX_DB."
    )


def _classify_exti_irqs(irqs: set[str]) -> str | None:
    """把 NVIC 中的 EXTI/GPIO 引脚中断集合归为 4 种规则模式之一，其余专用双区格式返回 None。
    Classify NVIC EXTI/GPIO pin IRQ names into one of four schemes, or None for bespoke ones.
    """
    if "EXTI0_1_IRQn" in irqs and "EXTI2_3_IRQn" in irqs and "EXTI4_15_IRQn" in irqs:
        return "shared_0_1_2_3_4_15"
    if "EXTI10_IRQn" in irqs and "EXTI15_IRQn" in irqs:
        return "per_line"
    if "EXTI9_5_IRQn" in irqs and "EXTI15_10_IRQn" in irqs:
        return "split_5_9_10_15"
    if "GPIOA_IRQn" in irqs and "GPIOB_IRQn" in irqs:
        return "port_gpio"
    return None


def _select_fsdev_irq_lines(data_irqs: set[str], has_ucpd: bool) -> tuple[str, ...]:
    """按芯片 NVIC 中的非唤醒 USB 中断集合与 UCPD 外设存在情况推导 FSDEV/DRD 中断线（主线在前）。
    Derive ordered FSDEV/DRD NVIC IRQ lines (primary first) from NVIC IRQs and UCPD presence.
    """
    if "USB_LP_CAN1_RX0_IRQn" in data_irqs and "USB_HP_CAN1_TX_IRQn" in data_irqs:
        return ("USB_LP_CAN1_RX0_IRQn", "USB_HP_CAN1_TX_IRQn")
    if "USB_LP_CAN_RX0_IRQn" in data_irqs and "USB_HP_CAN_TX_IRQn" in data_irqs:
        return ("USB_LP_CAN_RX0_IRQn", "USB_HP_CAN_TX_IRQn")
    if "USB_LP_IRQn" in data_irqs and "USB_HP_IRQn" in data_irqs:
        return ("USB_LP_IRQn", "USB_HP_IRQn")
    if "USB_UCPD1_2_IRQn" in data_irqs and has_ucpd:
        return ("USB_UCPD1_2_IRQn",)
    if "USB_DRD_FS_IRQn" in data_irqs:
        return ("USB_DRD_FS_IRQn",)
    if "USB_FS_IRQn" in data_irqs:
        return ("USB_FS_IRQn",)
    if "USB_IRQn" in data_irqs:
        return ("USB_IRQn",)
    return ()


def _common_ref_prefix(refs: list[str]) -> str:
    """取一组 MCU RefName 的共同型号前缀（如 STM32F373* -> STM32F373，STM32G0B0* -> STM32G0B0）。
    Extract the shared part-number prefix across MCU RefName entries.
    """
    cleaned = [re.sub(r"\(.*?\)", "", r) for r in refs]
    prefix = os.path.commonprefix(cleaned)
    match = re.match(r"^(STM32[A-Z0-9]{4})", prefix)
    if match:
        return match.group(1)
    return prefix


def _classify_phy_enum(value: str) -> str:
    """把 CubeMX `phy_itface` 枚举值映射到 `STM32USBOtgDevice::Phy` 枚举名。
    Map a CubeMX `phy_itface` value to its `STM32USBOtgDevice::Phy` enumerator name.
    """
    if "ULPI" in value:
        return "ULPI"
    if "HS" in value:
        return "EMBEDDED_HS"
    return "EMBEDDED_FS"


def _parse_usb_ip_xmls(ip_dir: str) -> dict:
    """扫描 `IP/USB*_Modes.xml`，提取 DRD IP 版本集合与 OTG PHY 参数/模式映射。
    Scan `IP/USB*_Modes.xml` for DRD IP versions and OTG PHY parameter/mode mappings.
    """
    drd_ip_versions: set[tuple[str, str]] = set()
    otg_phy_params: dict[str, str] = dict(_LEGACY_OTG_PHY_PARAMETERS)
    otg_ulpi_modes: set[str] = set()
    otg_embedded_hs_modes: set[str] = set(_LEGACY_OTG_EMBEDDED_HS_MODES)

    for path in sorted(glob.glob(os.path.join(ip_dir, "USB*_Modes.xml"))):
        root = ET.parse(path).getroot()
        ip_name = root.attrib.get("Name", "")
        ip_ver = root.attrib.get("Version", "")

        for elem in root.iter():
            tag = _local_tag(elem)
            if tag == "RefParameter":
                param_name = elem.attrib.get("Name", "")
                if param_name == "Instance" and elem.attrib.get("DefaultValue") == "USB_DRD_FS":
                    drd_ip_versions.add((ip_name, ip_ver))
                elif param_name == "phy_itface":
                    for pv in elem:
                        if _local_tag(pv) == "PossibleValue":
                            val = pv.attrib.get("Value", "").strip()
                            if val and not val.startswith("HCD_"):
                                otg_phy_params[val] = _classify_phy_enum(val)

        if "OTG_HS" not in ip_name:
            continue

        # 先收集 RefParameter(Name=phy_itface) 下与 VirtualMode 绑定的条件 -> PHY 映射
        vm_to_phy: dict[str, str] = {}
        for rp in root.iter():
            if _local_tag(rp) == "RefParameter" and rp.attrib.get("Name") == "phy_itface":
                conds = [c.attrib.get("Expression", "") for c in rp if _local_tag(c) == "Condition"]
                dv = rp.attrib.get("DefaultValue", "")
                pvs = [
                    pv.attrib.get("Value", "")
                    for pv in rp
                    if _local_tag(pv) == "PossibleValue"
                    and not pv.attrib.get("Value", "").startswith("HCD_")
                ]
                if not pvs and dv and not dv.startswith("HCD_"):
                    pvs = [dv]
                for expr in conds:
                    for vm_match in re.finditer(r"VirtualMode\s*=\s*([A-Za-z0-9_/-]+)", expr):
                        vm = vm_match.group(1)
                        for val in pvs:
                            vm_to_phy[vm] = _classify_phy_enum(val)

        # 再遍历每个设备/OTG RefMode，提取其显式 phy_itface 或 VirtualMode 对应的 PHY
        for refmode in root.iter():
            if _local_tag(refmode) != "RefMode":
                continue
            mode_name = refmode.attrib.get("Name", "").strip()
            if not mode_name or ("Device" not in mode_name and "Dual" not in mode_name):
                continue
            explicit_phys: list[str] = []
            vms: list[str] = []
            for param in refmode:
                if _local_tag(param) != "Parameter":
                    continue
                pname = param.attrib.get("Name", "")
                vals = [
                    (v.text or "").strip()
                    for v in param
                    if _local_tag(v) == "PossibleValue" and (v.text or "").strip()
                ]
                if pname == "phy_itface":
                    explicit_phys.extend(vals)
                elif pname == "VirtualMode":
                    vms.extend(vals)

            resolved = {_classify_phy_enum(v) for v in explicit_phys}
            if not resolved:
                resolved = {vm_to_phy[vm] for vm in vms if vm in vm_to_phy}
            if "ULPI" in resolved:
                otg_ulpi_modes.add(mode_name)
            elif "EMBEDDED_HS" in resolved:
                otg_embedded_hs_modes.add(mode_name)

    return {
        "drd_ip_versions": drd_ip_versions,
        "otg_phy_params": otg_phy_params,
        "otg_ulpi_modes": tuple(sorted(otg_ulpi_modes)),
        "otg_embedded_hs_modes": tuple(sorted(otg_embedded_hs_modes)),
    }


def _parse_nvic_xmls(ip_dir: str) -> dict[tuple[str, str], set[str]]:
    """扫描 `IP/NVIC*-*_Modes.xml`，按 `(IPName, Version)` 返回其中的 IRQ 集合。
    Scan `IP/NVIC*-*_Modes.xml` and return the IRQ names keyed by `(IPName, Version)`.
    """
    nvic_map: dict[tuple[str, str], set[str]] = {}
    for path in sorted(glob.glob(os.path.join(ip_dir, "NVIC*-*_Modes.xml"))):
        root = ET.parse(path).getroot()
        ip_name = root.attrib.get("Name", "")
        ver = root.attrib.get("Version", "")
        irqs = {
            elem.attrib.get("Value", "").split(":", 1)[0]
            for elem in root.iter()
            if _local_tag(elem) == "PossibleValue" and elem.attrib.get("Value")
        }
        nvic_map[(ip_name, ver)] = irqs
    return nvic_map


def extract_facts(db_mcu_dir: str) -> dict:
    """从 `db/mcu` 提取 EXTI 与 USB 窄事实表。
    Extract narrow EXTI and USB static fact tables from an STM32CubeMX `db/mcu` directory.
    """
    ip_dir = os.path.join(db_mcu_dir, "IP")
    if not os.path.isdir(ip_dir):
        raise FileNotFoundError(f"CubeMX IP directory not found: {ip_dir}")

    usb_ip_info = _parse_usb_ip_xmls(ip_dir)
    nvic_map = _parse_nvic_xmls(ip_dir)
    drd_ip_versions = usb_ip_info["drd_ip_versions"]

    # 收集每个 MCU XML 的 EXTI、DRD 与 USB IRQ 事实
    family_exti_counts: dict[str, Counter[str]] = defaultdict(Counter)
    part_exti_scheme: dict[tuple[str, str], str] = {}

    usb_drd_families: set[str] = set()
    family_fsdev_irqs: dict[str, list[tuple[str, tuple[str, ...]]]] = defaultdict(list)
    fsdev_remap_overrides: dict[str, tuple[str, ...]] = {}
    fsdev_wakeup_irqs: set[str] = set(_LEGACY_FSDEV_WAKEUP_IRQS)
    otg_prefix_families: set[str] = set()

    for mcu_path in sorted(glob.glob(os.path.join(db_mcu_dir, "STM32*.xml"))):
        root = ET.parse(mcu_path).getroot()
        family = root.attrib.get("Family", "").strip()
        ref_name = root.attrib.get("RefName", "").strip()
        if not family or not ref_name:
            continue

        ips = [
            (elem.attrib.get("Name", ""), elem.attrib.get("Version", ""))
            for elem in root
            if _local_tag(elem) == "IP"
        ]
        ip_names = {name for name, _ in ips}
        has_ucpd = any(name.startswith("UCPD") for name in ip_names)

        # 取首个常规 NVIC 的 IRQ 集合作为家族默认；多核 MCU 时同时检查各核 NVIC
        nvic_entries = [(name, ver) for name, ver in ips if name.startswith("NVIC")]
        combined_irqs: set[str] = set()
        primary_irqs: set[str] = set()
        for nvic_name, nvic_ver in sorted(nvic_entries):
            irqs = nvic_map.get((nvic_name, nvic_ver), set())
            if not primary_irqs:
                primary_irqs = irqs
            combined_irqs |= irqs

        scheme = _classify_exti_irqs(primary_irqs)
        if scheme is not None:
            family_exti_counts[family][scheme] += 1
            part_exti_scheme[(family, ref_name)] = scheme

        for name, ver in ips:
            if name in ("USB", "USB_DRD_FS") and (name, ver) in drd_ip_versions:
                usb_drd_families.add(family)
            if name in ("USB", "USB_DRD_FS"):
                for irq in combined_irqs:
                    if "USB" in irq and ("WKUP" in irq or "WakeUp" in irq):
                        fsdev_wakeup_irqs.add(irq)
                data_irqs = {
                    irq
                    for irq in combined_irqs
                    if "USB" in irq
                    and "OTG" not in irq
                    and "WKUP" not in irq
                    and "WakeUp" not in irq
                }
                lines = _select_fsdev_irq_lines(data_irqs, has_ucpd)
                if lines:
                    family_fsdev_irqs[family].append((ref_name, lines))
                if (
                    "USB_LP_CAN_RX0_IRQn" in data_irqs
                    and "USB_LP_IRQn" in data_irqs
                    and "USB_HP_IRQn" in data_irqs
                    and "USBWakeUp_RMP_IRQn" in combined_irqs
                ):
                    fsdev_remap_overrides[family] = ("USB_LP_IRQn", "USB_HP_IRQn")
            if (
                name.startswith("USB_OTG_")
                and ("USB_OTG_HS_IRQn" in combined_irqs or "USB_OTG_FS_IRQn" in combined_irqs)
                and "OTG_HS_IRQn" not in combined_irqs
                and "OTG_FS_IRQn" not in combined_irqs
            ):
                otg_prefix_families.add(family)

    # EXTI：取每个家族的众数作家族表，偏离家族众数的子型号前缀进入 override 表
    exti_scheme_by_family: dict[str, str] = {}
    exti_part_refs_by_scheme: dict[tuple[str, str], list[str]] = defaultdict(list)
    for family, counts in sorted(family_exti_counts.items()):
        dominant, _ = counts.most_common(1)[0]
        exti_scheme_by_family[family] = dominant
        for (fam, ref), sch in part_exti_scheme.items():
            if fam == family and sch != dominant:
                exti_part_refs_by_scheme[(family, sch)].append(ref)

    exti_scheme_part_overrides: dict[str, str] = {}
    for (_fam, sch), refs in sorted(exti_part_refs_by_scheme.items()):
        # 按第 7 位系列子母字母（如 STM32H7R / STM32H7S）归组，确保不会覆盖兄弟子系列
        subprefixes = defaultdict(list)
        for ref in refs:
            subprefixes[ref[:8]].append(ref)
        for subpref in sorted(subprefixes):
            exti_scheme_part_overrides[subpref] = sch

    # FSDEV：按家族众数得 FSDEV_IRQ_BY_FAMILY，少数分支抽为 FSDEV_IRQ_PART_OVERRIDES
    fsdev_irq_by_family: dict[str, tuple[str, ...]] = {}
    fsdev_irq_part_overrides: dict[str, tuple[str, ...]] = {}
    for family, entries in sorted(family_fsdev_irqs.items()):
        line_counts = Counter(lines for _, lines in entries)
        dominant, _ = line_counts.most_common(1)[0]
        fsdev_irq_by_family[family] = dominant
        by_lines: dict[tuple[str, ...], list[str]] = defaultdict(list)
        for ref, lines in entries:
            if lines != dominant:
                by_lines[lines].append(ref)
        for lines, refs in sorted(by_lines.items()):
            prefix = _common_ref_prefix(refs)
            if prefix:
                fsdev_irq_part_overrides[prefix] = lines

    # 未声明具体系列时，从 .ioc 已记录向量反推 FSDEV 中断线的优先级顺序（高特异性在前）
    all_line_tuples: set[tuple[str, ...]] = set(fsdev_irq_by_family.values())
    all_line_tuples.update(fsdev_irq_part_overrides.values())
    all_line_tuples.update(fsdev_remap_overrides.values())

    def _fallback_priority(lines: tuple[str, ...]) -> tuple[int, tuple[str, ...]]:
        """给无家族声明时的 FSDEV 中断回退序列排序（更具体的 shared/dual 向量排在通用 USB_IRQn 之前）。
        Sort fallback FSDEV IRQ tuples so more specific vectors precede generic USB_IRQn.
        """
        preferred = [
            "USB_LP_CAN1_RX0_IRQn",
            "USB_LP_CAN_RX0_IRQn",
            "USB_LP_IRQn",
            "USB_UCPD1_2_IRQn",
            "USB_FS_IRQn",
            "USB_DRD_FS_IRQn",
            "USB_IRQn",
        ]
        rank = preferred.index(lines[0]) if lines[0] in preferred else len(preferred)
        return (rank, lines)

    fsdev_irq_fallback_order = tuple(sorted(all_line_tuples, key=_fallback_priority))
    fsdev_all_irqs = tuple(
        sorted({irq for lines in all_line_tuples for irq in lines} | fsdev_wakeup_irqs)
    )

    return {
        "exti_scheme_by_family": exti_scheme_by_family,
        "exti_scheme_part_overrides": exti_scheme_part_overrides,
        "usb_drd_families": tuple(sorted(usb_drd_families)),
        "fsdev_irq_by_family": fsdev_irq_by_family,
        "fsdev_irq_part_overrides": fsdev_irq_part_overrides,
        "fsdev_irq_remap_overrides": dict(sorted(fsdev_remap_overrides.items())),
        "fsdev_wakeup_irqs": tuple(sorted(fsdev_wakeup_irqs)),
        "fsdev_irq_fallback_order": fsdev_irq_fallback_order,
        "fsdev_all_irqs": fsdev_all_irqs,
        "otg_main_irq_prefix_families": tuple(sorted(otg_prefix_families)),
        "otg_phy_parameters": dict(sorted(usb_ip_info["otg_phy_params"].items())),
        "otg_ulpi_modes": usb_ip_info["otg_ulpi_modes"],
        "otg_embedded_hs_modes": usb_ip_info["otg_embedded_hs_modes"],
    }


def _render_module(facts: dict) -> str:
    """将提取结果渲染为符合 Ruff 规范的纯静态 Python 模块文本。
    Render extracted fact tables into a deterministic, Ruff-compliant static Python module.
    """
    lines: list[str] = [
        '"""由 `scripts/build_stm32_db_facts.py` 从 STM32CubeMX `db/mcu` 提取的窄静态事实表。',
        "Narrow static fact tables extracted from STM32CubeMX `db/mcu` by",
        "`scripts/build_stm32_db_facts.py`.",
        "",
        "覆盖两类纯事实查表，替代分散的芯片系列 if/elif 判断：",
        "1. EXTI 引脚外部中断线向量规则；",
        "2. USB（FSDEV / USB_DRD_FS / OTG）硬件实例、NVIC 中断向量与 OTG PHY 别名。",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "# 1. EXTI 引脚外部中断映射表（按 CubeMX 系列及特例型号前缀）",
        "EXTI_SCHEME_BY_FAMILY: dict[str, str] = {",
    ]
    for fam, sch in facts["exti_scheme_by_family"].items():
        lines.append(f'    "{fam}": "{sch}",')
    lines.extend(
        [
            "}",
            "",
            "EXTI_SCHEME_PART_OVERRIDES: dict[str, str] = {",
        ]
    )
    for pref, sch in facts["exti_scheme_part_overrides"].items():
        lines.append(f'    "{pref}": "{sch}",')
    lines.extend(
        [
            "}",
            "",
            "",
            'def exti_scheme(mcu_family: str, mcu_type: str = "") -> str:',
            '    """按型号前缀和系列查表返回 EXTI 向量分组规则。',
            "    Look up the EXTI vector grouping scheme from part prefix overrides and MCU family.",
            '    """',
            "    family = mcu_family.upper()",
            "    part = mcu_type.upper()",
            "    for prefix in sorted(EXTI_SCHEME_PART_OVERRIDES, key=len, reverse=True):",
            "        if part.startswith(prefix):",
            "            return EXTI_SCHEME_PART_OVERRIDES[prefix]",
            "    if family in EXTI_SCHEME_BY_FAMILY:",
            "        return EXTI_SCHEME_BY_FAMILY[family]",
            "    for fam, scheme in EXTI_SCHEME_BY_FAMILY.items():",
            '        if scheme == "port_gpio" and family.startswith(fam):',
            "            return scheme",
            '    return "split_5_9_10_15"',
            "",
            "",
            "# 2. USB (FSDEV / USB_DRD_FS / OTG) 窄事实表",
            "USB_DRD_FAMILIES: frozenset[str] = frozenset(",
            "    {",
        ]
    )
    for fam in facts["usb_drd_families"]:
        lines.append(f'        "{fam}",')
    lines.extend(
        [
            "    }",
            ")",
            "",
            "FSDEV_IRQ_BY_FAMILY: dict[str, tuple[str, ...]] = {",
        ]
    )
    for fam, irqs in facts["fsdev_irq_by_family"].items():
        if len(irqs) == 1:
            lines.append(f'    "{fam}": ("{irqs[0]}",),')
        else:
            lines.append(f'    "{fam}": (')
            for irq in irqs:
                lines.append(f'        "{irq}",')
            lines.append("    ),")
    lines.extend(
        [
            "}",
            "",
            "FSDEV_IRQ_PART_OVERRIDES: dict[str, tuple[str, ...]] = {",
        ]
    )
    for pref, irqs in facts["fsdev_irq_part_overrides"].items():
        if len(irqs) == 1:
            lines.append(f'    "{pref}": ("{irqs[0]}",),')
        else:
            lines.append(f'    "{pref}": (')
            for irq in irqs:
                lines.append(f'        "{irq}",')
            lines.append("    ),")
    lines.extend(
        [
            "}",
            "",
            "FSDEV_IRQ_REMAP_OVERRIDES: dict[str, tuple[str, ...]] = {",
        ]
    )
    for fam, irqs in facts["fsdev_irq_remap_overrides"].items():
        if len(irqs) == 1:
            lines.append(f'    "{fam}": ("{irqs[0]}",),')
        else:
            lines.append(f'    "{fam}": (')
            for irq in irqs:
                lines.append(f'        "{irq}",')
            lines.append("    ),")
    lines.extend(
        [
            "}",
            "",
            "FSDEV_WAKEUP_IRQS: tuple[str, ...] = (",
        ]
    )
    for irq in facts["fsdev_wakeup_irqs"]:
        lines.append(f'    "{irq}",')
    lines.extend(
        [
            ")",
            "",
            "FSDEV_IRQ_FALLBACK_ORDER: tuple[tuple[str, ...], ...] = (",
        ]
    )
    for irqs in facts["fsdev_irq_fallback_order"]:
        if len(irqs) == 1:
            lines.append(f'    ("{irqs[0]}",),')
        else:
            lines.append("    (")
            for irq in irqs:
                lines.append(f'        "{irq}",')
            lines.append("    ),")
    lines.extend(
        [
            ")",
            "",
            "FSDEV_ALL_IRQS: frozenset[str] = frozenset(",
            "    {",
        ]
    )
    for irq in facts["fsdev_all_irqs"]:
        lines.append(f'        "{irq}",')
    lines.extend(
        [
            "    }",
            ")",
            "",
            "OTG_MAIN_IRQ_PREFIX_FAMILIES: frozenset[str] = frozenset(",
            "    {",
        ]
    )
    for fam in facts["otg_main_irq_prefix_families"]:
        lines.append(f'        "{fam}",')
    lines.extend(
        [
            "    }",
            ")",
            "",
            "OTG_PHY_PARAMETERS: dict[str, str] = {",
        ]
    )
    for key, val in facts["otg_phy_parameters"].items():
        lines.append(f'    "{key}": "{val}",')
    lines.extend(
        [
            "}",
            "",
            "OTG_ULPI_MODES: frozenset[str] = frozenset(",
            "    {",
        ]
    )
    for mode in facts["otg_ulpi_modes"]:
        lines.append(f'        "{mode}",')
    lines.extend(
        [
            "    }",
            ")",
            "",
            "OTG_EMBEDDED_HS_MODES: frozenset[str] = frozenset(",
            "    {",
        ]
    )
    for mode in facts["otg_embedded_hs_modes"]:
        lines.append(f'        "{mode}",')
    lines.extend(["    }", ")", ""])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """命令行入口：生成 `src/libxr/stm32_db_facts.py` 或在 `--check` 下校验无漂移。
    CLI entrypoint to generate `src/libxr/stm32_db_facts.py` or verify it with `--check`.
    """
    parser = argparse.ArgumentParser(
        description="Build src/libxr/stm32_db_facts.py from CubeMX db/mcu"
    )
    parser.add_argument("--cubemx-db", default="", help="Path to STM32CubeMX db/mcu directory")
    parser.add_argument("--output", default=DEFAULT_TARGET, help="Output Python module path")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify the output file matches regenerated content without writing",
    )
    args = parser.parse_args(argv)

    db_dir = os.path.abspath(args.cubemx_db) if args.cubemx_db else _default_cubemx_db()
    facts = extract_facts(db_dir)
    rendered = _render_module(facts)

    if args.check:
        if not os.path.isfile(args.output):
            print(f"Missing target file: {args.output}", file=sys.stderr)
            return 1
        with open(args.output, encoding="utf-8") as existing_file:
            existing = existing_file.read()
        if existing != rendered:
            diff = "".join(
                difflib.unified_diff(
                    existing.splitlines(keepends=True),
                    rendered.splitlines(keepends=True),
                    fromfile=args.output,
                    tofile="regenerated",
                )
            )
            print(diff, file=sys.stderr)
            return 1
        print(f"stm32_db_facts check passed against {db_dir}")
        return 0

    with open(args.output, "w", encoding="utf-8", newline="\n") as out_file:
        out_file.write(rendered)
    print(f"Wrote {args.output} from {db_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
