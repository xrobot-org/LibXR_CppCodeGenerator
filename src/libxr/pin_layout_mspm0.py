"""MSPM0 引脚布局与信号识别（libxr pins）。
MSPM0 pin layout and signal recognition (libxr pins).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from xr_syntax.i18n import tr

if TYPE_CHECKING:
    from libxr.pin_layout import PinLayout


def mspm0_family(model: str, data: dict) -> tuple[str, dict, str]:
    """model 所属的器件族：名称、数据，以及型号中器件名之后的部分（含封装代码）。取最长的前缀。
    The family a model belongs to: its name, its data, and the part of the model after the
    device name (which holds the package code). The longest prefix wins.
    """
    best = None
    for name, family in data["families"].items():
        for prefix in family["prefixes"]:
            if model.startswith(prefix) and (best is None or len(prefix) > len(best[2])):
                best = (name, family, prefix)
    if best is None:
        raise ValueError(tr(f"Unknown MSPM0 model: {model}", f"未知的 MSPM0 型号：{model}"))
    name, family, prefix = best
    # 器件族名以 X 结尾时，前缀之后还有一位型号数字。
    # A family name ending in X leaves one more digit of the model after the prefix.
    wildcard = name.endswith("X")
    return name, family, model[len(prefix) + (1 if wildcard else 0) :]


def code_of(name: str) -> str:
    """MSPM0 封装名括号里的代码：LQFP-64(PM) 为 PM，没有括号时为空。
    The code in parentheses of an MSPM0 package name: PM for LQFP-64(PM), empty without
    parentheses.
    """
    match = re.search(r"\(([^)]+)\)$", name)
    return match.group(1) if match else ""


def mspm0_package(model: str, family: dict, rest: str, package: str | None) -> str:
    """MSPM0 的封装名：先看 package（封装名、括号中的代码或不含代码的名称），没有时在型号的
    后缀中找封装代码。
    The package name of an MSPM0: package first (the name, the code in parentheses, or the name
    without the code), otherwise the package code in the suffix of the model.
    """
    names = list(family["packages"])
    if package is not None:
        wanted = package.upper()
        for name in names:
            if wanted in (name.upper(), code_of(name).upper(), name.split("(")[0].upper()):
                return name
        raise ValueError(
            tr(
                f"{model} has no package {package}; this family has {', '.join(names)}",
                f"{model} 没有封装 {package}；该器件族有 {'、'.join(names)}",
            )
        )
    codes = [name for name in names if code_of(name) and code_of(name).upper() in rest]
    if not codes:
        raise ValueError(
            tr(
                f"Cannot tell the package of {model}; give it with --package ({', '.join(names)})",
                f"无法从 {model} 判断封装；请用 --package 给出（{'、'.join(names)}）",
            )
        )
    return max(codes, key=lambda name: len(code_of(name)))


def layout_mspm0(model: str, package: str | None) -> PinLayout:
    """MSPM0 型号的布局。封装来自 package，或来自型号后缀中的封装代码（MSPM0G3507SPMR 的 PM）。
    The layout of an MSPM0 model. The package comes from package, or from the package code in
    the model suffix (PM of MSPM0G3507SPMR).
    """
    from libxr import pin_layout

    data = pin_layout.load_data("mspm0")
    _, family, rest = mspm0_family(model, data)
    chosen = mspm0_package(model, family, rest, package)
    pins = [
        pin_layout.Pin(
            position,
            name,
            kind,
            [signal for signal, _ in signals],
            {"iomux_pincm": pincm, "modes": {signal: mode for signal, mode in signals}},
        )
        for position, name, kind, pincm, signals in family["packages"][chosen]
    ]
    part = re.match(r"MSPM0[A-Z]\d{4}", model)
    return pin_layout.PinLayout(
        "mspm0", model, part.group(0) if part else model, chosen, data["source"], pins
    )


def recognize_mspm0(signal: str) -> tuple[str, str, str] | None:
    """识别 TI 的信号名：<实例>.<功能>，UART0.TX 为 UART0、UART、TX；引脚自己的名字（PA0）
    不是外设信号，返回 None。
    Recognize a TI signal name, <instance>.<function>: UART0.TX is UART0, UART, TX; the name of
    the pin itself (PA0) is not a peripheral's, so None.
    """
    match = re.fullmatch(r"([A-Za-z0-9]+)\.(.+)", signal)
    if match is None:
        return None
    return match.group(1), re.sub(r"\d+$", "", match.group(1)), match.group(2)
