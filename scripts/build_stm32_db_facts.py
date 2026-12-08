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
import importlib.util
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from typing import TypeVar

_T = TypeVar("_T")

DEFAULT_TARGET = os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
    "src",
    "libxr",
    "stm32_db_facts.py",
)

# 历史 HAL/CubeMX PHY 参数别名：优先级高于通用名称猜测（例如 PCD_PHY_UTMI 必须为 EMBEDDED_HS）。
_LEGACY_OTG_PHY_PARAMETERS = {
    "PCD_PHY_ULPI": "ULPI",
    "PCD_PHY_UTMI": "EMBEDDED_HS",
}
_LEGACY_OTG_EMBEDDED_HS_MODES = ("OTG/Dual-Role-Device-HS",)
_LEGACY_FSDEV_WAKEUP_IRQS = ("USB_WKUP_IRQn",)
_PORT_GPIO_IRQ_RE = re.compile(r"GPIO([A-Z])_IRQn")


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


def _normalize_core_context(core_text: str) -> str:
    """把 MCU XML 的 `<Core>` 文本（如 `ARM Cortex-M0+`）归一化为 `CORTEXM0PLUS`。
    Normalize an MCU XML `<Core>` label (e.g. `ARM Cortex-M0+`) into `CORTEXM0PLUS`.
    """
    cleaned = re.sub(r"^(?:ARM\s+)", "", core_text.strip(), flags=re.IGNORECASE)
    return re.sub(r"[-_\s]+", "", cleaned).replace("+", "PLUS").upper()


def _classify_exti_irqs(irqs: set[str]) -> str | None:
    """把 NVIC 中的 EXTI/GPIO 引脚中断集合归为支持的分线规则，其余专用双区格式返回 None。
    Classify NVIC EXTI/GPIO pin IRQ names into a supported scheme, or None for bespoke ones.
    """
    if "EXTI0_1_IRQn" in irqs and "EXTI2_3_IRQn" in irqs and "EXTI4_15_IRQn" in irqs:
        return "shared_0_1_2_3_4_15"
    if "EXTI1_0_IRQn" in irqs and "EXTI3_2_IRQn" in irqs and "EXTI15_4_IRQn" in irqs:
        return "grouped_1_0_3_2_15_4"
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


def _clean_ref_name(ref_name: str) -> str:
    """去掉 RefName 中括号及之后的封装变体后缀，保留可安全前缀比较的主干。
    Strip parenthesized density/variant suffixes from RefName for safe prefix grouping.
    """
    return re.sub(r"\(.*", "", ref_name).upper()


def _minimal_safe_prefixes(
    target_refs: list[str], conflicting_refs: list[str], min_len: int = 8
) -> list[str]:
    """为目标型号集合生成最短且不与冲突型号重叠的前缀；冲突时自动加长拆分直到零碰撞。
    Compute minimal non-overlapping prefixes for target_refs against conflicting_refs, refining
    any colliding prefix until every conflicting part is excluded.
    """
    cleaned_targets = sorted({_clean_ref_name(r) for r in target_refs})
    cleaned_conflicts = sorted({_clean_ref_name(r) for r in conflicting_refs})

    def _split(group: list[str], length: int) -> list[str]:
        """按长度 length 切分并检查碰撞，碰撞时递增长度继续细分。
        Group parts by prefix of `length` and split any bucket that matches conflicting_refs.
        """
        buckets: dict[str, list[str]] = defaultdict(list)
        for item in group:
            buckets[item[:length]].append(item)

        prefixes: list[str] = []
        for pref in sorted(buckets):
            items = buckets[pref]
            has_conflict = any(conf.startswith(pref) for conf in cleaned_conflicts)
            if not has_conflict:
                common = os.path.commonprefix(items)
                if len(common) > length:
                    refined = common[: min(len(common), 9)]
                    if not any(conf.startswith(refined) for conf in cleaned_conflicts):
                        pref = refined
                prefixes.append(pref)
                continue
            if all(len(item) <= length for item in items):
                if pref in cleaned_conflicts:
                    raise ValueError(f"Unresolvable part prefix conflict on {pref}")
                prefixes.append(pref)
                continue
            prefixes.extend(_split(items, length + 1))
        return prefixes

    return _split(cleaned_targets, min_len)


