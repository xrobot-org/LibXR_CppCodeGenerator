"""STM32 引脚布局与信号识别（libxr pins）。
STM32 pin layout and signal recognition (libxr pins).
"""

from __future__ import annotations

import gzip
import json
import re
from functools import cache
from typing import TYPE_CHECKING

from xr_syntax.i18n import tr

if TYPE_CHECKING:
    from libxr.pin_layout import PinLayout


@cache
def load_stm32_shard(shard: str) -> dict:
    """读取并缓存 STM32 的一个数据分片（一个系列的引脚集）。只读用到的分片，命令因此启动得快，
    占用的内存也小。
    Read and cache one data shard of the STM32 (the pin sets of a series). Only the shard in use
    is read, which keeps the command quick to start and its memory small.
    """
    from libxr import pin_layout

    with gzip.open(pin_layout.DATA / f"stm32-{shard}.json.gz", "rt", encoding="utf-8") as file:
        return json.load(file)


def stm32_candidates(model: str) -> list[str]:
    """型号在 ST 数据中可能的写法：原样，以及把温度等级数字换成 X（STM32H723VGT6 为
    STM32H723VGTX）。
    The ways a model may be written in ST's data: as it is, and with the temperature digit
    replaced by X (STM32H723VGTX for STM32H723VGT6).
    """
    candidates = [model]
    match = re.fullmatch(r"(.*?[A-Z])[0-9]([A-Z]*)", model)
    if match:
        candidates.append(f"{match.group(1)}X{match.group(2)}")
    return candidates


def layout_stm32(model: str, package: str | None) -> PinLayout:
    """STM32 型号的布局。封装包含在型号中，给出的 package 必须与之相同。
    The layout of an STM32 model. The package is part of the model; a given package must be the
    same.
    """
    from libxr import pin_layout

    data = pin_layout.load_data("stm32")
    by_upper = {name.upper(): name for name in data["parts"]}
    for candidate in stm32_candidates(model):
        if candidate in by_upper:
            part = by_upper[candidate]
            break
    else:
        near = sorted(name for name in by_upper.values() if name.upper().startswith(model[:10]))
        hint = tr(f"; similar: {', '.join(near[:5])}", f"；相近的有：{'、'.join(near[:5])}")
        raise ValueError(
            tr(f"Unknown STM32 model: {model}", f"未知的 STM32 型号：{model}")
            + (hint if near else "")
        )
    shard, key = data["parts"][part]
    found = load_stm32_shard(shard)[key]
    if package is not None and package.upper() != found["package"].upper():
        raise ValueError(
            tr(
                f"{model} comes in {found['package']}, not {package}; the package is part of "
                "the STM32 model",
                f"{model} 的封装是 {found['package']}，不是 {package}；STM32 的封装由型号决定",
            )
        )
    pins = [
        pin_layout.Pin(position, name, kind, signals, {"gpio_modes": modes} if modes else {})
        for position, name, kind, signals, modes in found["pins"]
    ]
    return pin_layout.PinLayout("stm32", model, part, found["package"], data["source"], pins)


def recognize_stm32(signal: str) -> tuple[str, str, str] | None:
    """识别 ST 的信号名：返回外设实例、外设类型和功能，不是外设信号（GPIO）时返回 None。
    Recognize an ST signal name: return the peripheral instance, the peripheral kind and the
    function, or None when the signal is not a peripheral's (GPIO).

    名字是 <实例>_<功能>：USART1_TX 为 USART1、USART、TX。类型是实例去掉末尾的数字（I2C2 为
    I2C）。USB_OTG_HS_DM、USB_DRD_FS_DP 和 OCTOSPIM_P1_IO2 的实例有多段，单独处理。识别只看
    名字，不依赖 LibXR 是否有对应的外设。
    A name is <instance>_<function>: USART1_TX is USART1, USART, TX. The kind is the instance
    without its trailing digits (I2C for I2C2). The instances of USB_OTG_HS_DM, USB_DRD_FS_DP and
    OCTOSPIM_P1_IO2 have several parts and are handled separately. Recognition looks at the name
    only, whether or not LibXR has a matching peripheral.
    """
    match = re.fullmatch(r"(USB\d*_OTG|USB_DRD)_([A-Z]+)_(.+)", signal)
    if match:
        kind = "USB_OTG" if match.group(1).endswith("_OTG") else match.group(1)
        return f"{match.group(1)}_{match.group(2)}", kind, match.group(3)
    match = re.fullmatch(r"(OCTOSPIM)_(P\d+)_(.+)", signal)
    if match:
        return f"{match.group(1)}_{match.group(2)}", match.group(1), match.group(3)
    match = re.fullmatch(r"([A-Za-z0-9]+?)_(.+)", signal)
    if match is not None:
        return match.group(1), re.sub(r"\d+$", "", match.group(1)), match.group(2)
    # 没有下划线的信号（CEC、BOOT0、AUDIOCLK）自己就是实例和功能；GPIO 只是引脚的普通用法。
    # A signal without an underscore (CEC, BOOT0, AUDIOCLK) is its own instance and function;
    # GPIO is only the plain use of the pin.
    if signal == "GPIO":
        return None
    return signal, re.sub(r"\d+$", "", signal), signal
