"""STM32 CubeMX 工程（.ioc）引脚信号识别与配置映射（libxr pins -d）。
STM32 CubeMX (.ioc) pin signal recognition and config entry mapping (libxr pins -d).
"""

from __future__ import annotations

import re
from pathlib import Path

from libxr import pin_layout, pin_layout_stm32
from libxr.pin_layout import Pin, PinLayout

# 外设类型到 libxr_config.yaml 的段：libxr gen 为这些类型生成对象。
# Peripheral kind to the section of libxr_config.yaml: libxr gen generates objects for these.
STM32_SECTIONS = {
    "USART": "USART",
    "UART": "USART",
    "SPI": "SPI",
    "I2C": "I2C",
    "ADC": "ADC",
    "DAC": "DAC",
    "TIM": "TIM",
    "CAN": "CAN",
    "FDCAN": "FDCAN",
    "USB_OTG": "USB",
    "USB_DRD": "USB",
}
# USB 实例在 libxr_config.yaml 中的键；USB_DRD_FS 和 USB 都叫 usb_fs。
# The key of a USB instance in libxr_config.yaml; USB_DRD_FS and USB are both usb_fs.
USB_KEYS = {"USB_DRD_FS": "usb_fs", "USB": "usb_fs"}


def read_ioc(path: Path) -> tuple[str, dict[str, dict], set[str]]:
    """读取 .ioc：返回芯片型号（Mcu.UserName）、引脚键 -> {signal, label} 和启用的外设（Mcu.IPn）。
    Read an .ioc: return the chip model (Mcu.UserName), pin key -> {signal, label} and the
    enabled peripherals (Mcu.IPn).

    引脚键可以带后缀，如 PH0-OSC_IN\\ (PH0)；转义的空格还原为空格。
    A pin key may carry a suffix such as PH0-OSC_IN\\ (PH0); an escaped space is restored.
    """
    model = ""
    pins: dict[str, dict] = {}
    enabled: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.match(r"^(P[A-Z]\d+[^=]*?)\.(Signal|GPIO_Label)=(.*)$", line)
        if match:
            key = match.group(1).replace("\\ ", " ")
            field = "signal" if match.group(2) == "Signal" else "label"
            pins.setdefault(key, {})[field] = match.group(3).strip()
        elif line.startswith("Mcu.UserName="):
            model = line.split("=", 1)[1].strip()
        elif re.match(r"Mcu\.IP\d+=", line):
            enabled.add(line.split("=", 1)[1].strip())
    return model, {key: value for key, value in pins.items() if "signal" in value}, enabled


def find_pin(layout: PinLayout, key: str) -> Pin | None:
    """布局中与 .ioc 引脚键对应的引脚：先按名字，再按 P<字母><数字> 开头（PH0-OSC_IN (PH0)）。
    The pin of the layout that an .ioc pin key stands for: by name first, then by the leading
    P<letter><digits> (PH0-OSC_IN (PH0)).
    """
    for pin in layout.pins:
        if pin.name == key:
            return pin
    base = re.match(r"P[A-Z]\d+", key)
    if base is None:
        return None
    for pin in layout.pins:
        if re.match(rf"{base.group(0)}(?!\d)", pin.name):
            return pin
    return None


