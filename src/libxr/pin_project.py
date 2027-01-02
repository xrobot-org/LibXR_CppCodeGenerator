"""libxr pins -d：把工程里已选的引脚信号叠加到布局上，并对应到 libxr_config.yaml 的外设设置。
libxr pins -d: overlay the pin signals a project has selected on the layout, and tie them to the
peripheral settings of libxr_config.yaml.

STM32 的已选信号来自 CubeMX 的 .ioc（Pxn.Signal），MSPM0 的来自根目录 SysConfig 工程
（.syscfg）的 $assign 行（求解器选的 $suggestSolution 作兜底），HPM 的来自 boards/ 下 .hpmpc
里 main.c 调用的 pinmux 函数。信号按布局中该引脚的可选信号核对；核对不上的原样给出，
matched 为 false。
The selected signals of an STM32 come from the CubeMX .ioc (Pxn.Signal), those of an MSPM0 from
the $assign lines of a SysConfig project (.syscfg) in the root (the solver's $suggestSolution
as the fallback), and those of an HPM from the pinmux functions of the .hpmpc under boards/
that the root main.c calls. A signal is checked against the selectable signals of its pin in the
layout; one that does not match is given as it is, with matched false.
"""

import re
from pathlib import Path

import yaml
from xr_syntax.i18n import tr

from libxr import pin_layout
from libxr.pin_layout import PinLayout
from libxr.pin_project_hpm import (
    C_COMMENT_OR_LITERAL,
    HPM_CALL,
    HPM_DIRECTIVE,
    HPM_GPIO0_CONTROLLER,
    HPM_MAIN,
    HpmFunction,
    HpmProject,
    _blank,
    _mapping,
    hpm_active_functions,
    hpm_assignments,
    hpm_called_functions,
    hpm_canonical,
    hpm_config_entries,
    hpm_conflict_message,
    hpm_gpio_controller,
    hpm_main_calls,
    hpm_selections,
    read_hpmpc,
)
from libxr.pin_project_mspm0 import (
    IDENTIFIER,
    SYSCFG_ADC_PIN,
    SYSCFG_ARGS,
    SYSCFG_ASSIGNMENT,
    SYSCFG_GPIO_ASSIGNED,
    SYSCFG_GPIO_NAME,
    SYSCFG_GPIO_PIN,
    SYSCFG_GPIO_PIN_SUGGESTED,
    SYSCFG_INSTANCE,
    SYSCFG_MODULE,
    SYSCFG_PERIPH_PIN,
    SYSCFG_PERIPH_PIN_SUGGESTED,
    Syscfg,
    cli_option,
    load_boards,
    mspm0_config_entries,
    mspm0_gpio_name,
    peripheral_entry,
    read_syscfg,
    read_syscfg_settings,
    syscfg_assignments,
    syscfg_value,
)
from libxr.pin_project_stm32 import (
    STM32_SECTIONS,
    USB_KEYS,
    find_pin,
    read_ioc,
    resolve_stm32,
    stm32_assignments,
    stm32_config_entries,
)

__all__ = [
    "STM32_SECTIONS",
    "USB_KEYS",
    "read_ioc",
    "find_pin",
    "resolve_stm32",
    "stm32_assignments",
    "stm32_config_entries",
    "SYSCFG_ARGS",
    "Syscfg",
    "cli_option",
    "read_syscfg",
    "load_boards",
    "SYSCFG_MODULE",
    "SYSCFG_INSTANCE",
    "SYSCFG_ASSIGNMENT",
    "SYSCFG_GPIO_PIN",
    "SYSCFG_GPIO_PIN_SUGGESTED",
    "SYSCFG_GPIO_NAME",
    "SYSCFG_PERIPH_PIN",
    "SYSCFG_PERIPH_PIN_SUGGESTED",
    "SYSCFG_ADC_PIN",
    "SYSCFG_GPIO_ASSIGNED",
    "IDENTIFIER",
    "syscfg_value",
    "read_syscfg_settings",
    "peripheral_entry",
    "mspm0_gpio_name",
    "syscfg_assignments",
    "mspm0_config_entries",
    "HPM_DIRECTIVE",
    "HPM_CALL",
    "HPM_MAIN",
    "C_COMMENT_OR_LITERAL",
    "HPM_GPIO0_CONTROLLER",
    "HpmFunction",
    "HpmProject",
    "_mapping",
    "read_hpmpc",
    "_blank",
    "hpm_main_calls",
    "hpm_called_functions",
    "hpm_active_functions",
    "hpm_selections",
    "hpm_assignments",
    "hpm_gpio_controller",
    "hpm_conflict_message",
    "hpm_canonical",
    "hpm_config_entries",
    "keyed_config_entry",
    "channel_numbers",
    "config_entries",
    "project_overlay",
    "layout_with_project",
]