def _sorted_part_overrides(overrides: dict[str, _T]) -> dict[str, _T]:
    """按前缀最长优先（同长度字典序）排序型号前缀特例表，使表顺序与运行时查找一致。
    Sort part-prefix overrides longest-prefix-first with lexicographical tie-breaking so
    table iteration order matches runtime lookup order.
    """
    return {prefix: overrides[prefix] for prefix in sorted(overrides, key=lambda p: (-len(p), p))}


def _build_part_overrides(entries: list[tuple[str, object]], dominant: object) -> dict[str, object]:
    """提取偏离家族众数 `dominant` 的子型号前缀表，并回放全家族所有型号验证零误匹配。
    Build part-prefix overrides for entries differing from `dominant`, then verify every entry
    in the family resolves to its exact value.
    """
    if len(entries) <= 1:
        return {}
    by_value: dict[object, list[str]] = defaultdict(list)
    for ref, val in entries:
        by_value[val].append(ref)

    overrides: dict[str, object] = {}
    for val, refs in sorted(by_value.items(), key=lambda kv: str(kv[0])):
        if val == dominant:
            continue
        other_refs = [r for other_val, rlist in by_value.items() if other_val != val for r in rlist]
        for prefix in _minimal_safe_prefixes(refs, other_refs):
            overrides[prefix] = val

    ordered = _sorted_part_overrides(overrides)
    for ref, expected in entries:
        cleaned = _clean_ref_name(ref)
        matched = next((ordered[p] for p in ordered if cleaned.startswith(p)), dominant)
        if matched != expected:
            raise ValueError(
                f"Prefix override replay mismatch for {ref}: expected {expected!r}, got {matched!r}"
            )
    return ordered


