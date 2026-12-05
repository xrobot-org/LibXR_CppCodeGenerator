"""libxr pins：由型号给出芯片的封装和引脚布局。
libxr pins: the package and pin layout of a chip, from its model.

每个引脚给出封装上的位置、名称、类型和全部可选信号。数据来自厂商的引脚数据（STM32：ST 的
STM32_open_pin_data；MSPM0：TI SysConfig 的器件数据；HPM：HPM SDK 与数据手册），由
scripts/build_pin_data.py 生成并放在 pin_data/ 中，与许可证文本一起分发。
Each pin gives its position on the package, its name, its type and all its selectable signals.
The data comes from the vendors' pin data (STM32: ST's STM32_open_pin_data; MSPM0: the device
data of TI SysConfig; HPM: HPM SDK and datasheet); scripts/build_pin_data.py writes it to
pin_data/, which is distributed with the license texts.
"""

import gzip
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import yaml
from xr_syntax.i18n import tr

from libxr.pin_layout_hpm import hpm_soc_has_pwm, layout_hpm, recognize_hpm
from libxr.pin_layout_mspm0 import (
    code_of,
    layout_mspm0,
    mspm0_family,
    mspm0_package,
    recognize_mspm0,
)
from libxr.pin_layout_stm32 import (
    layout_stm32,
    load_stm32_shard,
    recognize_stm32,
    stm32_candidates,
)

__all__ = [
    "DATA",
    "Pin",
    "PinLayout",
    "load_data",
    "load_stm32_shard",
    "stm32_candidates",
    "layout_stm32",
    "recognize_stm32",
    "mspm0_family",
    "code_of",
    "mspm0_package",
    "layout_mspm0",
    "recognize_mspm0",
    "layout_hpm",
    "recognize_hpm",
    "hpm_soc_has_pwm",
    "RECOGNIZERS",
    "natural_key",
    "PWM_CHANNELS",
    "gpio_port_and_line",
    "pin_has_gpio",
    "peripheral_index",
    "PLATFORMS",
    "layout_pins",
    "layout_to_dict",
    "print_pin_layout",
]

DATA = Path(__file__).with_name("pin_data")


@dataclass
class Pin:
    """封装上的一个引脚：位置、名称、类型、可选信号，以及平台给出的其他字段。
    One pin of a package: position, name, type, selectable signals, and the other fields a
    platform gives.
    """

    position: str
    name: str
    type: str
    signals: list[str]
    extra: dict = field(default_factory=dict)


@dataclass
class PinLayout:
    """一个型号的引脚布局：平台、型号、数据中的器件名、封装、数据来源和全部引脚。
    The pin layout of a model: platform, model, the part name in the data, package, data source
    and all pins.
    """

    platform: str
    model: str
    part: str
    package: str
    source: dict
    pins: list[Pin]


@cache
def load_data(platform: str) -> dict:
    """读取并缓存一个平台的数据文件。
    Read and cache the data file of a platform.
    """
    with gzip.open(DATA / f"{platform}.json.gz", "rt", encoding="utf-8") as file:
        return json.load(file)


# 各平台识别信号名的函数。
# The function of each platform that recognizes a signal name.
RECOGNIZERS = {"stm32": recognize_stm32, "mspm0": recognize_mspm0, "hpm": recognize_hpm}


def natural_key(name: str) -> list:
    """自然排序的键：USART2 排在 USART10 之前。
    A natural sort key: USART2 sorts before USART10.
    """
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


# 定时器的哪些功能是可以输出 PWM 的通道：类型 -> 功能的正则。
# Which functions of a timer are channels that can output PWM: kind -> regex of the function.
PWM_CHANNELS = {
    "TIM": r"CH\d+N?",
    "LPTIM": r"OUT|CH\d+",
    "HRTIM": r"CH[A-F]\d",
    "TIMA": r"CCP\d+(_CMPL)?",
    "TIMG": r"CCP\d+(_CMPL)?",
    "GPTMR": r"COMP_\d+",
    "PWM": r"P_\d+",
}