def keyed_config_entry(settings: dict, section: str, name: str) -> dict:
    """一个有键的条目：键的大小写以文件为准，文件里没有时 present 为 False。
    A keyed entry: the case of the key is the file's, and present is False when the file has none.
    """
    values = settings.get(section) if isinstance(settings.get(section), dict) else {}
    actual = next((key for key in values if str(key).lower() == name), None)
    entry = {"section": section, "key": actual or name, "present": actual is not None}
    if actual is not None:
        entry["params"] = values[actual]
    return entry


def channel_numbers(functions: dict, pattern: str) -> list[int]:
    """外设各引脚功能里的通道号，升序去重。
    The channel numbers in the functions of the peripheral's pins, ascending and unique.
    """
    return sorted({int(match.group(1)) for f in functions if (match := re.match(pattern, f))})


def config_entries(
    platform: str,
    instance: str,
    kind: str,
    functions: dict,
    settings: dict,
    sysconfig: dict | None,
    model: str | None = None,
) -> list[dict]:
    """一个已选外设在 libxr_config.yaml 中的设置条目；libxr gen 不生成它的设置时为空。
    The config entries of a selected peripheral in libxr_config.yaml; empty when libxr gen does
    not generate settings for it.

    一个条目是 {section, key, present, params}。key 为 None 时条目是整段（HPM 的 GPIO 改名），
    params 是该外设每个引脚的现名，文件里没有的为 None。PWM 一个实例有多个通道，每通道一个
    条目；MSPM0 的定时器只有 SysConfig 模块是 PWM 的才生成，QEI 等没有。
    An entry is {section, key, present, params}. With a None key the entry is a whole section
    (the GPIO renames of an HPM) and params holds the current name of every pin of the
    peripheral, None when the file has none. An instance of PWM has a channel per entry, and an
    MSPM0 timer generates only with the SysConfig module PWM, not QEI and the like.
    """
    if platform == "stm32":
        return stm32_config_entries(instance, kind, settings)
    if platform == "mspm0":
        return mspm0_config_entries(instance, kind, functions, settings, sysconfig)
    if platform == "hpm":
        return hpm_config_entries(instance, kind, functions, settings, model)
    return []


def project_overlay(
    layout: PinLayout,
    assigned: dict[str, dict],
    config_path: Path | None,
    sysconfig: dict[str, dict] | None = None,
) -> dict:
    """工程叠加结果：每个引脚的已选信号，以及每个已选外设用到的引脚和它在 libxr_config.yaml
    中的设置。
    The project overlay: the selected signal of each pin, and for each selected peripheral the
    pins it uses and its settings in libxr_config.yaml.
    """
    settings = {}
    if config_path is not None and config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        settings = loaded if isinstance(loaded, dict) else {}
    peripherals: dict[str, dict] = {}
    for pin_name, entry in assigned.items():
        used = peripherals.setdefault(entry["peripheral"], {"kind": entry["kind"], "pins": {}})
        used["pins"][entry["function"]] = pin_name
        if entry.get("gpio_controller"):
            used.setdefault("excluded", set()).add(pin_name)
    for instance, used in peripherals.items():
        # MSPM0：外设的设置在 SysConfig 工程（.syscfg）里，只读给出。
        # MSPM0: the settings of a peripheral are in the SysConfig project (.syscfg), given read-only.
        if sysconfig and instance in sysconfig:
            used["sysconfig"] = sysconfig[instance]
        entries = (
            config_entries(
                layout.platform,
                instance,
                used["kind"],
                used["pins"],
                settings,
                used.get("sysconfig"),
                layout.model,
            )
            if not used.get("excluded")
            else []
        )
        if used.get("excluded"):
            # HPM：分给 GPIO0 以外控制器的引脚 gen 不生成对象，也就没有改名项。
            # HPM: gen makes no object for a pin on a controller other than GPIO0, so it has no
            # rename entry.
            pins = {f: p for f, p in used["pins"].items() if p not in used["excluded"]}
            entries = config_entries(
                layout.platform, instance, used["kind"], pins, settings, None, layout.model
            )
        used.pop("excluded", None)
        if entries:
            used["config"] = entries
    return {
        "assignments": dict(
            sorted(assigned.items(), key=lambda item: pin_layout.natural_key(item[0]))
        ),
        "peripherals": dict(
            sorted(peripherals.items(), key=lambda item: pin_layout.natural_key(item[0]))
        ),
    }