def _classify_phy_enum(value: str) -> str:
    """把 CubeMX `phy_itface` 枚举值映射到 `STM32USBOtgDevice::Phy` 枚举名。
    Map a CubeMX `phy_itface` value to its `STM32USBOtgDevice::Phy` enumerator name.
    """
    if value in _LEGACY_OTG_PHY_PARAMETERS:
        return _LEGACY_OTG_PHY_PARAMETERS[value]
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
    otg_phy_params: dict[str, str] = {}
    otg_ulpi_modes: set[str] = set()
    otg_embedded_hs_modes: set[str] = set(_LEGACY_OTG_EMBEDDED_HS_MODES)

    usb_ip_paths = sorted(glob.glob(os.path.join(ip_dir, "USB*_Modes.xml")))
    if not usb_ip_paths:
        raise ValueError(f"No CubeMX USB*_Modes.xml files found in {ip_dir}")

    for path in usb_ip_paths:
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

    # 显式旧版 HAL/CubeMX PHY 别名最后覆盖合并，保证不被 XML 名称启发式降级。
    for key, val in _LEGACY_OTG_PHY_PARAMETERS.items():
        otg_phy_params[key] = val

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
    if not nvic_map:
        raise ValueError(f"No CubeMX NVIC XML files found in {ip_dir}")
    drd_ip_versions = usb_ip_info["drd_ip_versions"]

    family_exti_counts: dict[str, Counter[str]] = defaultdict(Counter)
    family_exti_entries: dict[str, list[tuple[str, str]]] = defaultdict(list)
    family_context_exti: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    family_port_gpio_ports: dict[str, set[str]] = defaultdict(set)

    usb_drd_families: set[str] = set()
    family_fsdev_irqs: dict[str, list[tuple[str, tuple[str, ...]]]] = defaultdict(list)
    fsdev_remap_overrides: dict[str, tuple[str, ...]] = {}
    fsdev_wakeup_irqs: set[str] = set(_LEGACY_FSDEV_WAKEUP_IRQS)
    otg_prefix_families: set[str] = set()

    mcu_paths = sorted(glob.glob(os.path.join(db_mcu_dir, "STM32*.xml")))
    if not mcu_paths:
        raise ValueError(f"No CubeMX STM32*.xml files found in {db_mcu_dir}")

    for mcu_path in mcu_paths:
        root = ET.parse(mcu_path).getroot()
        family = root.attrib.get("Family", "").strip()
        ref_name = root.attrib.get("RefName", "").strip()
        if not family or not ref_name:
            continue

        cores = [
            _normalize_core_context(elem.text or "")
            for elem in root
            if _local_tag(elem) == "Core" and (elem.text or "").strip()
        ]
        ips = [
            (elem.attrib.get("Name", ""), elem.attrib.get("Version", ""))
            for elem in root
            if _local_tag(elem) == "IP"
        ]
        ip_names = {name for name, _ in ips}
        has_ucpd = any(name.startswith("UCPD") for name in ip_names)

        nvic_entries = sorted((name, ver) for name, ver in ips if name.startswith("NVIC"))
        combined_irqs: set[str] = set()
        primary_irqs: set[str] = set()
        core_schemes: dict[str, str] = {}
        for idx, (nvic_name, nvic_ver) in enumerate(nvic_entries):
            irqs = nvic_map.get((nvic_name, nvic_ver), set())
            if not primary_irqs:
                primary_irqs = irqs
            combined_irqs |= irqs
            scheme = _classify_exti_irqs(irqs)
            if scheme is not None and len(nvic_entries) > 1 and idx < len(cores):
                core_schemes[cores[idx]] = scheme

        primary_scheme = _classify_exti_irqs(primary_irqs)
        if primary_scheme is not None:
            family_exti_counts[family][primary_scheme] += 1
            family_exti_entries[family].append((ref_name, primary_scheme))
            if primary_scheme == "port_gpio":
                for irq in combined_irqs:
                    match = _PORT_GPIO_IRQ_RE.fullmatch(irq)
                    if match is not None:
                        family_port_gpio_ports[family].add(match.group(1))
        # 仅当同一颗芯片内部不同核使用了不同 EXTI 分线方案（如 STM32WL55 CM4 vs CM0+）时记录上下文特例；
        # 单核双 NVIC（如 STM32H7R/H7S）归入型号前缀特例，不进入上下文表。
        if len(set(core_schemes.values())) > 1:
            for core_name, scheme in core_schemes.items():
                family_context_exti[(family, core_name)][scheme] += 1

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

    # EXTI：计算家族主方案、安全不重叠的子型号前缀特例与异核上下文特例（如 STM32WL CM0+）。
    if not family_exti_counts:
        raise ValueError(f"No valid STM32 MCU XML definitions parsed from {db_mcu_dir}")
    exti_scheme_by_family: dict[str, str] = {}
    exti_scheme_part_overrides: dict[str, str] = {}
    for family, counts in sorted(family_exti_counts.items()):
        dominant, _ = counts.most_common(1)[0]
        exti_scheme_by_family[family] = dominant
        part_overrides = _build_part_overrides(family_exti_entries[family], dominant)
        for prefix, scheme in part_overrides.items():
            exti_scheme_part_overrides[prefix] = str(scheme)

    exti_scheme_by_family_context: dict[tuple[str, str], str] = {}
    for (family, core_name), counts in sorted(family_context_exti.items()):
        scheme, _ = counts.most_common(1)[0]
        if scheme != exti_scheme_by_family.get(family):
            exti_scheme_by_family_context[(family, core_name)] = scheme

    # FSDEV：按家族众数得 FSDEV_IRQ_BY_FAMILY，少数分支按零碰撞验证后抽为特例前缀表。
    fsdev_irq_by_family: dict[str, tuple[str, ...]] = {}
    fsdev_irq_part_overrides: dict[str, tuple[str, ...]] = {}
    for family, entries in sorted(family_fsdev_irqs.items()):
        line_counts = Counter(lines for _, lines in entries)
        dominant, _ = line_counts.most_common(1)[0]
        fsdev_irq_by_family[family] = dominant
        overrides = _build_part_overrides(entries, dominant)
        for prefix, lines in overrides.items():
            fsdev_irq_part_overrides[prefix] = lines  # type: ignore[assignment]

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

    port_gpio_ports_by_family = {
        fam: tuple(sorted(ports))
        for fam, ports in sorted(family_port_gpio_ports.items())
        if exti_scheme_by_family.get(fam) == "port_gpio" and ports
    }

    return {
        "exti_scheme_by_family": exti_scheme_by_family,
        "exti_scheme_by_family_context": exti_scheme_by_family_context,
        "exti_scheme_part_overrides": _sorted_part_overrides(exti_scheme_part_overrides),
        "port_gpio_ports_by_family": port_gpio_ports_by_family,
        "usb_drd_families": tuple(sorted(usb_drd_families)),
        "fsdev_irq_by_family": fsdev_irq_by_family,
        "fsdev_irq_part_overrides": _sorted_part_overrides(fsdev_irq_part_overrides),
        "fsdev_irq_remap_overrides": dict(sorted(fsdev_remap_overrides.items())),
        "fsdev_wakeup_irqs": tuple(sorted(fsdev_wakeup_irqs)),
        "fsdev_irq_fallback_order": fsdev_irq_fallback_order,
        "fsdev_all_irqs": fsdev_all_irqs,
        "otg_main_irq_prefix_families": tuple(sorted(otg_prefix_families)),
        "otg_phy_parameters": dict(sorted(usb_ip_info["otg_phy_params"].items())),
        "otg_ulpi_modes": usb_ip_info["otg_ulpi_modes"],
        "otg_embedded_hs_modes": usb_ip_info["otg_embedded_hs_modes"],
    }