def gpio_port_and_line(pin_name: str) -> tuple[str, str] | None:
    """引脚名的端口字母和线号：PA9 为 (A, 9)，PC2_C 为 (C, 2)；不是 P<字母><数字> 形式时为 None。
    The port letter and the line number of a pin name: (A, 9) for PA9, (C, 2) for PC2_C; None
    when the name is not of the form P<letter><digits>.
    """
    match = re.match(r"P([A-Z])(\d+)", pin_name)
    return (match.group(1), match.group(2)) if match else None


def pin_has_gpio(pin: Pin) -> bool:
    """引脚能当普通 GPIO：ST 的信号里有 GPIO；TI 的信号里有引脚自己的名字（PA0）；HPM 的信号里
    有它的 GPIO 复用（PA10 的 GPIO_A_10）。
    Whether the pin can be a plain GPIO: ST lists GPIO among the signals, TI lists the name of
    the pin itself (PA0), and HPM lists its GPIO mux (GPIO_A_10 for PA10).
    """
    if "GPIO" in pin.signals or pin.name in pin.signals:
        return True
    port_line = gpio_port_and_line(pin.name)
    return port_line is not None and f"GPIO_{port_line[0]}_{port_line[1]}" in pin.signals


def peripheral_index(layout: PinLayout) -> dict:
    """布局中识别出的全部外设：实例名 -> 类型和各功能可选的引脚。
    All the peripherals recognized in the layout: instance name -> kind and, per function, the
    pins that can carry it.

    除信号名中的外设外，还有：GPIOA、GPIOB……（普通 GPIO，每条线 P0、P1……）；EXTI（外部中断，
    线 LINE0……可选的引脚取自 ST 数据中 GPIO 的 EXTI 模式）；可输出 PWM 的定时器带
    capabilities: [pwm]。
    Besides the peripherals in the signal names there are GPIOA, GPIOB, ... (plain GPIO, one
    function P0, P1, ... per line); EXTI (external interrupts, lines LINE0, ..., the pins taken
    from the EXTI mode of the GPIO in ST's data); and a timer that can output PWM carries
    capabilities: [pwm].
    """
    recognize = RECOGNIZERS[layout.platform]
    found: dict[str, dict] = {}

    def add(instance: str, kind: str, function: str, pin: Pin) -> None:
        """把 pin 记为外设 instance 的 function 可选的引脚。
        Record pin as one that can carry the function of the peripheral instance.
        """
        entry = found.setdefault(instance, {"kind": kind, "signals": {}})
        entry["signals"].setdefault(function, []).append(pin.name)

    for pin in layout.pins:
        for signal in pin.signals:
            recognized = recognize(signal)
            if recognized is not None:
                add(*recognized, pin)
        port_line = gpio_port_and_line(pin.name)
        if port_line is not None and pin_has_gpio(pin):
            # 线号去掉前导零：HPM 的 PA03 与 STM32 的 PA3 一样是 P3。
            # The line drops its leading zeros: the PA03 of an HPM is P3, like the PA3 of an STM32.
            port, line = port_line[0], int(port_line[1])
            add(f"GPIO{port}", "GPIO", f"P{line}", pin)
            if any(mode.startswith("EXTI") for mode in pin.extra.get("gpio_modes", [])):
                add("EXTI", "EXTI", f"LINE{line}", pin)
    index = {}
    for instance in sorted(found, key=natural_key):
        entry = found[instance]
        index[instance] = {
            "kind": entry["kind"],
            "signals": dict(sorted(entry["signals"].items(), key=lambda s: natural_key(s[0]))),
        }
        pattern = PWM_CHANNELS.get(entry["kind"])
        # HPM 的 GPTMR 只在 SoC 没有 PWM 外设时由 HPMPWM 驱动（fallback 路径）。
        # An HPM GPTMR is driven by HPMPWM only when the SoC has no PWM peripheral (the
        # fallback path).
        if entry["kind"] == "GPTMR" and layout.platform == "hpm" and hpm_soc_has_pwm(layout.part):
            pattern = None
        if pattern and any(re.fullmatch(pattern, function) for function in entry["signals"]):
            index[instance]["capabilities"] = ["pwm"]
    return index


