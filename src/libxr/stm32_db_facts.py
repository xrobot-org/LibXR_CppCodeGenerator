"""由 `scripts/build_stm32_db_facts.py` 从 STM32CubeMX `db/mcu` 提取的窄静态只读事实表。
Narrow read-only static fact tables extracted from STM32CubeMX `db/mcu` by
`scripts/build_stm32_db_facts.py`.

覆盖两类纯事实查表，替代分散的芯片系列 if/elif 判断：
1. EXTI 引脚外部中断线向量规则（含异核双核如 STM32WL5x CM0+）；
2. USB（FSDEV / USB_DRD_FS / OTG）硬件实例、NVIC 中断向量与 OTG PHY 别名。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType

# 1. EXTI 引脚外部中断映射表（按 CubeMX 系列、上下文与特例型号前缀）
EXTI_SCHEME_BY_FAMILY: MappingProxyType[str, str] = MappingProxyType(
    {
        "STM32C0": "shared_0_1_2_3_4_15",
        "STM32F0": "shared_0_1_2_3_4_15",
        "STM32F1": "split_5_9_10_15",
        "STM32F2": "split_5_9_10_15",
        "STM32F3": "split_5_9_10_15",
        "STM32F4": "split_5_9_10_15",
        "STM32F7": "split_5_9_10_15",
        "STM32G0": "shared_0_1_2_3_4_15",
        "STM32G4": "split_5_9_10_15",
        "STM32H5": "per_line",
        "STM32H7": "split_5_9_10_15",
        "STM32L0": "shared_0_1_2_3_4_15",
        "STM32L1": "split_5_9_10_15",
        "STM32L4": "split_5_9_10_15",
        "STM32L4+": "split_5_9_10_15",
        "STM32L5": "per_line",
        "STM32MP1": "per_line",
        "STM32N6": "per_line",
        "STM32U0": "shared_0_1_2_3_4_15",
        "STM32U3": "per_line",
        "STM32U5": "per_line",
        "STM32WB": "split_5_9_10_15",
        "STM32WB0": "port_gpio",
        "STM32WBA": "per_line",
        "STM32WL": "split_5_9_10_15",
        "STM32WL3": "port_gpio",
        "STM32WL4": "port_gpio",
    }
)

EXTI_SCHEME_BY_FAMILY_CONTEXT: MappingProxyType[tuple[str, str], str] = MappingProxyType(
    {
        ("STM32WL", "CORTEXM0PLUS"): "grouped_1_0_3_2_15_4",
    }
)

EXTI_SCHEME_PART_OVERRIDES: MappingProxyType[str, str] = MappingProxyType(
    {
        "STM32H7R": "per_line",
        "STM32H7S": "per_line",
    }
)

PORT_GPIO_PORTS_BY_FAMILY: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        "STM32WB0": ("A", "B"),
        "STM32WL3": ("A", "B"),
        "STM32WL4": ("A", "B", "C", "D"),
    }
)


def _normalize_exti_context(context: str) -> str:
    """把调用方传入的核上下文（如 CortexM0+、CM0+、CM0PLUS）归一化为 CORTEXM0PLUS。
    Normalize caller core context names (e.g. CortexM0+, CM0PLUS) to CORTEXM0PLUS.
    """
    cleaned = re.sub(r"[^A-Za-z0-9+]", "", context.strip()).replace("+", "PLUS").upper()
    if cleaned.startswith("CM") and cleaned[2:]:
        return f"CORTEXM{cleaned[2:]}"
    return cleaned


def _resolve_exti_family(mcu_family: str, mcu_type: str = "") -> str:
    """结合型号前缀收窄宽泛或缺失的系列名（如 STM32WL + STM32WL4* -> STM32WL4）。
    Resolve/narrow a missing or broad MCU family from known EXTI family prefixes in `mcu_type`.
    """
    family = mcu_family.upper()
    part = mcu_type.upper()
    if part:
        for fam in sorted(EXTI_SCHEME_BY_FAMILY, key=lambda f: (-len(f), f)):
            if part.startswith(fam) and (not family or len(fam) > len(family)):
                family = fam
                break
    return family


def exti_scheme(mcu_family: str, mcu_type: str = "", context: str = "") -> str:
    """按上下文、型号前缀和系列查表返回 EXTI 向量分组规则。
    Look up the EXTI vector grouping scheme by context, part prefix, and MCU family.
    """
    family = _resolve_exti_family(mcu_family, mcu_type)
    part = mcu_type.upper()
    if context:
        norm_ctx = _normalize_exti_context(context)
        if (family, norm_ctx) in EXTI_SCHEME_BY_FAMILY_CONTEXT:
            return EXTI_SCHEME_BY_FAMILY_CONTEXT[(family, norm_ctx)]
    for prefix in sorted(EXTI_SCHEME_PART_OVERRIDES, key=lambda p: (-len(p), p)):
        if part.startswith(prefix):
            return EXTI_SCHEME_PART_OVERRIDES[prefix]
    if family in EXTI_SCHEME_BY_FAMILY:
        return EXTI_SCHEME_BY_FAMILY[family]
    for fam, scheme in EXTI_SCHEME_BY_FAMILY.items():
        if scheme == "port_gpio" and family.startswith(fam):
            return scheme
    return "split_5_9_10_15"


def port_gpio_ports(mcu_family: str, mcu_type: str = "") -> tuple[str, ...]:
    """按系列与型号前缀返回 `port_gpio` 家族支持端口级 EXTI 中断的端口字母元组。
    Return the tuple of GPIO port letters with port-level EXTI IRQs for a `port_gpio` MCU.
    """
    family = _resolve_exti_family(mcu_family, mcu_type)
    if family in PORT_GPIO_PORTS_BY_FAMILY:
        return PORT_GPIO_PORTS_BY_FAMILY[family]
    for fam, ports in PORT_GPIO_PORTS_BY_FAMILY.items():
        if family.startswith(fam):
            return ports
    return ()


# 2. USB (FSDEV / USB_DRD_FS / OTG) 窄事实表
USB_DRD_FAMILIES: frozenset[str] = frozenset(
    {
        "STM32C0",
        "STM32G0",
        "STM32H5",
        "STM32U0",
        "STM32U3",
        "STM32U5",
        "STM32WBA",
    }
)

FSDEV_IRQ_BY_FAMILY: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        "STM32C0": ("USB_DRD_FS_IRQn",),
        "STM32F0": ("USB_IRQn",),
        "STM32F1": (
            "USB_LP_CAN1_RX0_IRQn",
            "USB_HP_CAN1_TX_IRQn",
        ),
        "STM32F3": (
            "USB_LP_CAN_RX0_IRQn",
            "USB_HP_CAN_TX_IRQn",
        ),
        "STM32G0": ("USB_UCPD1_2_IRQn",),
        "STM32G4": (
            "USB_LP_IRQn",
            "USB_HP_IRQn",
        ),
        "STM32H5": ("USB_DRD_FS_IRQn",),
        "STM32L0": ("USB_IRQn",),
        "STM32L1": (
            "USB_LP_IRQn",
            "USB_HP_IRQn",
        ),
        "STM32L4": ("USB_IRQn",),
        "STM32L5": ("USB_FS_IRQn",),
        "STM32U0": ("USB_DRD_FS_IRQn",),
        "STM32U3": ("USB_FS_IRQn",),
        "STM32U5": ("USB_IRQn",),
        "STM32WB": (
            "USB_LP_IRQn",
            "USB_HP_IRQn",
        ),
        "STM32WBA": ("USB_DRD_FS_IRQn",),
    }
)

FSDEV_IRQ_PART_OVERRIDES: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        "STM32F373": (
            "USB_LP_IRQn",
            "USB_HP_IRQn",
        ),
        "STM32G0B0": ("USB_IRQn",),
    }
)


def fsdev_part_override_irqs(
    mcu: str,
    overrides: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[str, ...] | None:
    """按最长前缀优先匹配型号专用的 FSDEV/DRD 中断向量列表，未命中返回 None。
    Match part-specific FSDEV/DRD IRQ lines with longest-prefix-first lookup, or None.
    """
    table = FSDEV_IRQ_PART_OVERRIDES if overrides is None else overrides
    part = mcu.upper()
    for prefix in sorted(table, key=lambda p: (-len(p), p)):
        if part.startswith(prefix):
            return table[prefix]
    return None


FSDEV_IRQ_REMAP_OVERRIDES: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        "STM32F3": (
            "USB_LP_IRQn",
            "USB_HP_IRQn",
        ),
    }
)

FSDEV_WAKEUP_IRQS: tuple[str, ...] = (
    "USBWakeUp_IRQn",
    "USBWakeUp_RMP_IRQn",
    "USB_FS_WKUP_IRQn",
    "USB_WKUP_IRQn",
)

FSDEV_IRQ_FALLBACK_ORDER: tuple[tuple[str, ...], ...] = (
    (
        "USB_LP_CAN1_RX0_IRQn",
        "USB_HP_CAN1_TX_IRQn",
    ),
    (
        "USB_LP_CAN_RX0_IRQn",
        "USB_HP_CAN_TX_IRQn",
    ),
    (
        "USB_LP_IRQn",
        "USB_HP_IRQn",
    ),
    ("USB_UCPD1_2_IRQn",),
    ("USB_FS_IRQn",),
    ("USB_DRD_FS_IRQn",),
    ("USB_IRQn",),
)

FSDEV_ALL_IRQS: frozenset[str] = frozenset(
    {
        "USBWakeUp_IRQn",
        "USBWakeUp_RMP_IRQn",
        "USB_DRD_FS_IRQn",
        "USB_FS_IRQn",
        "USB_FS_WKUP_IRQn",
        "USB_HP_CAN1_TX_IRQn",
        "USB_HP_CAN_TX_IRQn",
        "USB_HP_IRQn",
        "USB_IRQn",
        "USB_LP_CAN1_RX0_IRQn",
        "USB_LP_CAN_RX0_IRQn",
        "USB_LP_IRQn",
        "USB_UCPD1_2_IRQn",
        "USB_WKUP_IRQn",
    }
)

OTG_MAIN_IRQ_PREFIX_FAMILIES: frozenset[str] = frozenset(
    {
        "STM32WBA",
    }
)

OTG_PHY_PARAMETERS: MappingProxyType[str, str] = MappingProxyType(
    {
        "PCD_HS_PHY_EMBEDDED": "EMBEDDED_HS",
        "PCD_PHY_EMBEDDED": "EMBEDDED_FS",
        "PCD_PHY_ULPI": "ULPI",
        "PCD_PHY_UTMI": "EMBEDDED_HS",
        "USB_OTG_EMBEDDED_PHY": "EMBEDDED_FS",
        "USB_OTG_HS_EMBEDDED_PHY": "EMBEDDED_HS",
        "USB_OTG_ULPI_PHY": "ULPI",
    }
)

OTG_ULPI_MODES: frozenset[str] = frozenset(
    {
        "Device_HS",
        "External_Phy_Device",
        "OTG/Dual_Role_Device_HS",
    }
)

OTG_EMBEDDED_HS_MODES: frozenset[str] = frozenset(
    {
        "Dual-Role-Device",
        "Dual_Role_Device",
        "Internal_Phy_Device",
        "OTG/Dual-Role-Device-HS",
        "OTG/Dual_Role_Device",
    }
)
