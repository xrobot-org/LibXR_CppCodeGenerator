"""MSPM0 SysConfig 工程（.syscfg）引脚信号识别与配置映射（libxr pins -d）。
MSPM0 SysConfig (.syscfg) pin signal recognition and config entry mapping (libxr pins -d).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from libxr import pin_layout
from libxr.pin_layout import Pin, PinLayout

SYSCFG_ARGS = re.compile(r"^[ \t]*(?://|\*)?[ \t]*@(v2)?[Cc]li[Aa]rgs[ \t]+(.*)$", re.M)


@dataclass
class Syscfg:
    """一个 .syscfg 的 @cliArgs 里的器件、封装和板子；没有的为 None。
    The device, package and board in the @cliArgs of a .syscfg; None for what it does not give.
    """

    device: str | None = None
    package: str | None = None
    board: str | None = None


def cli_option(arguments: str, name: str) -> str | None:
    """@cliArgs 的参数串中 --name 的值（带引号或不带）。
    The value of --name in the argument string of an @cliArgs, quoted or not.
    """
    match = re.search(rf'--{name}[ \t]+(?:"([^"]*)"|(\S+))', arguments)
    return (match.group(1) if match.group(1) is not None else match.group(2)) if match else None


def read_syscfg(path: Path) -> Syscfg:
    """读 .syscfg 开头的 @cliArgs 和 @v2CliArgs（后者在后，覆盖前者）。
    Read the @cliArgs and @v2CliArgs at the top of a .syscfg (the latter comes last and overrides
    the former).
    """
    info = Syscfg()
    text = path.read_text(encoding="utf-8", errors="replace")
    for _, arguments in sorted(SYSCFG_ARGS.findall(text), key=lambda found: found[0] == "v2"):
        info.device = cli_option(arguments, "device") or info.device
        info.package = cli_option(arguments, "package") or info.package
        board = cli_option(arguments, "board")
        info.board = board.rsplit("/", 1)[-1] if board else info.board
    return info


@cache
def load_boards() -> dict:
    """MSPM0 SDK 的板子（LP_MSPM0G3507 等）到器件和封装。
    The boards of the MSPM0 SDK (LP_MSPM0G3507, ...) to their device and package.
    """
    path = pin_layout.DATA / "mspm0_boards.json"
    return json.loads(path.read_text(encoding="utf-8"))["boards"]


SYSCFG_MODULE = re.compile(
    r'^const\s+(\w+)\s*=\s*scripting\.addModule\(\s*"/ti/driverlib/(\w+)"', re.M
)
SYSCFG_INSTANCE = re.compile(r"^const\s+(\w+)\s*=\s*(\w+)\.addInstance\(\)", re.M)
SYSCFG_ASSIGNMENT = re.compile(r"^(\w+)((?:\.[$\w]+|\[\d+\])+)\s*=\s*(.+?);\s*$", re.M)
SYSCFG_GPIO_PIN = re.compile(r"^\.associatedPins\[(\d+)\]\.pin\.\$assign$")
SYSCFG_GPIO_PIN_SUGGESTED = re.compile(r"^\.associatedPins\[(\d+)\]\.pin\.\$suggestSolution$")
SYSCFG_GPIO_NAME = re.compile(r"^\.associatedPins\[(\d+)\]\.\$name$")
SYSCFG_PERIPH_PIN = re.compile(r"^\.peripheral\.(\w*Pin\w*)\.\$assign$")
SYSCFG_PERIPH_PIN_SUGGESTED = re.compile(r"^\.peripheral\.(\w*Pin\w*)\.\$suggestSolution$")
SYSCFG_ADC_PIN = re.compile(r"^[Aa][Dd][Cc]Pin(\d+)$")
SYSCFG_GPIO_ASSIGNED = re.compile(r"^\.associatedPins\[(\d+)\]\.assigned(Pin|Port)$")
IDENTIFIER = re.compile(r"[A-Za-z_]\w*")


def syscfg_value(text: str):
    """.syscfg 中赋值的右边：字符串、数字、布尔值和数组按其类型，表达式原样保留为字符串。
    The right side of an assignment in a .syscfg: strings, numbers, booleans and arrays as what
    they are; an expression is kept as written, as a string.
    """
    text = text.strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    if re.fullmatch(r"0[xX][0-9a-fA-F]+", text):
        return int(text, 16)
    return text


def read_syscfg_settings(path: Path) -> dict[str, dict]:
    """.syscfg 中每个外设的设置：外设实例（UART0）-> 模块、名字（UART_0）和参数。
    The settings of each peripheral in a .syscfg: the peripheral instance (UART0) -> its module,
    its name (UART_0) and its parameters.

    SysConfig 的配置是脚本：UART1.targetBaudRate = 9600; 和 UART1.peripheral.$assign = "UART0";。
    变量 UART1 是模块 UART 的一个实例，peripheral.$assign（用户指定）或 $suggestSolution（求解器
    给出）说明它用的外设。引脚的指定和求解器内部的 $ 项不是设置，不收。
    The configuration of SysConfig is a script: UART1.targetBaudRate = 9600; and
    UART1.peripheral.$assign = "UART0";. The variable UART1 is an instance of the module UART, and
    peripheral.$assign (the user's) or $suggestSolution (the solver's) names the peripheral it
    uses. The assignment of pins and the solver's own $ items are not settings and are left out.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"^[ \t]*//.*$", "", text, flags=re.M)
    modules = {var: module for var, module in SYSCFG_MODULE.findall(text)}
    instances = {
        var: modules[module] for var, module in SYSCFG_INSTANCE.findall(text) if module in modules
    }
    found: dict[str, dict] = {}
    for var, tail, value in SYSCFG_ASSIGNMENT.findall(text):
        if var not in instances:
            continue
        entry = found.setdefault(
            var,
            {
                "module": instances[var],
                "name": None,
                "assigned": None,
                "suggested": None,
                "params": {},
            },
        )
        if tail == ".$name":
            entry["name"] = syscfg_value(value)
        elif tail == ".peripheral.$assign":
            entry["assigned"] = syscfg_value(value)
        elif tail == ".peripheral.$suggestSolution":
            entry["suggested"] = syscfg_value(value)
        elif not tail.startswith(".peripheral.") and "$" not in tail:
            entry["params"][tail.lstrip(".")] = syscfg_value(value)
    settings = {}
    for entry in found.values():
        peripheral = entry["assigned"] or entry["suggested"]
        if peripheral:
            settings[peripheral] = {
                "module": entry["module"],
                "name": entry["name"],
                "params": entry["params"],
            }
    return settings