def layout_with_project(
    directory: str, model: str | None, package: str | None, libxr_config: str | None
) -> dict:
    """工程目录中的布局和叠加：识别平台，读出已选信号，给出带 project 段的布局字典。
    The layout and overlay of a project directory: recognize the platform, read the selected
    signals and return the layout dict with a project section.

    给出 model 时以它为准，否则取自工程（STM32 的 .ioc，MSPM0 的根目录 .syscfg，HPM 的
    boards/ 下 .hpmpc 的 SoC 名）。MSPM0 的封装取自 .syscfg 的 --package 或 --board，HPM 的取
    自 .hpmpc 的 packageName，package 给出时以它为准。
    libxr_config 默认为目录下的 User/libxr_config.yaml。
    A given model wins; otherwise it comes from the project (the .ioc of an STM32, the root
    .syscfg of an MSPM0, the SoC name of the .hpmpc under boards/ of an HPM). The package of an
    MSPM0 comes from the --package or --board of the .syscfg, that of an HPM from the
    packageName of the .hpmpc, and a given package wins. libxr_config defaults to
    User/libxr_config.yaml in the directory.
    """
    root = Path(directory)
    config_path = Path(libxr_config) if libxr_config else root / "User" / "libxr_config.yaml"
    syscfg_file, sysconfig = None, {}
    hpmpcs = sorted(root.glob("boards/*/*.hpmpc")) if (root / "app.yaml").is_file() else []
    if sorted(root.glob("*.ioc")):
        chip, source, layout, assigned = stm32_assignments(
            root, lambda chip: pin_layout.layout_pins(model or chip, package)
        )
    elif hpmpcs:
        if len(hpmpcs) > 1:
            raise ValueError(
                tr(
                    f"{root}: several .hpmpc files under boards/; keep one",
                    f"{root}：boards/ 下有多个 .hpmpc；请只保留一个",
                )
            )
        # HPM 的工程：SoC 和封装在 .hpmpc 的 info 里，已选信号取 main.c 无条件调用的 pinmux
        # 函数（O2：条件编译里的不算）。
        # An HPM project: the SoC and the package are in the info of the .hpmpc, and the selected
        # signals come from the pinmux functions main.c calls without a condition (O2: a call
        # inside a conditional does not count).
        project = read_hpmpc(hpmpcs[0])
        if not (model or project.soc):
            raise ValueError(
                tr(
                    f"{hpmpcs[0]} does not name a SoC; give the model",
                    f"{hpmpcs[0]} 没有给出 SoC；请给出型号",
                )
            )
        layout = pin_layout.layout_pins(model or project.soc, package or project.package)
        assigned = hpm_assignments(hpmpcs[0], root / "main.c", layout)
        source = hpmpcs[0].relative_to(root).as_posix()
        # sysconfig_file 对 HPM 是 .hpmpc 本身：外设配置就住在里面。
        # sysconfig_file is the .hpmpc itself for an HPM: the peripheral configuration lives in
        # it.
        syscfg_file, sysconfig = hpmpcs[0], {}
    else:
        syscfgs = sorted(root.glob("*.syscfg"))
        if len(syscfgs) > 1:
            raise ValueError(
                tr(
                    f"{root}: several .syscfg files in the root; keep one",
                    f"{root}：根目录里有多个 .syscfg；请只保留一个",
                )
            )
        if not syscfgs:
            raise ValueError(
                tr(
                    f"{root}: no STM32CubeMX .ioc, HPM .hpmpc or root SysConfig .syscfg found",
                    f"{root}：没有找到 STM32CubeMX 的 .ioc、HPM 的 .hpmpc 或根目录的 SysConfig"
                    " .syscfg",
                )
            )
        # SysConfig 工程在根目录：器件、封装、已选信号和设置都直接取自它，不需要跑 SysConfig。
        # A SysConfig project in the root: device, package, selected signals and settings all
        # come from it directly; SysConfig does not have to run.
        meta = read_syscfg(syscfgs[0])
        board = load_boards().get(meta.board or "")
        # 板子型工程（--board）的器件和封装由板子表给出。
        # A board-based project (--board) takes its device and package from the board table.
        device = model or meta.device or (board or {}).get("device")
        if device is None:
            raise ValueError(
                tr(
                    f"{syscfgs[0]} does not name a device; give the model",
                    f"{syscfgs[0]} 没有给出器件；请给出型号",
                )
            )
        if package is None:
            package = meta.package or (board or {}).get("package")
        layout = pin_layout.layout_pins(device, package)
        assigned = syscfg_assignments(syscfgs[0], layout)
        source = syscfgs[0].name
        syscfg_file, sysconfig = syscfgs[0], read_syscfg_settings(syscfgs[0])
    info = pin_layout.layout_to_dict(layout)
    info["project"] = {
        "directory": str(root),
        "source": source,
        "libxr_config": str(config_path) if config_path.is_file() else None,
        "sysconfig_file": syscfg_file.relative_to(root).as_posix() if syscfg_file else None,
        **project_overlay(layout, assigned, config_path, sysconfig),
    }
    return info