def resolve_stm32(pin: Pin, signal: str, enabled: set[str]) -> dict:
    """一个 .ioc 信号对应的外设、类型和功能。
    The peripheral, kind and function an .ioc signal stands for.

    CubeMX 在 .ioc 里有几种写法与 ST 的信号名不同：GPIO_Output、GPIO_Input 和 GPXTIn（GPIO、
    外部中断）、S_TIM2_CH1_ETR（共享引脚）、ADCx_INP19（不带实例的 ADC 通道）、FMC_D2_DA2（
    共用前缀的两个功能）、ETH_TXD1（省掉 MII 或 RMII）、SharedAnalog_PA4 和 COMP_DAC11_group
    （模拟）。
    CubeMX writes several forms in the .ioc that differ from ST's signal names: GPIO_Output,
    GPIO_Input and GPXTIn (GPIO, external interrupt), S_TIM2_CH1_ETR (shared pin), ADCx_INP19 (an
    ADC channel without its instance), FMC_D2_DA2 (two functions that share a prefix), ETH_TXD1
    (MII or RMII left out), SharedAnalog_PA4 and COMP_DAC11_group (analog).
    """
    port_line = pin_layout.gpio_port_and_line(pin.name)
    gpio = f"GPIO{port_line[0]}" if port_line else "GPIO"
    function = f"P{port_line[1]}" if port_line else "GPIO"
    if re.fullmatch(r"GPIO_(Input|Output|Analog)", signal):
        return {"peripheral": gpio, "kind": "GPIO", "function": function, "matched": True}
    external = re.fullmatch(r"GPXTI(\d+)", signal)
    if external:
        return {
            "peripheral": "EXTI",
            "kind": "EXTI",
            "function": f"LINE{external.group(1)}",
            "matched": True,
        }
    if signal.startswith(("SharedAnalog_", "COMP_DAC")):
        return {"peripheral": "ANALOG", "kind": "ANALOG", "function": signal, "matched": True}
    vendor = set(pin.signals)
    inner = signal[2:] if signal.startswith("S_") else signal
    shared = re.fullmatch(r"([A-Z]+)(\d*)(DFSDM\d)", inner) if signal.startswith("S_") else None
    if shared:
        # S_DATAIN1DFSDM1 是 DFSDM1_DATIN1。
        # S_DATAIN1DFSDM1 is DFSDM1_DATIN1.
        inner = f"{shared.group(3)}_{shared.group(1).replace('DATAIN', 'DATIN')}{shared.group(2)}"
    adc = re.fullmatch(r"ADCx_(.+)", inner)
    if adc:
        instances = sorted(
            {
                pin_layout_stm32.recognize_stm32(s)[0]
                for s in vendor
                if re.fullmatch(rf"ADC\d*_{re.escape(adc.group(1))}", s)
            },
            key=pin_layout.natural_key,
        )
        # 有多个 ADC 可选时，取工程里启用的那个。
        # With several ADCs to choose from, take the one the project enables.
        if len(instances) > 1 and len([i for i in instances if i in enabled]) == 1:
            instances = [i for i in instances if i in enabled]
        found = {
            "peripheral": "ADC",
            "kind": "ADC",
            "function": adc.group(1),
            "matched": bool(instances),
        }
        if len(instances) == 1:
            found["peripheral"] = instances[0]
        elif instances:
            found["candidates"] = instances
        return found
    if inner in vendor:
        peripheral, kind, function = pin_layout_stm32.recognize_stm32(inner)
        return {"peripheral": peripheral, "kind": kind, "function": function, "matched": True}
    for known in sorted(vendor, key=len, reverse=True):
        # FMC_D2_DA2：前一个信号 FMC_D2 加上共用前缀的 FMC_DA2。
        # FMC_D2_DA2: the signal FMC_D2 plus FMC_DA2, which shares its prefix.
        prefix = inner.split("_")[0] + "_"
        if inner.startswith(known + "_") and prefix + inner[len(known) + 1 :] in vendor:
            first = pin_layout_stm32.recognize_stm32(known)
            second = pin_layout_stm32.recognize_stm32(prefix + inner[len(known) + 1 :])
            return {
                "peripheral": first[0],
                "kind": first[1],
                "function": f"{first[2]}/{second[2]}",
                "matched": True,
            }
    for known in vendor:
        # ETH_TXD1：ST 写成 ETH_MII_TXD1 或 ETH_RMII_TXD1。
        # ETH_TXD1: ST writes ETH_MII_TXD1 or ETH_RMII_TXD1.
        if known.replace("_RMII_", "_", 1).replace("_MII_", "_", 1) == inner and inner.startswith(
            "ETH_"
        ):
            peripheral, kind, _ = pin_layout_stm32.recognize_stm32(known)
            return {
                "peripheral": peripheral,
                "kind": kind,
                "function": inner.split("_", 1)[1],
                "matched": True,
            }
    recognized = pin_layout_stm32.recognize_stm32(inner)
    if recognized is None:
        return {"peripheral": gpio, "kind": "GPIO", "function": function, "matched": False}
    return {
        "peripheral": recognized[0],
        "kind": recognized[1],
        "function": recognized[2],
        "matched": False,
    }


def stm32_assignments(directory: Path, layout_for) -> tuple[str, str, PinLayout, dict[str, dict]]:
    """工程里 STM32 的已选信号：型号、来源文件、布局和 引脚名 -> 信号及其识别结果。
    The selected signals of an STM32 in a project: the model, the source file, the layout and
    pin name -> signal and what it was recognized as.

    layout_for 由型号给出布局，使调用者可以自行决定封装。
    layout_for gives the layout of a model, so the caller decides the package.
    """
    iocs = sorted(directory.glob("*.ioc"))
    model, signals, enabled = read_ioc(iocs[0])
    layout = layout_for(model)
    assigned: dict[str, dict] = {}
    for key, value in signals.items():
        pin = find_pin(layout, key)
        if pin is None:
            continue
        entry = {"signal": value["signal"], **resolve_stm32(pin, value["signal"], enabled)}
        if "label" in value:
            entry["label"] = value["label"]
        assigned[pin.name] = entry
    return model, iocs[0].name, layout, assigned


def stm32_config_entries(instance: str, kind: str, settings: dict) -> list[dict]:
    """STM32 已选外设在 libxr_config.yaml 中的设置条目；不生成设置时为空。
    The config entries of a selected STM32 peripheral in libxr_config.yaml; empty when no
    settings are generated.
    """
    from libxr import pin_project

    section = STM32_SECTIONS.get(kind)
    if section is None:
        return []
    return [
        pin_project.keyed_config_entry(settings, section, USB_KEYS.get(instance, instance.lower()))
    ]
