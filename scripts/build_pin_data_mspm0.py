"""从 TI SysConfig 与 MSPM0 SDK 构建 MSPM0 引脚数据与板子表。
Build MSPM0 pin data and board tables from TI SysConfig and MSPM0 SDK.
"""

from __future__ import annotations

import json
import re
from pathlib import Path


def family_prefixes(family: str) -> list[str]:
    """一个 SysConfig 器件族目录名覆盖的型号前缀：MSPM0G350X 为 MSPM0G350，
    MSPM0C1105_C1106 为 MSPM0C1105 和 MSPM0C1106。
    The model prefixes a SysConfig family directory covers: MSPM0G350 for MSPM0G350X,
    MSPM0C1105 and MSPM0C1106 for MSPM0C1105_C1106.
    """
    if family.endswith("X"):
        return [family[:-1]]
    first, *others = family.split("_")
    return [first] + [first[: len(first) - len(other)] + other for other in others]


def read_mspm0_family(path: Path) -> tuple[dict, dict[str, int]]:
    """读取一个 MSPM0 器件族的 JSON，返回其每个封装的引脚：
    [位置, 名称, 类型, PINCM, [[信号, 模式]...]]；以及每个外设实例的电源域编号（0 为 PD0，
    总线时钟是 ULPCLK；1 为 PD1，是 MCLK），UART0 -> 1。
    Read the JSON of one MSPM0 family; return the pins of each of its packages as
    [position, name, type, PINCM, [[signal, mode]...]], and the power domain number of each
    peripheral instance (0 is PD0, whose bus clock is ULPCLK; 1 is PD1, on MCLK), UART0 -> 1.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    muxes = {mux["devicePinID"]: mux["muxSetting"] for mux in data["muxes"]}
    signals = data["peripheralPins"]
    packages = {}
    for package in data["packages"].values():
        balls = {pin["devicePinID"]: pin["ball"] for pin in package["packagePin"]}
        pins = []
        for pin_id, pin in data["devicePins"].items():
            if pin_id not in balls:
                continue
            pincm = pin["attributes"].get("iomux_pincm", "")
            pins.append(
                [
                    balls[pin_id],
                    pin["name"],
                    pin["devicePinType"],
                    int(pincm) if pincm.isdigit() else None,
                    [
                        [
                            signals[setting["peripheralPinID"]]["name"],
                            int(setting["mode"]) if setting["mode"].isdigit() else setting["mode"],
                        ]
                        for setting in muxes.get(pin_id, [])
                    ],
                ]
            )
        pins.sort(key=lambda pin: (len(pin[0]), pin[0]))
        packages[package["name"]] = pins
    power_domains = {
        peripheral["name"]: attributes["POWER_DOMAIN_NUMBER"]
        for peripheral in data["peripherals"].values()
        if isinstance(attributes := peripheral.get("attributes", {}), dict)
        and isinstance(attributes.get("POWER_DOMAIN_NUMBER"), int)
    }
    return packages, power_domains


def read_mspm0_extras(path: Path) -> dict:
    """器件族 JSON 里 LibXR 的 UART 驱动要用的外设属性：UART Extend 实例（SYS_UARTADV，
    MSPM0_UART_EXTEND_INIT 的接收 DMA 需要它）和 FULL-DMA 通道数（DMA 的
    SYS_N_DMA_FULL_CHANNEL，接收 DMA 必须用编号小于它的通道）。
    The peripheral attributes of a family JSON that the LibXR UART driver needs: the UART
    Extend instances (SYS_UARTADV, which the receive DMA of MSPM0_UART_EXTEND_INIT requires)
    and the number of FULL-DMA channels (SYS_N_DMA_FULL_CHANNEL of the DMA; the receive DMA must
    use a channel below it).
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    extend, full_channels = [], None
    for peripheral in data["peripherals"].values():
        attributes = peripheral.get("attributes", {})
        if not isinstance(attributes, dict):
            continue
        if attributes.get("SYS_UARTADV") == "true":
            extend.append(peripheral["name"])
        if (
            peripheral["name"] == "DMA"
            and str(attributes.get("SYS_N_DMA_FULL_CHANNEL", "")).isdigit()
        ):
            full_channels = int(attributes["SYS_N_DMA_FULL_CHANNEL"])
    extras: dict = {"uart_extend": sorted(extend)}
    if full_channels is not None:
        extras["dma_full_channels"] = full_channels
    return extras


def build_mspm0(sysconfig: Path) -> dict:
    """MSPM0 数据：每个器件族的型号前缀、各封装的引脚和外设实例的电源域。
    The MSPM0 data: the model prefixes of each family, the pins of its packages and the power
    domain of each peripheral instance.
    """
    root = sysconfig / "dist" / "deviceData"
    families = {}
    for directory in sorted(root.glob("MSPM0*")):
        packages, power_domains = read_mspm0_family(directory / f"{directory.name}.json")
        families[directory.name] = {
            "prefixes": family_prefixes(directory.name),
            "packages": packages,
            "power_domains": power_domains,
            **read_mspm0_extras(directory / f"{directory.name}.json"),
        }
    version = (sysconfig / "dist" / "version.txt").read_text(encoding="utf-8").strip()
    return {
        "source": {
            "vendor": "Texas Instruments",
            "dataset": "SysConfig dist/deviceData",
            "version": version,
            "license": "TI limited license (TI devices only)",
        },
        "families": families,
    }


def read_boards(sdk: Path) -> dict:
    """MSPM0 SDK 的板子定义：板名（文件名）到器件和封装。
    The board definitions of the MSPM0 SDK: the board name (the file name) to its device and
    package.

    定义文件是带注释的 JSON，这里只取 gpn（器件）和 pkg（封装）两个字段。
    The definition files are JSON with comments; only gpn (the device) and pkg (the package) are
    read.
    """
    boards = {}
    for path in sorted((sdk / "source" / "ti" / "boards" / ".meta").glob("*.syscfg.json")):
        text = path.read_text(encoding="utf-8")
        device = re.search(r'"gpn":\s*"([^"]+)"', text)
        package = re.search(r'"pkg":\s*"([^"]+)"', text)
        if device and package:
            boards[path.name.removesuffix(".syscfg.json")] = {
                "device": device.group(1),
                "package": package.group(1),
            }
    return boards


def board_license(sdk: Path) -> str:
    """板子定义文件开头的版权和 BSD-3-Clause 许可证注释。
    The copyright and BSD-3-Clause license comment at the top of a board definition file.
    """
    path = next((sdk / "source" / "ti" / "boards" / ".meta").glob("*.syscfg.json"))
    text = path.read_text(encoding="utf-8")
    comment = text[: text.index("*/")]
    lines = [re.sub(r"^\s*/?\*+\$?\s?", "", line) for line in comment.splitlines()]
    return "\n".join(lines).strip() + "\n"