def _load_bundled_baseline():
    """加载当前内置 `src/libxr/stm32_db_facts.py` 作为基线覆盖下限（不存在时返回 None）。
    Load the bundled `src/libxr/stm32_db_facts.py` module as a monotonic coverage baseline.
    """
    if not os.path.isfile(DEFAULT_TARGET):
        return None
    spec = importlib.util.spec_from_file_location("_stm32_db_facts_baseline", DEFAULT_TARGET)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _validate_full_db_coverage(facts: dict, db_mcu_dir: str) -> None:
    """校验提取结果是否覆盖完整 STM32CubeMX `db/mcu`，防止局部或不完整库覆盖内置事实表。
    Verify extracted tables cover a complete STM32CubeMX `db/mcu` before overwriting
    the bundled facts module.
    """
    schemes = set(facts["exti_scheme_by_family"].values())
    required_schemes = {"port_gpio", "shared_0_1_2_3_4_15", "per_line", "split_5_9_10_15"}
    missing_schemes = sorted(required_schemes - schemes)
    required_families = {"STM32F4", "STM32H5", "STM32WB0", "STM32WL"}
    missing_families = sorted(required_families - set(facts["exti_scheme_by_family"]))
    missing_usb = [
        name
        for name in (
            "usb_drd_families",
            "fsdev_irq_by_family",
            "fsdev_irq_part_overrides",
            "fsdev_irq_remap_overrides",
            "fsdev_wakeup_irqs",
            "fsdev_irq_fallback_order",
            "fsdev_all_irqs",
            "otg_main_irq_prefix_families",
            "otg_phy_parameters",
            "otg_ulpi_modes",
            "otg_embedded_hs_modes",
        )
        if not facts[name]
    ]
    missing_port_gpio_ports = sorted(
        fam
        for fam, sch in facts["exti_scheme_by_family"].items()
        if sch == "port_gpio" and not facts["port_gpio_ports_by_family"].get(fam)
    )
    has_wl_ctx = ("STM32WL", "CORTEXM0PLUS") in facts["exti_scheme_by_family_context"]
    baseline_regressions: dict[str, list] = {}
    baseline = _load_bundled_baseline()
    if baseline is not None:
        comparisons = (
            ("EXTI_SCHEME_BY_FAMILY", "exti_scheme_by_family"),
            ("EXTI_SCHEME_BY_FAMILY_CONTEXT", "exti_scheme_by_family_context"),
            ("EXTI_SCHEME_PART_OVERRIDES", "exti_scheme_part_overrides"),
            ("PORT_GPIO_PORTS_BY_FAMILY", "port_gpio_ports_by_family"),
            ("USB_DRD_FAMILIES", "usb_drd_families"),
            ("FSDEV_IRQ_BY_FAMILY", "fsdev_irq_by_family"),
            ("FSDEV_IRQ_PART_OVERRIDES", "fsdev_irq_part_overrides"),
            ("FSDEV_IRQ_REMAP_OVERRIDES", "fsdev_irq_remap_overrides"),
            ("FSDEV_WAKEUP_IRQS", "fsdev_wakeup_irqs"),
            ("FSDEV_IRQ_FALLBACK_ORDER", "fsdev_irq_fallback_order"),
            ("FSDEV_ALL_IRQS", "fsdev_all_irqs"),
            ("OTG_MAIN_IRQ_PREFIX_FAMILIES", "otg_main_irq_prefix_families"),
            ("OTG_PHY_PARAMETERS", "otg_phy_parameters"),
            ("OTG_ULPI_MODES", "otg_ulpi_modes"),
            ("OTG_EMBEDDED_HS_MODES", "otg_embedded_hs_modes"),
        )
        for attr, key in comparisons:
            missing_keys = sorted(set(getattr(baseline, attr, ())) - set(facts[key]), key=str)
            if missing_keys:
                baseline_regressions[attr] = missing_keys
    if (
        missing_schemes
        or missing_families
        or missing_port_gpio_ports
        or missing_usb
        or not has_wl_ctx
        or baseline_regressions
    ):
        raise ValueError(
            f"Incomplete CubeMX db/mcu directory {db_mcu_dir}: "
            f"missing_schemes={missing_schemes}, missing_families={missing_families}, "
            f"missing_port_gpio_ports={missing_port_gpio_ports}, "
            f"wl_cm0plus_ctx={has_wl_ctx}, empty_usb_tables={missing_usb}, "
            f"baseline_regressions={baseline_regressions}"
        )