def peripheral_entry(pin: Pin, instance: str, member: str) -> dict:
    """外设引脚的叠加项：在引脚的信号表中认出 <外设>.<功能>；认不出时按成员名原样给出。
    The overlay entry of a peripheral pin: recognize <peripheral>.<function> among the signals of
    the pin; without a match the signal is given from the member name as it is.

    成员名是 SysConfig 的引脚成员：rxPin、cs0Pin、OutPin、adcPin3（数字是 ADC 的通道）。
    The member is a pin member of SysConfig: rxPin, cs0Pin, OutPin, adcPin3 (the digit is the
    channel of the ADC).

    TI 对 CANFD 的功能名带 CAN 前缀（CANRX、CANTX），成员名没有，按后缀核对。
    TI names the functions of a CANFD with the CAN prefix (CANRX, CANTX) that the member names
    leave out, so the check also accepts the suffix.
    """
    adc = SYSCFG_ADC_PIN.match(member)
    target = adc.group(1) if adc else member.replace("Pin", "").upper()
    candidates = [s for s in pin.signals if "." in s and s.split(".", 1)[0] == instance]
    chosen = None
    if len(candidates) == 1:
        chosen = candidates[0]
    else:
        for signal in candidates:
            function = signal.split(".", 1)[1]
            if function.upper() == target or (target and function.upper().endswith(target)):
                chosen = signal
                break
    return {
        "signal": chosen or f"{instance}.{target}",
        "peripheral": instance,
        "kind": re.sub(r"\d+$", "", instance),
        "function": chosen.split(".", 1)[1] if chosen else target,
        "matched": chosen is not None,
    }


