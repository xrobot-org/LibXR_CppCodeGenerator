"""从 ST STM32_open_pin_data 构建 STM32 引脚数据分片。
Build STM32 pin data shards from ST's STM32_open_pin_data.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

ST_NAMESPACE = "{http://dummy.com}"


def expand_group(stem: str) -> list[str]:
    """展开文件名中的分组：STM32F407I(E-G)Hx 对应 STM32F407IEHx 和 STM32F407IGHx。
    Expand the group in a file name: STM32F407I(E-G)Hx stands for STM32F407IEHx and
    STM32F407IGHx.
    """
    match = re.fullmatch(r"(.*?)\(([^)]+)\)(.*)", stem)
    if match is None:
        return [stem]
    return [
        match.group(1) + alternative + match.group(3) for alternative in match.group(2).split("-")
    ]


def read_st_part(path: Path) -> tuple[str, list[list]]:
    """读取一个 STM32 型号的 XML，返回封装名和引脚：[位置, 名称, 类型, [信号...], [GPIO 模式...]]。
    GPIO 模式取自 GPIO 信号的 IOModes（Input、Output、Analog、EVENTOUT、EXTI……），引脚没有
    GPIO 功能时为空。
    Read the XML of one STM32 part; return the package name and the pins as
    [position, name, type, [signals...], [GPIO modes...]]. The GPIO modes come from the IOModes
    of the GPIO signal (Input, Output, Analog, EVENTOUT, EXTI, ...) and are empty for a pin
    without a GPIO function.
    """
    root = ET.parse(path).getroot()
    pins = []
    for pin in root.findall(f"{ST_NAMESPACE}Pin"):
        signals = pin.findall(f"{ST_NAMESPACE}Signal")
        modes = next(
            (s.get("IOModes") for s in signals if s.get("Name") == "GPIO" and s.get("IOModes")), ""
        )
        pins.append(
            [
                pin.get("Position"),
                pin.get("Name"),
                pin.get("Type"),
                [signal.get("Name") for signal in signals],
                modes.split(",") if modes else [],
            ]
        )
    return root.get("Package"), pins


def stm32_shard(name: str) -> str:
    """一个 STM32 型号所属的数据分片（系列）：STM32H723VGTx 为 H7，STM32WBA52CGUx 为 WBA5。
    The data shard (series) of an STM32 part: H7 for STM32H723VGTx, WBA5 for STM32WBA52CGUx.
    """
    match = re.match(r"STM32([A-Z]+\d)", name)
    return match.group(1) if match else "OTHER"


def build_stm32(st_data: Path, commit: str | None = None) -> tuple[dict, dict[str, dict]]:
    """STM32 数据：索引（来源，以及型号到分片和引脚集的映射），和按系列分片、按内容去重的引脚集。
    读一个型号只需要索引和它所在的分片。
    The STM32 data: the index (the source, and a map from part to shard and pin set) and the pin
    sets, split into shards by series and deduplicated by content. Reading one part needs only
    the index and its shard.
    """
    if commit is None:
        commit = subprocess.run(
            ["git", "-C", str(st_data), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    parts: dict[str, list[str]] = {}
    shards: dict[str, dict] = {}
    holder: dict[str, str] = {}
    for path in sorted((st_data / "mcu").glob("*.xml")):
        package, pins = read_st_part(path)
        content = json.dumps([package, pins], separators=(",", ":"))
        key = hashlib.sha1(content.encode()).hexdigest()[:10]
        for name in expand_group(path.stem):
            # 内容相同的引脚集只存一份，放在第一个用到它的系列的分片里。
            # A pin set of the same content is stored once, in the shard of the first series that
            # uses it.
            shard = holder.setdefault(key, stm32_shard(name))
            shards.setdefault(shard, {})[key] = {"package": package, "pins": pins}
            parts[name] = [shard, key]
    index = {
        "source": {
            "vendor": "STMicroelectronics",
            "dataset": "STM32_open_pin_data",
            "url": "https://github.com/STMicroelectronics/STM32_open_pin_data",
            "commit": commit,
            "license": "BSD-3-Clause",
        },
        "parts": parts,
    }
    return index, shards
