"""HPM Pinmux 工程（.hpmpc）引脚信号识别与配置映射（libxr pins -d）。
HPM Pinmux (.hpmpc) pin signal recognition and config entry mapping (libxr pins -d).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from xr_syntax.i18n import tr

from libxr import pin_layout, pin_layout_hpm
from libxr.pin_layout import PinLayout

HPM_DIRECTIVE = re.compile(r"^[ \t]*#[ \t]*(if|ifdef|ifndef|elif|else|endif)\b")
HPM_CALL = re.compile(r"\b(\w+)\s*\(\s*(?:void\s*)?\)\s*;")
HPM_MAIN = re.compile(r"\bmain\s*\([^)]*\)\s*\{")
# C 源码里的注释和字面量：块注释、行注释、字符串和字符常量（带转义）。
# The comments and literals of C source: block comments, line comments, string and character
# constants (with escapes).
C_COMMENT_OR_LITERAL = re.compile(
    r"/\*.*?\*/|//[^\n]*|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'", re.S
)
# .hpmpc 里 gpiom 管理器的 gpioController 值：1 是 SoC 的 GPIO0（工具为它生成
# gpiom_soc_gpio0），HPMGPIO 只驱动这一个控制器；没写时就是它。
# The gpioController value of the gpiom manager of a .hpmpc: 1 is the GPIO0 of the SoC (the
# tool generates gpiom_soc_gpio0 for it), the only controller HPMGPIO drives; it is the one
# when none is written.
HPM_GPIO0_CONTROLLER = "1"


def hpm_canonical(signal: str) -> str:
    """.hpmpc 的信号（UART0.A.TXD、GPIO.A.A[10]）到 hpm_iomux.h 的宏名（UART0_TXD、GPIO_A_10）：
    去掉中间的 IOC 通道字母，方括号换成下划线。
    The signal of a .hpmpc (UART0.A.TXD, GPIO.A.A[10]) to the macro name of hpm_iomux.h
    (UART0_TXD, GPIO_A_10): the IOC channel letter in the middle goes, and brackets become
    underscores.
    """
    parts = signal.split(".")
    if len(parts) == 3:
        parts = [parts[0], parts[2]]
    return "_".join(parts).replace("[", "_").replace("]", "")


@dataclass
class HpmFunction:
    """.hpmpc 的一个 pinmux 函数：选中的引脚（pad -> 信号和 pad 设置）和 gpiom 写下的 GPIO 设置。
    One pinmux function of a .hpmpc: the selected pins (pad -> signal and pad settings) and the
    GPIO settings the gpiom manager wrote.
    """

    pins: dict[str, dict]
    gpiom: dict[str, dict]


@dataclass
class HpmProject:
    """一个 .hpmpc：SoC（大写，没有给出时为 None）、封装和各 pinmux 函数，按文件中的顺序。
    One .hpmpc: the SoC (upper case, None when not given), the package and the pinmux functions,
    in file order.
    """

    path: Path
    soc: str | None
    package: str | None
    functions: dict[str, HpmFunction]


def _mapping(value, what: str, path: Path) -> dict:
    """value 本身（映射），null 为空映射；其他值抛出说明 what 的 ValueError。
    value itself when it is a mapping, an empty mapping for null; any other value raises a
    ValueError that names what.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(
            tr(
                f"{path}: {what} is not a mapping; export the project again from the HPM Pinmux "
                "Tool",
                f"{path}：{what} 不是映射；请从 HPM Pinmux Tool 重新导出工程",
            )
        )
    return value