def mspm0_gpio_name(group: str, name: str) -> tuple[str, bool]:
    """MSPM0 GPIO 对象名（libxr parse 和 libxr pins 共用）：引脚 $name 去掉 PIN_ 前缀
    （PIN_LED1 -> LED1）；去掉后不是合法标识符时（SysConfig 的默认名 PIN_0 -> 0）是小写的组名
    加引脚名（gpio_btn_pin_0）。第二项说明是否用了后一种。
    The name of an MSPM0 GPIO object (shared by libxr parse and libxr pins): the pin $name
    without its PIN_ prefix (PIN_LED1 -> LED1); when that is not a valid identifier (the
    SysConfig default PIN_0 -> 0), the lower-case group plus pin name (gpio_btn_pin_0). The
    second item says whether the latter was used.
    """
    label = name[4:] if name.startswith("PIN_") else name
    if IDENTIFIER.fullmatch(label):
        return label, False
    return re.sub(r"\W", "_", f"{group}_{name}".lower()), True


def syscfg_assignments(path: Path, layout: PinLayout) -> dict[str, dict]:
    """.syscfg 中 MSPM0 的已选信号：引脚名 -> 信号及其识别结果。
    The selected signals of an MSPM0 in a .syscfg: pin name -> signal and what it was recognized
    as.

    外设引脚是 <实例>.peripheral.<功能>Pin.$assign（<实例> 取 peripheral.$assign 指定的外设，
    功能按引脚的信号表核对），GPIO 是 <变量>.associatedPins[i].pin.$assign，或 TI 例程的端口
    加引脚号写法（组的 port 或引脚的 assignedPort，加 assignedPin）；标签是 libxr gen 生成的
    对象名（mspm0_gpio_name）。求解器选的 $suggestSolution 兜底，$assign 优先；DMA 通道和
    clockTree 的晶振引脚不收。
    A peripheral pin is <instance>.peripheral.<function>Pin.$assign (the instance is the
    peripheral peripheral.$assign names, and the function is checked against the signals of the
    pin), a GPIO one is <variable>.associatedPins[i].pin.$assign or the port plus pin number
    form of TI's examples (the port of the group or the assignedPort of the pin, with
    assignedPin); the label is the object name libxr gen generates (mspm0_gpio_name). The
    solver's $suggestSolution is the fallback, and $assign wins; the DMA channels and the
    oscillator pins of the clock tree are left out.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"^[ \t]*//.*$", "", text, flags=re.M)
    modules = {var: module for var, module in SYSCFG_MODULE.findall(text)}
    # 单例外设（DAC12 等）没有 addInstance，直接配在模块变量上。
    # A singleton peripheral (DAC12, ...) has no addInstance; the module variable is configured
    # directly.
    instances = dict(modules)
    instances.update(
        {var: modules[module] for var, module in SYSCFG_INSTANCE.findall(text) if module in modules}
    )
    peripheral_of: dict[str, str] = {}
    periph_pin: dict[tuple[str, str], str] = {}
    gpio_pin: dict[tuple[str, int], str] = {}
    gpio_label: dict[tuple[str, int], str] = {}
    # 端口加引脚号写法：(变量, 引脚序号) -> 端口（序号 -1 是组的 port）或引脚号。
    # The port plus pin number form: (variable, pin index) -> port (index -1 is the port of the
    # group) or pin number.
    gpio_port: dict[tuple[str, int], str] = {}
    gpio_line: dict[tuple[str, int], str] = {}
    for var, tail, value in SYSCFG_ASSIGNMENT.findall(text):
        if var not in instances:
            continue
        if tail == ".port" and instances[var] == "GPIO":
            gpio_port[(var, -1)] = syscfg_value(value)
            continue
        assigned_member = SYSCFG_GPIO_ASSIGNED.match(tail)
        if assigned_member and instances[var] == "GPIO":
            key = (var, int(assigned_member.group(1)))
            target = gpio_line if assigned_member.group(2) == "Pin" else gpio_port
            target[key] = str(syscfg_value(value))
            continue
        if tail == ".peripheral.$assign":
            peripheral_of[var] = syscfg_value(value)
        elif tail == ".peripheral.$suggestSolution":
            peripheral_of.setdefault(var, syscfg_value(value))
        elif tail == ".$name" and instances[var] == "GPIO":
            # 组的 $name 是没有引脚 $name 时的标签。
            # The $name of the group is the label when a pin has no $name of its own.
            gpio_label[(var, -1)] = syscfg_value(value)
            continue
        index = SYSCFG_GPIO_NAME.match(tail)
        if index:
            gpio_label[(var, int(index.group(1)))] = syscfg_value(value)
            continue
        member = SYSCFG_PERIPH_PIN.match(tail) or SYSCFG_PERIPH_PIN_SUGGESTED.match(tail)
        if member:
            key = (var, member.group(1))
            # $assign 覆盖同名的 $suggestSolution。
            # $assign overrides a $suggestSolution of the same member.
            if member.re is SYSCFG_PERIPH_PIN or key not in periph_pin:
                periph_pin[key] = syscfg_value(value)
            continue
        gpio = SYSCFG_GPIO_PIN.match(tail) or SYSCFG_GPIO_PIN_SUGGESTED.match(tail)
        if gpio:
            key = (var, int(gpio.group(1)))
            if gpio.re is SYSCFG_GPIO_PIN or key not in gpio_pin:
                gpio_pin[key] = syscfg_value(value)
    for (var, index), line in gpio_line.items():
        port = re.fullmatch(
            r"PORT([A-Z])", str(gpio_port.get((var, index), gpio_port.get((var, -1))))
        )
        if (var, index) not in gpio_pin and port and line.isdigit():
            gpio_pin[(var, index)] = f"P{port.group(1)}{int(line)}"
    by_name = {pin.name: pin for pin in layout.pins}
    assigned: dict[str, dict] = {}
    for (var, member), pin_name in periph_pin.items():
        instance = peripheral_of.get(var)
        pin = by_name.get(pin_name) if instance else None
        if pin is not None:
            assigned[pin.name] = peripheral_entry(pin, instance, member)
    for (var, index), pin_name in gpio_pin.items():
        pin = by_name.get(pin_name)
        if pin is None:
            continue
        port_line = pin_layout.gpio_port_and_line(pin.name)
        entry = {
            "signal": pin.name,
            "peripheral": f"GPIO{port_line[0]}" if port_line else "GPIO",
            "kind": "GPIO",
            "function": f"P{port_line[1]}" if port_line else "GPIO",
            "matched": pin.name in pin.signals,
        }
        name = gpio_label.get((var, index))
        if name:
            entry["label"] = mspm0_gpio_name(gpio_label.get((var, -1)) or var, name)[0]
        assigned[pin.name] = entry
    return assigned


def mspm0_config_entries(
    instance: str,
    kind: str,
    functions: dict,
    settings: dict,
    sysconfig: dict | None,
) -> list[dict]:
    """MSPM0 已选外设在 libxr_config.yaml 中的设置条目；不生成设置时为空。
    The config entries of a selected MSPM0 peripheral in libxr_config.yaml; empty when no
    settings are generated.
    """
    from libxr import pin_project

    params = (sysconfig or {}).get("params", {})
    # 与 libxr parse 一致：只有控制器模式的 I2C 和 SPI 生成对象（I2C 的
    # basicEnableController 默认关闭，SPI 的 mode 默认 CONTROLLER）。
    # As libxr parse decides: only an I2C and an SPI in controller mode generate objects
    # (basicEnableController of an I2C is off by default, mode of an SPI is CONTROLLER).
    if kind == "I2C" and params.get("basicEnableController") is not True:
        return []
    if kind == "SPI" and str(params.get("mode", "CONTROLLER")) != "CONTROLLER":
        return []
    if kind in ("UART", "I2C", "SPI"):
        return [pin_project.keyed_config_entry(settings, kind, instance.lower())]
    if kind in ("TIMA", "TIMG") and sysconfig and sysconfig.get("module") == "PWM":
        return [
            pin_project.keyed_config_entry(settings, "PWM", f"pwm_{instance.lower()}_c{n}")
            for n in pin_project.channel_numbers(functions, r"CCP(\d+)")
        ]
    return []