def _targets_bundled_module(output_path: str) -> bool:
    """判断输出路径（含符号链接、硬链接、相对或大小写别名）是否指向内置事实表。
    Return True when `output_path` (including symlinks, hardlinks, and path aliases) resolves
    to `DEFAULT_TARGET`.
    """
    out_real = os.path.realpath(output_path)
    target_real = os.path.realpath(DEFAULT_TARGET)
    if out_real == target_real or os.path.normcase(out_real) == os.path.normcase(target_real):
        return True
    if os.path.exists(output_path) and os.path.exists(DEFAULT_TARGET):
        return os.path.samefile(output_path, DEFAULT_TARGET)
    return False


def _render_module(facts: dict) -> str:
    """将提取结果渲染为符合 Ruff 规范的纯静态只读 Python 模块文本。
    Render extracted fact tables into a deterministic, Ruff-compliant read-only Python module.
    """
    lines: list[str] = [
        '"""由 `scripts/build_stm32_db_facts.py` 从 STM32CubeMX `db/mcu` 提取的窄静态只读事实表。',
        "Narrow read-only static fact tables extracted from STM32CubeMX `db/mcu` by",
        "`scripts/build_stm32_db_facts.py`.",
        "",
        "覆盖两类纯事实查表，替代分散的芯片系列 if/elif 判断：",
        "1. EXTI 引脚外部中断线向量规则（含异核双核如 STM32WL5x CM0+）；",
        "2. USB（FSDEV / USB_DRD_FS / OTG）硬件实例、NVIC 中断向量与 OTG PHY 别名。",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "import re",
        "from collections.abc import Mapping",
        "from types import MappingProxyType",
        "",
        "# 1. EXTI 引脚外部中断映射表（按 CubeMX 系列、上下文与特例型号前缀）",
        "EXTI_SCHEME_BY_FAMILY: MappingProxyType[str, str] = MappingProxyType(",
        "    {",
    ]
    for fam, sch in facts["exti_scheme_by_family"].items():
        lines.append(f'        "{fam}": "{sch}",')
    lines.extend(
        [
            "    }",
            ")",
            "",
            "EXTI_SCHEME_BY_FAMILY_CONTEXT: MappingProxyType[tuple[str, str], str] = MappingProxyType(",
            "    {",
        ]
    )
    for (fam, ctx), sch in facts["exti_scheme_by_family_context"].items():
        lines.append(f'        ("{fam}", "{ctx}"): "{sch}",')
    lines.extend(
        [
            "    }",
            ")",
            "",
            "EXTI_SCHEME_PART_OVERRIDES: MappingProxyType[str, str] = MappingProxyType(",
            "    {",
        ]
    )
    for pref, sch in facts["exti_scheme_part_overrides"].items():
        lines.append(f'        "{pref}": "{sch}",')
    lines.extend(
        [
            "    }",
            ")",
            "",
            "PORT_GPIO_PORTS_BY_FAMILY: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(",
            "    {",
        ]
    )
    for fam, ports in facts["port_gpio_ports_by_family"].items():
        ports_repr = ", ".join(f'"{p}"' for p in ports)
        if len(ports) == 1:
            ports_repr += ","
        lines.append(f'        "{fam}": ({ports_repr}),')
    lines.extend(
        [
            "    }",
            ")",
            "",
            "",
            "def _normalize_exti_context(context: str) -> str:",
            '    """把调用方传入的核上下文（如 CortexM0+、CM0+、CM0PLUS）归一化为 CORTEXM0PLUS。',
            "    Normalize caller core context names (e.g. CortexM0+, CM0PLUS) to CORTEXM0PLUS.",
            '    """',
            '    cleaned = re.sub(r"[^A-Za-z0-9+]", "", context.strip()).replace("+", "PLUS").upper()',
            '    if cleaned.startswith("CM") and cleaned[2:]:',
            '        return f"CORTEXM{cleaned[2:]}"',
            "    return cleaned",
            "",
            "",
            'def _resolve_exti_family(mcu_family: str, mcu_type: str = "") -> str:',
            '    """结合型号前缀收窄宽泛或缺失的系列名（如 STM32WL + STM32WL4* -> STM32WL4）。',
            "    Resolve/narrow a missing or broad MCU family from known EXTI family prefixes in `mcu_type`.",
            '    """',
            "    family = mcu_family.upper()",
            "    part = mcu_type.upper()",
            "    if part:",
            "        for fam in sorted(EXTI_SCHEME_BY_FAMILY, key=lambda f: (-len(f), f)):",
            "            if part.startswith(fam) and (not family or len(fam) > len(family)):",
            "                family = fam",
            "                break",
            "    return family",
            "",
            "",
            'def exti_scheme(mcu_family: str, mcu_type: str = "", context: str = "") -> str:',
            '    """按上下文、型号前缀和系列查表返回 EXTI 向量分组规则。',
            "    Look up the EXTI vector grouping scheme by context, part prefix, and MCU family.",
            '    """',
            "    family = _resolve_exti_family(mcu_family, mcu_type)",
            "    part = mcu_type.upper()",
            "    if context:",
            "        norm_ctx = _normalize_exti_context(context)",
            "        if (family, norm_ctx) in EXTI_SCHEME_BY_FAMILY_CONTEXT:",
            "            return EXTI_SCHEME_BY_FAMILY_CONTEXT[(family, norm_ctx)]",
            "    for prefix in sorted(EXTI_SCHEME_PART_OVERRIDES, key=lambda p: (-len(p), p)):",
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
            'def port_gpio_ports(mcu_family: str, mcu_type: str = "") -> tuple[str, ...]:',
            '    """按系列与型号前缀返回 `port_gpio` 家族支持端口级 EXTI 中断的端口字母元组。',
            "    Return the tuple of GPIO port letters with port-level EXTI IRQs for a `port_gpio` MCU.",
            '    """',
            "    family = _resolve_exti_family(mcu_family, mcu_type)",
            "    if family in PORT_GPIO_PORTS_BY_FAMILY:",
            "        return PORT_GPIO_PORTS_BY_FAMILY[family]",
            "    for fam, ports in PORT_GPIO_PORTS_BY_FAMILY.items():",
            "        if family.startswith(fam):",
            "            return ports",
            "    return ()",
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
            "FSDEV_IRQ_BY_FAMILY: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(",
            "    {",
        ]
    )
    for fam, irqs in facts["fsdev_irq_by_family"].items():
        if len(irqs) == 1:
            lines.append(f'        "{fam}": ("{irqs[0]}",),')
        else:
            lines.append(f'        "{fam}": (')
            for irq in irqs:
                lines.append(f'            "{irq}",')
            lines.append("        ),")
    lines.extend(
        [
            "    }",
            ")",
            "",
            "FSDEV_IRQ_PART_OVERRIDES: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(",
            "    {",
        ]
    )
    for pref, irqs in facts["fsdev_irq_part_overrides"].items():
        if len(irqs) == 1:
            lines.append(f'        "{pref}": ("{irqs[0]}",),')
        else:
            lines.append(f'        "{pref}": (')
            for irq in irqs:
                lines.append(f'            "{irq}",')
            lines.append("        ),")
    lines.extend(
        [
            "    }",
            ")",
            "",
            "",
            "def fsdev_part_override_irqs(",
            "    mcu: str,",
            "    overrides: Mapping[str, tuple[str, ...]] | None = None,",
            ") -> tuple[str, ...] | None:",
            '    """按最长前缀优先匹配型号专用的 FSDEV/DRD 中断向量列表，未命中返回 None。',
            "    Match part-specific FSDEV/DRD IRQ lines with longest-prefix-first lookup, or None.",
            '    """',
            "    table = FSDEV_IRQ_PART_OVERRIDES if overrides is None else overrides",
            "    part = mcu.upper()",
            "    for prefix in sorted(table, key=lambda p: (-len(p), p)):",
            "        if part.startswith(prefix):",
            "            return table[prefix]",
            "    return None",
            "",
            "",
            "FSDEV_IRQ_REMAP_OVERRIDES: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(",
            "    {",
        ]
    )
    for fam, irqs in facts["fsdev_irq_remap_overrides"].items():
        if len(irqs) == 1:
            lines.append(f'        "{fam}": ("{irqs[0]}",),')
        else:
            lines.append(f'        "{fam}": (')
            for irq in irqs:
                lines.append(f'            "{irq}",')
            lines.append("        ),")
    lines.extend(
        [
            "    }",
            ")",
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
            "OTG_PHY_PARAMETERS: MappingProxyType[str, str] = MappingProxyType(",
            "    {",
        ]
    )
    for key, val in facts["otg_phy_parameters"].items():
        lines.append(f'        "{key}": "{val}",')
    lines.extend(
        [
            "    }",
            ")",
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
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow synthetic/partial db subsets when writing to a non-default --output path",
    )
    args = parser.parse_args(argv)

    if args.allow_partial and _targets_bundled_module(args.output):
        raise ValueError("Refusing --allow-partial when targeting bundled stm32_db_facts.py")

    db_dir = os.path.abspath(args.cubemx_db) if args.cubemx_db else _default_cubemx_db()
    facts = extract_facts(db_dir)
    if not args.allow_partial:
        _validate_full_db_coverage(facts, db_dir)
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