def read_hpmpc(path: Path) -> HpmProject:
    """读一个 .hpmpc（允许 UTF-8 BOM）。info 和 pinmux 缺失或类型不对时抛出 ValueError；值为
    null 的 managers、gpiom 和 selectPins 当作空。SoC 名换成大写。
    Read a .hpmpc (a UTF-8 BOM is allowed). A missing or mistyped info or pinmux raises
    ValueError; a null managers, gpiom or selectPins counts as empty. The SoC name is put in
    upper case.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(
            tr(f"{path}: not a readable .hpmpc: {error}", f"{path}：无法读取的 .hpmpc：{error}")
        ) from error
    content = _mapping(_mapping(document, "the file", path).get("content"), "content", path)
    if "info" not in content or "pinmux" not in content:
        raise ValueError(
            tr(
                f"{path}: no info or pinmux in content; export the project again from the HPM "
                "Pinmux Tool",
                f"{path}：content 中没有 info 或 pinmux；请从 HPM Pinmux Tool 重新导出工程",
            )
        )
    info = _mapping(content["info"], "content.info", path)
    soc = info.get("socName")
    soc = soc.strip().upper() if isinstance(soc, str) and soc.strip() else None
    package = info.get("packageName")
    raw = _mapping(
        _mapping(content["pinmux"], "content.pinmux", path).get("functions"),
        "content.pinmux.functions",
        path,
    )
    functions: dict[str, HpmFunction] = {}
    for name, function in raw.items():
        where = f"content.pinmux.functions.{name}"
        function = _mapping(function, where, path)
        pins = {}
        for pad, selection in _mapping(
            function.get("selectPins"), f"{where}.selectPins", path
        ).items():
            selection = _mapping(selection, f"{where}.selectPins.{pad}", path)
            signal = selection.get("signal")
            if not isinstance(signal, str) or not signal:
                continue
            pins[str(pad)] = {
                "signal": signal,
                "padCtls": _mapping(
                    selection.get("padCtls"), f"{where}.selectPins.{pad}.padCtls", path
                ),
            }
        managers = _mapping(function.get("managers"), f"{where}.managers", path)
        gpiom = {
            str(pad): _mapping(value, f"{where}.managers.gpiom.{pad}", path)
            for pad, value in _mapping(
                managers.get("gpiom"), f"{where}.managers.gpiom", path
            ).items()
        }
        functions[str(name)] = HpmFunction(pins, gpiom)
    return HpmProject(path, soc, package if isinstance(package, str) else None, functions)


def _blank(match: re.Match) -> str:
    """注释或字面量换成同样多的空白，换行保留，使行号和预处理指令的位置不变。
    A comment or literal replaced by as much white space, the newlines kept, so the lines and
    the places of the preprocessor directives stay.
    """
    return re.sub(r"[^\n]", " ", match.group(0))


def hpm_main_calls(main_c: Path, functions) -> tuple[list[str], list[str]]:
    """main.c 的 main 函数体里调用的 pinmux 函数（functions 中的名字），按调用顺序：预处理
    条件外的和条件里的（O2：后者不算，例如 rmcs 的 JTAG 共用引脚）。注释和字符串里的不算，
    辅助函数里的不算；main.c 不存在或没有 main 时都为空。
    The pinmux functions (names in functions) that the body of main in main.c calls, in call
    order: those outside preprocessor conditions and those inside one (O2: the latter do not
    count, such as the rmcs JTAG shared pins). Calls in comments and strings or in a helper
    function do not count; both are empty when main.c or its main does not exist.
    """
    if not main_c.is_file():
        return [], []
    text = C_COMMENT_OR_LITERAL.sub(_blank, main_c.read_text(encoding="utf-8", errors="replace"))
    start = HPM_MAIN.search(text)
    if start is None:
        return [], []
    # main 的函数体：从它的 { 数到配对的 }。
    # The body of main: from its { to the matching }.
    depth, end = 0, len(text)
    for index in range(start.end() - 1, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                end = index
                break
    called: list[str] = []
    conditional: list[str] = []
    condition = 0
    offset = 0
    for line in text.splitlines(keepends=True):
        line_start, offset = offset, offset + len(line)
        directive = HPM_DIRECTIVE.match(line)
        if directive:
            if directive.group(1) in ("if", "ifdef", "ifndef"):
                condition += 1
            elif directive.group(1) == "endif":
                condition = max(0, condition - 1)
            continue
        for call in HPM_CALL.finditer(line):
            position = line_start + call.start()
            name = call.group(1)
            if not start.end() <= position < end or name not in functions:
                continue
            target = conditional if condition else called
            if name not in target:
                target.append(name)
    return called, [name for name in conditional if name not in called]


def hpm_called_functions(main_c: Path, functions) -> list[str]:
    """main.c 的 main 在预处理条件外调用的 pinmux 函数，按调用顺序（见 hpm_main_calls）。
    The pinmux functions that main in main.c calls outside preprocessor conditions, in call
    order (see hpm_main_calls).
    """
    return hpm_main_calls(main_c, functions)[0]


def hpm_active_functions(main_c: Path, functions) -> list[str]:
    """读引脚的 pinmux 函数：main.c 在预处理条件外调用的、.hpmpc 里存在的函数。main.c 不存在
    或根本没有调用任何 pinmux 函数时退回 init_bsp_pins；调用全在预处理条件里时不退回（O2：
    条件里的函数不读，包括 init_bsp_pins）。
    The pinmux functions the pins are read from: those of the .hpmpc that the root main.c calls
    outside preprocessor conditions. The fallback is init_bsp_pins when main.c does not exist or
    calls no pinmux function at all; there is no fallback when every call sits inside a
    condition (O2: a function in a condition is not read, init_bsp_pins included).
    """
    called, conditional = hpm_main_calls(main_c, functions)
    if called or conditional:
        return called
    return ["init_bsp_pins"] if "init_bsp_pins" in functions else []


def hpm_selections(
    project: HpmProject, active: list[str]
) -> tuple[list[dict], list[tuple[str, str, str, str, str]]]:
    """活动函数选中的引脚，按选择顺序：[{pad, signal, padCtls, gpiom, function}]；同一 pad 被
    后一个函数再次选中时替换前面的记录，并记进冲突 (pad, 前一个函数, 信号, 后一个函数, 信号)。
    The pins the active functions select, in selection order: [{pad, signal, padCtls, gpiom,
    function}]; a pad selected again by a later function replaces the earlier record and is
    recorded as a conflict (pad, earlier function, signal, later function, signal).
    """
    selections: dict[str, dict] = {}
    conflicts = []
    for name in active:
        function = project.functions[name]
        for pad, selection in function.pins.items():
            previous = selections.get(pad)
            if previous is not None and previous["function"] != name:
                conflicts.append(
                    (pad, previous["function"], previous["signal"], name, selection["signal"])
                )
            # 后一个为准，记录留在原来的位置。
            # The later one wins, and the record keeps its place.
            selections[pad] = {
                "pad": pad,
                "signal": selection["signal"],
                "padCtls": selection["padCtls"],
                "gpiom": function.gpiom.get(pad, {}),
                "function": name,
            }
    return list(selections.values()), conflicts


def hpm_gpio_controller(gpiom: dict) -> str:
    """gpiom 设置里引脚分给的 GPIO 控制器（工具的编号）；没写时是 GPIO0。
    The GPIO controller the gpiom settings assign the pin to (the tool's number); GPIO0 when
    none is written.
    """
    return str(gpiom.get("gpioController") or HPM_GPIO0_CONTROLLER)


def hpm_conflict_message(
    hpmpc: Path, pad: str, first: str, first_signal: str, second: str, second_signal: str
) -> str:
    """两个活动函数选中同一个 pad 的警告。
    The warning about two active functions selecting the same pad.
    """
    return tr(
        f"{hpmpc}: {pad} is selected by both {first} ({first_signal}) and {second} "
        f"({second_signal}); the later one wins",
        f"{hpmpc}：{pad} 同时被 {first}（{first_signal}）和 {second}（{second_signal}）选中；"
        "以后一个为准",
    )


def hpm_assignments(hpmpc: Path, main_c: Path, layout: PinLayout) -> dict[str, dict]:
    """.hpmpc 里 main.c 调用的 pinmux 函数的已选信号：引脚名 -> 信号及其识别结果。
    The selected signals of the pinmux functions of the .hpmpc that the root main.c calls: pin name ->
    signal and what it was recognized as.

    信号是工具的三段式（UART0.A.TXD），化成 hpm_iomux.h 的宏名（UART0_TXD）后按引脚的信号表
    核对；GPIO 的（GPIO.A.A[10]）与 MSPM0 一样算普通用法。.hpmpc 不带名字，没有标签。
    A signal is the tool's three-part form (UART0.A.TXD), checked against the signals of the pin
    as the macro name of hpm_iomux.h (UART0_TXD); a GPIO one (GPIO.A.A[10]) counts as the plain
    use like MSPM0. The .hpmpc carries no names, so there is no label.
    """
    project = read_hpmpc(hpmpc)
    by_name = {pin.name: pin for pin in layout.pins}
    assigned: dict[str, dict] = {}
    selections, conflicts = hpm_selections(project, hpm_active_functions(main_c, project.functions))
    for pad, first, first_signal, second, second_signal in conflicts:
        logging.warning(
            hpm_conflict_message(hpmpc, pad, first, first_signal, second, second_signal)
        )
    for selection in selections:
        pin = by_name.get(selection["pad"])
        if pin is None:
            continue
        canonical = hpm_canonical(selection["signal"])
        if canonical.startswith("GPIO_"):
            port_line = pin_layout.gpio_port_and_line(pin.name)
            assigned[pin.name] = {
                "signal": canonical,
                "peripheral": f"GPIO{port_line[0]}" if port_line else "GPIO",
                "kind": "GPIO",
                "function": f"P{int(port_line[1])}" if port_line else "GPIO",
                "matched": canonical in pin.signals,
            }
            controller = hpm_gpio_controller(selection["gpiom"])
            if controller != HPM_GPIO0_CONTROLLER:
                assigned[pin.name]["gpio_controller"] = controller
            continue
        recognized = pin_layout_hpm.recognize_hpm(canonical)
        instance, kind, pin_function = recognized or (canonical, "", "")
        assigned[pin.name] = {
            "signal": canonical,
            "peripheral": instance,
            "kind": kind,
            "function": pin_function,
            "matched": canonical.startswith("USBPHY_") or canonical in pin.signals,
        }
    return assigned


def hpm_config_entries(
    instance: str,
    kind: str,
    functions: dict,
    settings: dict,
    model: str | None = None,
) -> list[dict]:
    """HPM 已选外设在 libxr_config.yaml 中的设置条目；不生成设置时为空。
    The config entries of a selected HPM peripheral in libxr_config.yaml; empty when no settings
    are generated.
    """
    from libxr import pin_project

    # 与 libxr parse 一致：缺 SCL 或 SDA 的 I2C 不生成。
    # As libxr parse decides: an I2C without SCL or SDA is not generated.
    if kind == "I2C" and {"SCL", "SDA"} <= set(functions):
        return [pin_project.keyed_config_entry(settings, "I2C", instance.lower())]
    # GPTMR 的 PWM 只在 SoC 没有 PWM 外设时生成（与解析一致）。
    # A PWM on a GPTMR is generated only when the SoC has no PWM peripheral, as parsed.
    if kind == "GPTMR" and not (model and pin_layout_hpm.hpm_soc_has_pwm(model)):
        return [
            pin_project.keyed_config_entry(settings, "PWM", f"pwm_{instance.lower()}_ch{n}")
            for n in pin_project.channel_numbers(functions, r"COMP_(\d+)")
        ]
    if kind == "PWM":
        return [
            pin_project.keyed_config_entry(settings, "PWM", f"pwm_{instance.lower()}_ch{n}")
            for n in pin_project.channel_numbers(functions, r"P_(\d+)")
        ]
    if instance == "USBPHY" and {"USB_DM", "USB_DP"} <= set(functions):
        return [pin_project.keyed_config_entry(settings, "USB", "usb0")]
    if kind == "GPIO":
        values = settings.get("GPIO") if isinstance(settings.get("GPIO"), dict) else {}
        params = {}
        for pin_name in functions.values():
            port_line = pin_layout.gpio_port_and_line(pin_name)
            if port_line is None:
                continue
            # 名字的规则与解析器的一致：p 加端口小写字母加线号（PA03 -> pa3）；文件里的键
            # 不分大小写，保留文件的写法（与 libxr gen 一样）。
            # The rule of the name is the parser's: p, the lower-case port letter and the
            # line (PA03 -> pa3); the key of the file matches in any case and keeps the
            # file's spelling (as in libxr gen).
            name = f"p{port_line[0].lower()}{int(port_line[1]):d}"
            key = next((key for key in values if str(key).lower() == name), name)
            params[key] = values.get(key)
        if not params:
            return []
        return [{"section": "GPIO", "key": None, "present": bool(values), "params": params}]
    return []
