"""HPM 引脚布局与信号识别（libxr pins）。
HPM pin layout and signal recognition (libxr pins).
"""

from __future__ import annotations

import re
from functools import cache
from typing import TYPE_CHECKING

from xr_syntax.i18n import tr

if TYPE_CHECKING:
    from libxr.pin_layout import PinLayout


def layout_hpm(model: str, package: str | None) -> PinLayout:
    """HPM SoC 的布局：型号即 SoC 名（HPM5301），封装名与数据一致（QFN48）。
    The layout of an HPM SoC: the model is the SoC name (HPM5301), and the package name matches
    the data (QFN48).
    """
    from libxr import pin_layout

    data = pin_layout.load_data("hpm")
    socs = data["socs"]
    soc = socs.get(model)
    if soc is None:
        raise ValueError(
            tr(
                f"Unknown HPM SoC: {model}; this data has {', '.join(socs)}",
                f"未知的 HPM SoC：{model}；数据里有 {'、'.join(socs)}",
            )
        )
    packages = soc["packages"]
    chosen = None
    if package is not None:
        chosen = next((name for name in packages if package.upper() == name.upper()), None)
        if chosen is None:
            raise ValueError(
                tr(
                    f"{model} has no package {package}; this SoC has {', '.join(packages)}",
                    f"{model} 没有封装 {package}；该 SoC 有 {'、'.join(packages)}",
                )
            )
    elif len(packages) == 1:
        chosen = next(iter(packages))
    if chosen is None:
        raise ValueError(
            tr(
                f"Cannot tell the package of {model}; give it with --package"
                f" ({', '.join(packages)})",
                f"无法从 {model} 判断封装；请用 --package 给出（{'、'.join(packages)}）",
            )
        )
    pins = [
        pin_layout.Pin(
            position,
            name,
            kind,
            [signal for signal, _ in signals],
            {"modes": {signal: mode for signal, mode in signals}},
        )
        for position, name, kind, _, signals in packages[chosen]
    ]
    return pin_layout.PinLayout("hpm", model, model, chosen, data["source"], pins)


def recognize_hpm(signal: str) -> tuple[str, str, str] | None:
    """识别 HPM 的信号名（hpm_iomux.h 的宏名）：UART0_TXD 为 UART0、UART、TXD；GPIO 的复用
    （GPIO_A_00）是引脚自己的普通用法，返回 None。
    Recognize an HPM signal name (the macro name of hpm_iomux.h): UART0_TXD is UART0, UART, TXD;
    the GPIO mux (GPIO_A_00) is the pin's own plain use, so None.
    """
    if signal.startswith("GPIO_"):
        return None
    match = re.fullmatch(r"([A-Za-z0-9]+)_(.+)", signal)
    if match is None:
        return None
    return match.group(1), re.sub(r"\d+$", "", match.group(1)), match.group(2)


@cache
def hpm_soc_has_pwm(model: str) -> bool:
    """SoC 的引脚数据里有没有 PWM 外设的信号（HPM5361 有 20 个，HPM5301 没有）：有的 SoC 上
    GPTMR 只作展示，没有的才生成 HPMPWM 的 fallback 对象。
    Whether the pin data of the SoC has PWM peripheral signals (HPM5361 has 20, HPM5301 has
    none): on a SoC with them a GPTMR is display-only, and only a SoC without them generates
    the HPMPWM fallback objects.
    """
    from libxr import pin_layout

    socs = pin_layout.load_data("hpm")["socs"]
    soc = socs.get(model)
    if soc is None:
        # 不认识的 SoC 不能当作"没有 PWM"：那样会给有 PWM 外设的芯片生成 GPTMR 的对象。
        # An unknown SoC must not count as "no PWM": that would generate GPTMR objects for a
        # chip that has a PWM peripheral.
        raise ValueError(
            tr(
                f"Unknown HPM SoC: {model}; this data has {', '.join(socs)}",
                f"未知的 HPM SoC：{model}；数据里有 {'、'.join(socs)}",
            )
        )
    for package in soc["packages"].values():
        for _position, _name, _kind, _x, signals in package:
            for signal, _mode in signals:
                recognized = recognize_hpm(signal)
                if recognized is not None and recognized[1] == "PWM":
                    return True
    return False
