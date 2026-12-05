"""从 HPM SDK 与数据手册构建 HPM 引脚数据。
Build HPM pin data from HPM SDK and series datasheets.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

HPM_IOMUX = re.compile(
    r"^#define\s+IOC_(P[A-Z]\d+)_FUNC_CTL_(\w+)\s+IOC_PAD_FUNC_CTL_ALT_SELECT_SET\((\d+)\)", re.M
)
HPM_PAD = re.compile(r"P[A-Z]\d+")
# 数据手册订购型号里的封装代码（产品命名规则图）：HPM5361ICB1 的 CB 是 LQFP100。
# The package codes of the datasheet's ordering part numbers (the product naming convention
# figure): the CB of HPM5361ICB1 is LQFP100.
HPM_PACKAGE_CODES = {"CB": "LQFP100", "CF": "LQFP64", "EG": "QFN48"}
HPM_PART_NUMBER = re.compile(r"\b(HPM\d{2}[0-9A-Z]{2})I(CB|CF|EG)\d\b")
HPM_SOC_IP = re.compile(r"^#define\s+HPM_(\w+?)_BASE\b", re.M)
# 信号的外设名与 hpm_soc_ip.h 的实例名不同的：OPA0_INN0 的外设是 OPAMP0。
# Peripherals whose signal name differs from the instance of hpm_soc_ip.h: the peripheral of
# OPA0_INN0 is OPAMP0.
HPM_IP_ALIASES = {"OPA": "OPAMP"}
HPM_ANALOG_SIGNAL = re.compile(r"^[A-Z]{2,}\d*_[A-Z]")


def hpm_pin_type(name: str) -> str:
    """按 HPM 引脚名给出类型：PA/PB/PY 等为 GPIO，此外区分 Reset、Clock、Wakeup、USB、Boot 与 Power。
    Return the pin type from an HPM pin name: PA/PB/PY pads are GPIO, and dedicated pins map to
    Reset, Clock, Wakeup, USB, Boot, or Power.
    """
    if HPM_PAD.fullmatch(name):
        return "GPIO"
    if name == "RESETN":
        return "Reset"
    if name in ("XTALI", "XTALO"):
        return "Clock"
    if name == "WAKEUP":
        return "Wakeup"
    if name in ("USB_DP", "USB_DM"):
        return "USB"
    if name.startswith("BOOT"):
        return "Boot"
    return "Power"


def _hpm_pin_table_layout(table: list[list[str | None]]) -> tuple[list[str], int, int, int] | None:
    """识别中英文 HPM 数据手册的 PINMUX 表头，返回 ([封装...], PIN 列, 数字功能列, 模拟功能列)；
    非 PINMUX 表（如仅含 IO 电源的 PIOC 表）返回 None。
    Identify English or Chinese HPM datasheet PINMUX headers; return ([packages...], pin_col,
    digital_col, analog_col), or None for non-PINMUX tables such as PIOC power-only tables.
    """
    if len(table) < 3 or len(table[1]) < 6:
        return None
    headers = [re.sub(r"\s+", "", str(cell or "")) for cell in table[1]]
    pin_col = next((i for i, h in enumerate(headers) if h in ("PINNAME", "PIN名称")), None)
    if pin_col is None or pin_col == 0 or pin_col + 2 >= len(headers):
        return None
    analog_header = headers[pin_col + 2]
    if analog_header != "模拟功能" and "analog" not in analog_header.lower():
        return None
    packages = [re.sub(r"[^A-Z0-9]", "", headers[i].upper()) for i in range(pin_col)]
    return packages, pin_col, pin_col + 1, pin_col + 2


def _parse_hpm_pin_name(raw_name: str | None, raw_digital: str | None) -> str:
    """还原跨列折行的非 GPIO 引脚名（如 VDD_OTPC + "- AP" -> VDD_OTPCAP）。
    Reconstruct wrapped non-GPIO pin names whose suffix split into the digital function column.
    """
    name = re.sub(r"\s+", "", str(raw_name or ""))
    if not name or HPM_PAD.fullmatch(name):
        return name
    digital = str(raw_digital or "").strip()
    wrap_match = re.fullmatch(r"-\s*([A-Z0-9_]+)", digital)
    if wrap_match:
        name += wrap_match.group(1)
    return name


def _split_hpm_balls(raw_ball: str | None) -> list[str]:
    """拆分单元格内逗号分隔的多球号并去掉空白和占位符（如 VDD_SOC、VSS）。
    Split comma-separated multi-ball cells while stripping whitespace and placeholders.
    """
    compact = re.sub(r"\s+", "", str(raw_ball or ""))
    if not compact or compact == "-":
        return []
    return [ball for ball in compact.split(",") if ball and ball != "-"]


def _parse_hpm_analog(raw_analog: str | None) -> list[str]:
    """解析模拟功能单元格中的信号名，将折行的名字拼回（如 _INP2、NN6）。
    Parse analog signal names from a cell, joining wrapped continuations back together.
    """
    parts = [part.strip() for part in str(raw_analog or "").split("\n")]
    parts = [part for part in parts if part not in ("", "-")]
    names: list[str] = []
    for index, part in enumerate(parts):
        next_starts_underscore = index + 1 < len(parts) and parts[index + 1].startswith("_")
        starts_signal = HPM_ANALOG_SIGNAL.match(part) or (
            next_starts_underscore and re.fullmatch(r"[A-Z]{2,}\d*", part)
        )
        if (part.startswith("_") or not starts_signal) and names:
            names[-1] += part
        else:
            names.append(part)
    return names


def read_hpm_signals(soc_dir: Path) -> dict[str, list[list]]:
    """一个 HPM SoC 的 hpm_iomux.h：焊盘 -> [[信号名, ALT 编号]...]，信号名与头文件的宏一致
    （UART0_TXD、GPTMR1_COMP_0、GPIO_A_00）。
    The hpm_iomux.h of one HPM SoC: pad -> [[signal name, ALT number]...], the names as the
    header's macros spell them (UART0_TXD, GPTMR1_COMP_0, GPIO_A_00).
    """
    signals: dict[str, list[list]] = {}
    for pad, name, alt in HPM_IOMUX.findall((soc_dir / "hpm_iomux.h").read_text(encoding="utf-8")):
        signals.setdefault(pad, []).append([name, int(alt)])
    return signals


def read_hpm_balls(
    datasheet: Path,
) -> tuple[dict[str, dict[str, list[str]]], dict[str, list[str]]]:
    """数据手册 PINMUX 表里的引脚封装映射：引脚名 -> 封装 -> [球号...]；以及每个焊盘的模拟功能
    （ADC0_IN2 等，数字的 hpm_iomux.h 里没有它们；单元格里折行的名字拼回去）。
    The pin-package map from the PINMUX table of a datasheet: pin name -> package -> [balls...];
    and the analog functions of each pad (ADC0_IN2, ...; the digital hpm_iomux.h does not have
    them, names wrapped inside a cell are joined back).
    """
    import pdfplumber

    balls: dict[str, dict[str, list[str]]] = {}
    analog: dict[str, list[str]] = {}
    with pdfplumber.open(datasheet) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables():
                layout = _hpm_pin_table_layout(table)
                if layout is None:
                    continue
                packages, pin_col, digital_col, analog_col = layout
                for row in table[2:]:
                    pin_name = _parse_hpm_pin_name(row[pin_col], row[digital_col])
                    if not pin_name:
                        continue
                    for index, package in enumerate(packages):
                        pin_balls = _split_hpm_balls(row[index])
                        if not pin_balls:
                            continue
                        pkg_balls = balls.setdefault(pin_name, {}).setdefault(package, [])
                        pkg_balls.extend(b for b in pin_balls if b not in pkg_balls)
                    if HPM_PAD.fullmatch(pin_name):
                        names = _parse_hpm_analog(row[analog_col])
                        if names:
                            known = analog.setdefault(pin_name, [])
                            known.extend(name for name in names if name not in known)
    return balls, analog


def read_hpm_packages(datasheet: Path) -> dict[str, set[str]]:
    """数据手册列出的订购型号：SoC -> 有货的封装（HPM5301 只有 HPM5301IEG1，即 QFN48）。引脚
    表里有 LQFP80 一列，但没有哪个型号用这个封装。
    The ordering part numbers the datasheet lists: SoC -> the packages it ships in (HPM5301 only
    as HPM5301IEG1, QFN48). The pin table has an LQFP80 column, but no part uses that package.
    """
    import pdfplumber

    packages: dict[str, set[str]] = {}
    with pdfplumber.open(datasheet) as pdf:
        for page in pdf.pages:
            for soc, code in HPM_PART_NUMBER.findall(page.extract_text() or ""):
                packages.setdefault(soc, set()).add(HPM_PACKAGE_CODES[code])
    return packages


def hpm_ip_instances(soc_dir: Path) -> set[str]:
    """SoC 的 hpm_soc_ip.h 声明的外设实例（UART0、ADC0、ACMP……）。
    The peripheral instances the hpm_soc_ip.h of a SoC declares (UART0, ADC0, ACMP, ...).
    """
    return set(HPM_SOC_IP.findall((soc_dir / "hpm_soc_ip.h").read_text(encoding="utf-8")))


def hpm_signal_instance(name: str) -> str:
    """信号所属的外设实例，用 hpm_soc_ip.h 的写法（OPA0_INN0 为 OPAMP0，ADC1_IN3 为 ADC1）。
    The peripheral instance of a signal, spelled as in hpm_soc_ip.h (OPAMP0 for OPA0_INN0,
    ADC1 for ADC1_IN3).
    """
    instance = name.split("_", 1)[0]
    kind = re.sub(r"\d+$", "", instance)
    return HPM_IP_ALIASES.get(kind, kind) + instance[len(kind) :]


def build_hpm(sdk: Path, datasheet: Path, series: str, commit: str | None = None) -> dict:
    """HPM 数据：一个系列（HPM5300）里每个 SoC 的各封装引脚；GPIO 信号取自 SDK 的 hpm_iomux.h
    （BSD-3-Clause），球号以及电源、复位、晶振等专用引脚取自该系列的数据手册 PINMUX 表（hpmicro.com）。
    The HPM data: the pins of each package of every SoC of one series (HPM5300); the GPIO signals
    come from the SDK's hpm_iomux.h (BSD-3-Clause), while the balls plus power, reset, crystal,
    and other dedicated pins come from that series' datasheet PINMUX table (hpmicro.com).

    数据手册的模拟功能是全系列共用的一张表，按各 SoC 的 hpm_soc_ip.h 只留它有的外设：HPM5301
    没有 ADC1、DAC 和运放。封装取自数据手册的订购型号；手册没有列出的 SoC 不进数据。
    The analog functions of the datasheet are one table for the whole series; each SoC keeps
    only the peripherals its hpm_soc_ip.h declares: a HPM5301 has no ADC1, DAC or op-amp. The
    packages come from the ordering part numbers of the datasheet; a SoC the datasheet does not
    list stays out of the data.
    """
    if commit is None:
        commit = subprocess.run(
            ["git", "-C", str(sdk), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    balls, analog = read_hpm_balls(datasheet)
    ordered = read_hpm_packages(datasheet)
    soc_dirs = [
        soc_dir
        for soc_dir in sorted((sdk / "soc" / series).glob("*"))
        if (soc_dir / "hpm_iomux.h").is_file()
    ]
    # 系列里任一 SoC 声明过的外设：只有这些按实例过滤，JTAG、XPI0 等不在 hpm_soc_ip.h 里的保留。
    # The peripherals any SoC of the series declares: only these are filtered by instance;
    # JTAG, XPI0 and others that hpm_soc_ip.h does not list stay.
    series_ip = set().union(*(hpm_ip_instances(soc_dir) for soc_dir in soc_dirs))
    socs = {}
    for soc_dir in soc_dirs:
        if soc_dir.name not in ordered:
            print(
                f"{soc_dir.name}: not among the ordering part numbers of {datasheet.name}; skipped"
            )
            continue
        ip = hpm_ip_instances(soc_dir)
        signals = read_hpm_signals(soc_dir)
        # 模拟功能（ADC、ACMP、OPA 的输入输出）补进信号表；数字头文件里没有它们。
        # The analog functions (the inputs and outputs of ADC, ACMP and OPA) join the signal
        # lists; the digital header does not have them.
        for pad, names in analog.items():
            known = {name for name, _ in signals.get(pad, [])}
            signals.setdefault(pad, []).extend([name, None] for name in names if name not in known)
        for pad, entries in signals.items():
            signals[pad] = [
                entry
                for entry in entries
                if hpm_signal_instance(entry[0]) in ip
                or hpm_signal_instance(entry[0]) not in series_ip
            ]
        all_packages = dict.fromkeys(pkg for pkg_balls in balls.values() for pkg in pkg_balls)
        packages = {}
        for package in all_packages:
            if package not in ordered[soc_dir.name]:
                continue
            pins = []
            for name, package_balls in sorted(balls.items()):
                pin_type = hpm_pin_type(name)
                if pin_type == "GPIO" and name not in signals:
                    continue
                pin_signals = signals.get(name, []) if pin_type == "GPIO" else []
                for ball in package_balls.get(package, []):
                    pins.append([ball, name, pin_type, None, pin_signals])
            pins.sort(key=lambda pin: (len(pin[0]), pin[0]))
            packages[package] = pins
        socs[soc_dir.name] = {"packages": packages}
    return {
        "source": {
            "vendor": "HPMicro",
            "dataset": f"hpm_sdk soc/{series}/*/hpm_iomux.h; {datasheet.stem} pin tables",
            "commit": commit,
            "license": "BSD-3-Clause",
        },
        "socs": socs,
    }