# 各平台：名称、型号前缀和布局函数。新平台在此加一行。
# The platforms: name, model prefix and layout function. A new platform adds a line here.
PLATFORMS = (
    ("stm32", "STM32", layout_stm32),
    ("mspm0", "MSPM0", layout_mspm0),
    ("hpm", "HPM", layout_hpm),
)


def layout_pins(model: str, package: str | None = None) -> PinLayout:
    """由型号的前缀选平台，返回该型号的引脚布局；型号或封装无法识别时抛出 ValueError。
    Choose the platform by the prefix of the model and return the pin layout of the model; a
    model or package that is not recognized raises ValueError.
    """
    model = model.strip().upper()
    for _, prefix, layout in PLATFORMS:
        if model.startswith(prefix):
            return layout(model, package)
    raise ValueError(
        tr(
            f"No supported platform for the model {model} (supported: "
            f"{', '.join(prefix for _, prefix, _ in PLATFORMS)})",
            f"型号 {model} 不属于任何支持的平台（支持：{'、'.join(p for _, p, _ in PLATFORMS)}）",
        )
    )


def layout_to_dict(layout: PinLayout) -> dict:
    """布局的字典形式，用于输出；各平台的其他字段与 position、name、type、signals 并列。
    The layout as a dict for output; the other fields of a platform sit next to position, name,
    type and signals.

    pin_count 是封装上的位置数。一个位置可以有多个条目：STM32G0 的引脚可以重映射，PA9 和 PA11
    共用一个位置，名称写成 PA11 [PA9] 和 PA9 [PA11]。
    pin_count is the number of positions on the package. A position can have several entries:
    the pins of an STM32G0 can be remapped, so PA9 and PA11 share one position, written
    PA11 [PA9] and PA9 [PA11].

    peripherals 列出识别出的全部外设（USART1、ETH、FMC、GPIOA、EXTI……），每个功能可选的引脚
    都在其中；它与 LibXR 是否有对应的外设无关。
    peripherals lists every peripheral recognized (USART1, ETH, FMC, GPIOA, EXTI, ...) with the
    pins that can carry each function, whether or not LibXR has a matching peripheral.
    """
    return {
        "model": layout.model,
        "platform": layout.platform,
        "part": layout.part,
        "package": layout.package,
        "pin_count": len({pin.position for pin in layout.pins}),
        "source": layout.source,
        "peripherals": peripheral_index(layout),
        "pins": [
            {
                "position": pin.position,
                "name": pin.name,
                "type": pin.type,
                "signals": pin.signals,
                **pin.extra,
            }
            for pin in layout.pins
        ],
    }


def print_pin_layout(
    model: str | None,
    package: str | None,
    output_format: str,
    directory: str | None = None,
    libxr_config: str | None = None,
) -> None:
    """以 YAML 或 JSON 向标准输出打印型号的引脚布局；给出 directory 时叠加工程已选的信号。
    Print the pin layout of a model as YAML or JSON to standard output; with directory, the
    signals the project has selected are overlaid.

    型号、封装或工程无法识别时记录错误（写到标准错误）并以状态 1 退出；输出不会混入报错。
    A model, package or project that is not recognized logs an error, on standard error, and
    exits with status 1; the output never mixes with the error.
    """
    try:
        if directory is not None:
            from libxr.pin_project import layout_with_project

            info = layout_with_project(directory, model, package, libxr_config)
        elif model is None:
            raise ValueError(
                tr(
                    "Give a chip model, or a project directory with -d",
                    "请给出芯片型号，或用 -d 给出工程目录",
                )
            )
        else:
            info = layout_to_dict(layout_pins(model, package))
    except ValueError as error:
        logging.error(str(error))
        sys.exit(1)
    if output_format == "json":
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(
            yaml.safe_dump(
                info, sort_keys=False, allow_unicode=True, default_flow_style=False
            ).rstrip()
        )
