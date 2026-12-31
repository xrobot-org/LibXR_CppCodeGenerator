"""libxr gen 对 HPM 工程：由工程 YAML 生成 User/app_main.cpp 和 libxr_config.yaml。
libxr gen for an HPM project: generate User/app_main.cpp and libxr_config.yaml from the
project YAML.

时钟和引脚都由 Pinmux Tool 配置（根目录 main.c 调用 init_bsp_pins 等函数），main.c 是 BSP 的
财产，生成代码只写 User/ 下的 app_main。对象全部使用 SDK 的宏（HPM_GPIO0、GPIO_DI_GPIOx、
IRQn_GPIO0_x、HPM_I2Cn、HPM_GPTMRn、clock_i2cn、clock_gptmrn），布局沿 bsp_stm32f103。设置来自
libxr_config.yaml（首次生成把默认值写进该文件，已有值保持不变）：I2C 的速率与 DMA 缓冲区长度，
PWM 的频率，GPIO 的改名表。
Clocks and pins are configured by the Pinmux Tool (the root main.c calls init_bsp_pins and
friends), main.c stays BSP-owned, and the generated code is only the app_main under User/.
Every object uses the SDK macros (HPM_GPIO0, GPIO_DI_GPIOx, IRQn_GPIO0_x, HPM_I2Cn, HPM_GPTMRn,
clock_i2cn, clock_gptmrn), and the layout follows bsp_stm32f103. The settings come from
libxr_config.yaml (the first generation writes the defaults into the file and keeps the values
that are already there): the I2C speed and DMA buffer size, the PWM frequency and the renames
of the GPIO pins.

对象名：GPIO 默认按引脚命名（pb11，端口字母小写加行号，用户 2026-10-07 确认），libxr_config 的
GPIO 段把它映射到新名字；I2C 用外设名的小写（i2c3）及其 64 字节对齐的 DMA 暂存区（i2c3_buf），
PWM 是 pwm_gptmr0_ch1。HPM 的 .hpmpc 不带速率、缓冲区长度和频率，I2C 默认 100 kHz / 64 字节
（且生成器统一要求为 64 字节整数倍以满足编译期 cache 行对齐）；开启 DMA 时异步读上限受
buffer_size 约束（超限返回 ErrorCode::SIZE_ERR，双段写超限回退 FIFO 中断），PWM 只在 libxr_config 给出频率时调用 SetConfig。GPIO 中断遵循
STM32 的约定（模型 O1）：生成器只创建对象（HPM 上带端口 IRQ），边沿来自 pinmux；RegisterCallback
和 EnableInterrupt 属于消费者（Module 或 User Code）。UART、SPI 和 MCAN 只被识别，不生成对象
（适配层还没合入 libxr）。GPTMR 上的 PWM 走 HPMPWM 的 fallback 路径，只在 SoC 没有 PWM 外设时
生成——解析按芯片引脚数据判定（HPM5361 有 PWM 外设，它的 GPTMR 归入 Other 只作展示）——对象
和登记都无条件生成，不能包 #if：xrobot 的生成器无法判断编译选项，guard 里的 XR_REGISTER 会被
它拒绝。
Object names: a GPIO defaults to its pin name (pb11, the lower-case port letter plus the line,
confirmed by the user 2026-10-07) and the GPIO section of libxr_config maps it to a new name; an
I2C takes the lower-case peripheral name (i2c3) with a 64-byte-aligned DMA staging buffer
(i2c3_buf), and a PWM is pwm_gptmr0_ch1. The .hpmpc of an HPM carries no speed, buffer size or
frequency, so an I2C starts at 100 kHz / 64 bytes (enforced uniformly as a multiple of 64 bytes
for compile-time cache-line alignment; async DMA reads exceeding buffer_size return
ErrorCode::SIZE_ERR while two-segment writes fall back to FIFO IRQ) and a PWM calls SetConfig
only when libxr_config gives a frequency. GPIO interrupts follow the STM32
convention (model O1):
the generator creates the object only (with its port IRQ on HPM), the edge comes from the
pinmux, and RegisterCallback and EnableInterrupt belong to the consumer (a Module or the User
Code). UART, SPI and MCAN are recognized but generate no objects (the adapters are still held
back from libxr). A PWM on a GPTMR takes the fallback path of HPMPWM and is generated only
when the SoC has no PWM peripheral — the parse decides from the chip's pin data (a HPM5361 has
one, so its GPTMRs land in Other for display only) — and both the object and its registration
are generated unconditionally; they must not sit inside #if, because xrobot's generator cannot
evaluate build options and rejects an XR_REGISTER inside a guard.
"""

from __future__ import annotations

import copy
import logging
import os
import re
import sys

from xr_syntax.format import Braces, layout_statement
from xr_syntax.i18n import tr

from libxr import generator_code_stm32 as stm32
from libxr import pin_layout
from libxr.generator_code_stm32 import GENERATED_NOTICE, INDENT

# generator_code_stm32 的其余接口（登记表、设置、写入助手）经模块属性访问：测试会用
# importlib.reload 重载它，直接导入的名字会指向重载前的旧全局对象。
# The rest of the generator_code_stm32 interface (the registry, the settings, the writing
# helpers) is reached through module attributes: tests reload it with importlib.reload, and
# directly imported names would keep pointing at the pre-reload global objects.
# HPM 各设置段的默认值；STM32 段（USART/TIM/USB……）以及终端设置（HPM 生成器不创建 UART，
# 没有终端）不适用于 HPM，生成前从默认集合中剔除；文件里写了的照常读入。
# The defaults of the HPM settings sections; the STM32 sections (USART/TIM/USB, ...) and the
# terminal settings (the HPM generator creates no UART, so there is no terminal) do not apply
# to HPM and are removed from the default set before generation; written in the file, they
# are read as usual.
HPM_DEFAULTS = {"I2C": {"speed": 100000, "buffer_size": 64}}
USB_DEFAULT = {
    "enable": False,
    "high_speed": False,
    "tx_buffer_size": 512,
    "rx_buffer_size": 512,
    "vid": 4617,
    "pid": 1,
    "bcd": 256,
    "manufacturer": "",
    "product": "",
    "serial": "",
    "cdc": [{"queue_size": 8, "tx_fifo_size": 512, "rx_fifo_size": 512}],
}
STM32_ONLY_SECTIONS = (
    "ADC",
    "TIM",
    "CAN",
    "FDCAN",
    "database",
    "USART",
    "SYSTEM",
)
# HPM 的 I2C 驱动只接受这三个速率（hpm_i2c.hpp 的构造说明）。
# The HPM I2C driver accepts only these three rates (the constructor notes of hpm_i2c.hpp).
I2C_SPEEDS = (100000, 400000, 1000000)
# HPM I2C 在编译期存在 hpm_l1c_drv.h（LIBXR_HPM_I2C_HAS_L1C=1）时断言 DMA 缓冲区地址与长度均按
# HPM_L1C_CACHELINE_SIZE（64 字节）对齐（hpm_i2c.cpp）；生成器统一按 64 字节约束。
# When hpm_l1c_drv.h is available at compile time (LIBXR_HPM_I2C_HAS_L1C=1), HPMI2C asserts that
# both the DMA buffer address and length are multiples of HPM_L1C_CACHELINE_SIZE (64 bytes,
# hpm_i2c.cpp); the generator enforces 64-byte alignment uniformly.
I2C_DMA_ALIGN = 64
# GPTMR fallback 路径的占空比比较器固定为 0，重装比较器由驱动取另一个（hpm_pwm.cpp）。
# The duty comparator of the GPTMR fallback path is fixed at 0; the driver takes the other
# one for the reload comparator (hpm_pwm.cpp).
PWM_DUTY_CMP = 0
# HPM5300 USB DCD 硬件端点槽上限（EP0..EP7，hpm_soc_feature.h USB_SOC_DCD_MAX_ENDPOINT_COUNT）。
# Hardware endpoint count of the HPM5300 USB DCD (EP0..EP7, USB_SOC_DCD_MAX_ENDPOINT_COUNT).
HPM_USB_MAX_ENDPOINTS = 8

# HPM SDK 的宏和枚举值的前缀（HPM_GPIO0、GPIO_DI_GPIOA、IRQn_GPIO0_A、clock_i2c3、
# ATTR_ALIGN……）。gpio_led、board_led 这样的普通名字不在其中。
# The prefixes of the HPM SDK macros and enumerators (HPM_GPIO0, GPIO_DI_GPIOA, IRQn_GPIO0_A,
# clock_i2c3, ATTR_ALIGN, ...). Ordinary names such as gpio_led or board_led are not.
SDK_NAME = re.compile(
    r"(HPM_|IS_HPM_|IRQn_|IOC_|clock_|GPIO_(DI|DO|OE|IE|IF|PL|TP|AS)_|GPIOM_|ATTR_|SDK_DECLARE_"
    r"|TRACE_|SAVE_|RESTORE_|ISR_NAME_|intc_[ms]_)\w*"
)
# hpm_common.h 和 RISC-V 头文件里的类函数宏（HPM SDK v1.13.0），前缀规则管不到的：对象叫这个
# 名字时 static HPMGPIO MAX(...) 会被当成宏展开。
# The function-like macros of hpm_common.h and the RISC-V headers (HPM SDK v1.13.0) that the
# prefix rule does not cover: an object of that name, static HPMGPIO MAX(...), would expand as
# the macro.
SDK_MACROS = frozenset(
    {
        "ARRAY_SIZE",
        "MAX",
        "MIN",
        "NOP",
        "WFI",
        "MAKE_STATUS",
        "NESTED_IRQ_ENTER",
        "NESTED_IRQ_EXIT",
        "MODE_SWITCH_FROM_M",
        "COMPLETE_IRQ_HANDLING_S",
        "ENTER_NESTED_IRQ_HANDLING_M",
        "ENTER_NESTED_IRQ_HANDLING_S",
        "EXIT_NESTED_IRQ_HANDLING_M",
        "EXIT_NESTED_IRQ_HANDLING_S",
        "FREERTOS_VECTOR_ISR_WRAPPER_NAME",
        "fencei",
        "fenceiorw",
        "fencerw",
        "read_csr",
        "write_csr",
        "set_csr",
        "clear_csr",
        "read_set_csr",
        "read_clear_csr",
        "read_fcsr",
        "write_fcsr",
        "clear_fcsr",
        "enable_fpu",
        "disable_fpu",
    }
)


def _fail(message: str):
    """记录错误并以状态 1 退出。
    Log an error and exit with status 1.
    """
    logging.error(message)
    sys.exit(1)


def _key(section: dict, name: str):
    """section 中与 name 只差大小写的键（文件的写法）；没有时为小写的 name。libxr pins 也这样找，
    两边对同一个文件读到同一段。
    The key of section that differs from name in case only (the file's spelling); the lower-case
    name when there is none. libxr pins looks the same way, so both read the same entry of a
    file.
    """
    return next((key for key in section if str(key).lower() == name.lower()), name.lower())


def _keyed_settings(group: str, name: str) -> dict:
    """libxr_settings[group] 中 name 的设置段，键的大小写以文件为准。
    The settings section of name in libxr_settings[group], the case of the key as in the file.
    """
    return stm32._settings(group, _key(stm32._settings(group), name))


def _instance_settings(group: str, instance: str) -> dict:
    """libxr_settings 中实例的设置段（键不区分大小写），缺少的和为 null 的值补成默认值（与
    MSPM0 一样）。
    The settings section of an instance in libxr_settings (the key in any case), with missing
    and null values set to their defaults (as on MSPM0).
    """
    section = _keyed_settings(group, instance)
    for key, default in HPM_DEFAULTS[group].items():
        if section.get(key) is None:
            section[key] = default
    return section


def _object_name(name: str, kind: str) -> str:
    """对象的 C++ 名字：小写、必须是合法标识符且不与其他对象重名；不满足时报错退出。
    The C++ name of an object: lower case, a valid identifier and unique among the objects;
    otherwise an error is logged and generation exits.
    """
    name = name.lower()
    if not stm32.CPP_IDENTIFIER.fullmatch(name):
        _fail(
            tr(
                f"{name} is not a valid C++ identifier; rename the instance in the Pinmux Tool",
                f"{name} 不是合法的 C++ 标识符；请在 Pinmux Tool 中重命名该实例",
            )
        )
    if name in stm32.registered_devices:
        _fail(
            tr(
                f"Two objects are named {name} ({kind} and {stm32.registered_devices[name]}); "
                "rename one of them in libxr_config.yaml",
                f"两个对象都叫 {name}（{kind} 与 {stm32.registered_devices[name]}）；请在 "
                "libxr_config.yaml 中重命名其中一个",
            )
        )
    return name


def _setting_int(key: str, value) -> int:
    """正整数设置，读法与 STM32、MSPM0 相同（stm32._integer：字符串按 Python 整数字面量读，
    如 0x3E8）；不是正整数时报错退出。
    A positive integer setting, read as on STM32 and MSPM0 (stm32._integer: a string is a
    Python integer literal, such as 0x3E8); a value that is not a positive integer logs an
    error and exits.
    """
    try:
        return stm32._integer(key, value, 1)
    except stm32.LibXRConfigError as error:
        _fail(str(error))


def _peripherals(project_data: dict) -> dict[str, list]:
    """工程 YAML 中的外设对象：kind -> [(对象名, 实例名, 记录, 通道信息)]，按 YAML 顺序，同时
    登记进 XR_REGISTER 的对象表（USB 设备本身不入表，启用的 CDC 串口在 _usb_section 登记）。
    The peripheral objects of the project YAML: kind -> [(object name, instance name, record,
    channel info)], in YAML order, registered into the XR_REGISTER table as well (the USB
    device itself is not registered; enabled CDC UARTs register in _usb_section).
    """
    result: dict[str, list] = {}
    for kind, records in project_data.get("Peripherals", {}).items():
        if kind in ("Other", "USB"):
            continue
        objects = []
        for instance, record in records.items():
            if kind == "PWM":
                channels = sorted(record.get("Channels", []), key=lambda channel: channel["Index"])
                is_native = str(instance).upper().startswith("PWM")
                if (
                    not channels
                    or len({channel["Index"] for channel in channels}) != len(channels)
                    or any(channel["Index"] < 0 for channel in channels)
                ):
                    _fail(tr("Invalid HPM PWM channel list", "HPM PWM 通道列表无效"))
                for compare_index, channel in enumerate(channels):
                    output_index = channel["Index"]
                    name = _object_name(f"pwm_{str(instance).lower()}_ch{output_index}", "PWM")
                    objects.append(
                        (
                            name,
                            instance,
                            record,
                            (output_index, compare_index if is_native else PWM_DUTY_CMP),
                        )
                    )
                    stm32._register_device(name, "PWM")
            else:
                name = _object_name(str(record["Peripheral"]), kind)
                objects.append((name, instance, record, None))
                stm32._register_device(name, kind)
        result[kind] = objects
    return result


def _hpm_vendor_problem(name: str) -> str:
    """HPM GPIO 对象名与 HPM SDK 宏/名字重名时返回原因；不冲突返回空串。
    Why an HPM GPIO object name collides with an HPM SDK macro or symbol; empty when free.
    """
    if name in SDK_MACROS or SDK_NAME.fullmatch(name):
        return tr("is a name of the HPM SDK", "是 HPM SDK 使用的名字")
    return ""


def _gpio_names(
    project_data: dict,
) -> tuple[dict[str, dict], list[tuple[str, str]], dict[str, str], list[str]]:
    """GPIO 对象的名字：默认按引脚（pb11），libxr_config 的 GPIO 段把它映射到新名字，值为
    null 的改名保留默认名；收集统一名检查所需的条目、已用对象及类型错误。
    The names of the GPIO objects: the pin name (pb11) by default, which the GPIO section of
    libxr_config maps to a new one while a null rename keeps the default; collects entries for
    post-generation unified name collision checks along with type errors.
    """
    gpio = project_data.get("GPIO", {})
    if not isinstance(stm32.libxr_settings.get("GPIO") or {}, dict):
        _fail(
            tr(
                f"{stm32.libxr_config_origin}: GPIO {stm32.libxr_settings['GPIO']!r} is not a "
                "mapping of a pin name to an object name",
                f"{stm32.libxr_config_origin}：GPIO {stm32.libxr_settings['GPIO']!r} 不是引脚名到"
                "对象名的映射",
            )
        )
    renames = stm32._settings("GPIO")
    # 改名表写出每个引脚（null 保留默认名），设置树里就能直接改；引脚不在工程里了时，它的 null
    # 条目随之删除，写了名字的保留并给出警告。
    # The rename table lists every pin (null keeps the default name), so the settings tree can
    # edit it directly; when a pin leaves the project its null entry goes, while one with a
    # name stays and is warned about.
    keys = {label: _key(renames, label) for label in gpio}
    for key in [key for key in renames if key not in keys.values()]:
        if renames[key] is None:
            del renames[key]
        else:
            logging.warning(
                tr(
                    f"{stm32.libxr_config_origin}: the GPIO rename {key} names no generated "
                    "pin; it is ignored",
                    f"{stm32.libxr_config_origin}：GPIO 改名 {key} 没有对应的生成引脚；忽略",
                )
            )
    names: dict[str, dict] = {}
    entries: list[tuple[str, str]] = []
    existing_objects: dict[int, str] = {}
    type_errors: list[str] = []
    for label, pin in gpio.items():
        rename = renames.setdefault(keys[label], None)
        if rename is not None and not isinstance(rename, str):
            type_errors.append(
                tr(
                    f"GPIO.{keys[label]} {rename!r} is not a name",
                    f"GPIO.{keys[label]} {rename!r} 不是名字",
                )
            )
            continue
        name = rename or label
        idx = len(entries)
        entries.append((name, f"GPIO.{keys[label]} {name!r}:"))
        if name in stm32.registered_devices:
            existing_objects[idx] = stm32.registered_devices[name]
        elif stm32.CPP_IDENTIFIER.fullmatch(name):
            stm32._register_device(name, "GPIO")
            names[name] = pin
    return names, entries, existing_objects, type_errors


def _pull_text(pad_ctls: dict) -> str:
    """padCtls（PE/PS）的上下拉描述；没有上拉使能时为空。
    The pull description of padCtls (PE/PS); empty when the pull is not enabled.
    """
    if str(pad_ctls.get("PE")) != "1":
        return ""
    return " with a pull-up" if str(pad_ctls.get("PS")) == "1" else " with a pull-down"


def _gpio_description(label: str, pin: dict) -> str:
    """一个 GPIO 引脚在说明注释里的描述：方向来自 gpiom，上下拉来自 padCtls。
    The description of one GPIO pin in the notice comment: the direction comes from gpiom and
    the pull from padCtls.
    """
    pad = pin["Pad"]
    direction = pin.get("Direction")
    if direction == "OUTPUT":
        return f"{label} ({pad}) as an output pin"
    if direction == "INPUT":
        return f"{label} ({pad}) as an input pin{_pull_text(pin.get('PadCtls') or {})}"
    return f"{label} ({pad})"


def _gpio_section(project_data: dict, gpio: dict[str, dict]) -> list[str]:
    """GPIO 对象：每个引脚一个 HPMGPIO，构造带端口 IRQ；中断的注册和使能属于消费者（O1），不
    在这里生成。
    The GPIO objects: one HPMGPIO per pin, constructed with its port IRQ; registering and
    enabling an interrupt belongs to the consumer (O1) and is not generated here.
    """
    if not gpio:
        return []
    functions = _functions_text(project_data)
    summary = ", ".join(_gpio_description(label, pin) for label, pin in gpio.items())
    verb = "configured" if _main_calls(project_data) else "defines (main.c does not call it)"
    lines = stm32.wrap_comment(
        f"GPIO: {functions} {verb} {summary}. The interrupt edge comes from the pinmux "
        "and every object carries its port IRQ; RegisterCallback and EnableInterrupt belong "
        "to the consumer (a Module or the User Code).",
        INDENT,
    )
    for label, pin in gpio.items():
        port = pin["Port"]
        lines += layout_statement(
            f"static HPMGPIO {label}",
            ["HPM_GPIO0", f"GPIO_DI_GPIO{port}", str(pin["Line"]), f"IRQn_GPIO0_{port}"],
        )
    return lines


def _i2c_buffer_size(name: str) -> int:
    """I2C 实例的 DMA 缓冲区长度（正整数，且为 64 字节的整数倍）。
    The DMA buffer size of an I2C instance (a positive integer multiple of 64 bytes).
    """
    size = _setting_int(f"I2C.{name}.buffer_size", _instance_settings("I2C", name)["buffer_size"])
    if size % I2C_DMA_ALIGN != 0:
        _fail(
            tr(
                f"libxr_config.yaml: I2C.{name}.buffer_size {size} is not a multiple of "
                f"{I2C_DMA_ALIGN}; HPMI2C requires {I2C_DMA_ALIGN}-byte alignment",
                f"libxr_config.yaml：I2C.{name}.buffer_size {size} 不是 {I2C_DMA_ALIGN} 的倍数；"
                f"HPMI2C 要求按 {I2C_DMA_ALIGN} 字节对齐",
            )
        )
    return size


def _i2c_section(i2cs: list) -> list[str]:
    """I2C 对象：速率和缓冲区长度是 libxr_config 中的设置，驱动只接受固定的几档速率并要求
    64 字节对齐的 DMA 暂存缓冲区。
    The I2C objects: the speed and DMA buffer size are settings of libxr_config; the driver
    accepts only the fixed rates and requires a 64-byte-aligned DMA staging buffer.
    """
    if not i2cs:
        return []
    lines = [f"{INDENT}// I2C: async transfers via dma_mgr DMA (with FIFO interrupt fallback)."]
    for name, instance, _record, _channel in i2cs:
        speed = _setting_int(f"I2C.{name}.speed", _instance_settings("I2C", name)["speed"])
        if speed not in I2C_SPEEDS:
            _fail(
                tr(
                    f"libxr_config.yaml: I2C.{name}.speed {speed} is not one of "
                    f"{', '.join(map(str, I2C_SPEEDS))}; the HPM I2C driver supports only "
                    "these rates",
                    f"libxr_config.yaml：I2C.{name}.speed {speed} 不是 "
                    f"{', '.join(map(str, I2C_SPEEDS))} 之一；HPM 的 I2C 驱动只支持这几档",
                )
            )
        lines += layout_statement(
            f"static HPMI2C {name}",
            [f"HPM_{instance}", f"clock_{instance.lower()}", f"{name}_buf", Braces(f"{speed}U")],
        )
    return lines


def _pwm_section(pwms: list) -> list[str]:
    """PWM 对象：有 PWM 外设的 SoC（如 HPM5361）为每个 P_<n> 输出生成一个原生 HPMPWM，输出通道为
    n，比较器按该实例内通道升序从 0 分配；没有 PWM 外设的 SoC（如 HPM5301）为每个 GPTMR 比较器
    生成一个 fallback HPMPWM，占空比比较器固定为 0。libxr_config.yaml 给出正整数频率时调用
    SetConfig。对象和登记均不包 #if。
    The PWM objects: on a SoC with a PWM peripheral (such as HPM5361), one native HPMPWM per
    P_<n> output with output index n and per-instance sequential comparator indices from 0; on
    a SoC without one (such as HPM5301), one GPTMR fallback HPMPWM per comparator with duty
    comparator 0. SetConfig is called when libxr_config.yaml sets a positive frequency. Neither
    objects nor registrations sit inside #if.
    """
    if not pwms:
        return []
    any_native = any(str(instance).upper().startswith("PWM") for _, instance, _, _ in pwms)
    if any_native:
        lines = stm32.wrap_comment(
            "PWM: native HPMPWM on HPM_PWMn (clock_mot0); each output channel gets its own "
            "comparator index and SetConfig is called when libxr_config sets a frequency.",
            INDENT,
        )
    else:
        lines = stm32.wrap_comment(
            "PWM on a GPTMR comparator: the SoC has no PWM peripheral, so HPMPWM takes its GPTMR "
            "fallback path; the duty comparator is fixed at 0 and SetConfig is called when "
            "libxr_config sets a frequency.",
            INDENT,
        )
    for name, instance, _record, (output_index, compare_index) in pwms:
        native = str(instance).upper().startswith("PWM")
        if native:
            lines += layout_statement(
                "static_assert",
                [
                    f"{output_index}U < PWM_SOC_PWM_MAX_COUNT && {compare_index}U < "
                    "PWM_SOC_CMP_MAX_COUNT",
                    '"HPM PWM index exceeds SDK limit"',
                ],
            )
        lines += layout_statement(
            f"static HPMPWM {name}",
            [
                f"HPM_{instance}"
                if native
                else f"reinterpret_cast<LibXRHpmPwmType*>(HPM_{instance})",
                "clock_mot0" if native else f"clock_{instance.lower()}",
                str(output_index),
                str(compare_index),
                "PWM::Polarity::ACTIVE_HIGH",
            ],
        )
        # null 不调用 SetConfig；给出的频率必须是正整数（赫兹）。
        # null calls no SetConfig; a given frequency must be a positive integer (hertz).
        frequency = _keyed_settings("PWM", name).setdefault("frequency", None)
        if frequency is not None:
            frequency = _setting_int(f"PWM.{name}.frequency", frequency)
            lines += layout_statement(f"{name}.SetConfig", [Braces(str(frequency))])
    return lines


def _usb_config(project_data: dict) -> dict | None:
    """校验并归一化 USB.usb0 配置；未启用或工程未选择 USB 引脚时返回 None。
    Validate and normalize USB.usb0 settings; return None when disabled or when the project
    does not route USB pins.
    """
    usb_group = stm32.libxr_settings.get("USB")
    if usb_group is not None and not isinstance(usb_group, dict):
        _fail(
            tr(
                f"{stm32.libxr_config_origin}: USB {usb_group!r} is not a mapping",
                f"{stm32.libxr_config_origin}：USB {usb_group!r} 不是映射",
            )
        )
    usb_records = project_data.get("Peripherals", {}).get("USB", {})
    usb0_record = usb_records.get("USB0") if isinstance(usb_records, dict) else None
    has_usb_setting = isinstance(usb_group, dict) and any(
        str(k).lower() == "usb0" for k in usb_group
    )
    if usb0_record is None and not has_usb_setting:
        return None

    usb_group_dict = stm32._settings("USB")
    usb_key = _key(usb_group_dict, "usb0")
    raw_usb = usb_group_dict.get(usb_key)
    if raw_usb is not None and not isinstance(raw_usb, dict):
        _fail(
            tr(
                f"{stm32.libxr_config_origin}: USB.{usb_key} {raw_usb!r} is not a mapping",
                f"{stm32.libxr_config_origin}：USB.{usb_key} {raw_usb!r} 不是映射",
            )
        )
    usb = _keyed_settings("USB", "usb0")
    for key, default in USB_DEFAULT.items():
        if key not in usb or (
            usb[key] is None and key not in ("manufacturer", "product", "serial")
        ):
            usb[key] = copy.deepcopy(default)
    if not isinstance(usb["enable"], bool):
        _fail(
            tr(
                f"{stm32.libxr_config_origin}: USB.usb0.enable {usb['enable']!r} is not true or "
                "false",
                f"{stm32.libxr_config_origin}：USB.usb0.enable {usb['enable']!r} 不是 true 或 "
                "false",
            )
        )
    if not usb["enable"]:
        return None
    if "Hpmpc" in project_data and usb0_record is None:
        logging.warning(
            tr(
                "USB.usb0.enable is true, but USBPHY USB_DM and USB_DP are not selected in the "
                "Pinmux Tool; skipping USB0",
                "USB.usb0.enable 为 true，但 Pinmux Tool 未同时选择 USBPHY 的 USB_DM 和 "
                "USB_DP；跳过 USB0",
            )
        )
        return None
    if not isinstance(usb["high_speed"], bool):
        _fail(
            tr(
                f"{stm32.libxr_config_origin}: USB.usb0.high_speed {usb['high_speed']!r} is not "
                "true or false",
                f"{stm32.libxr_config_origin}：USB.usb0.high_speed {usb['high_speed']!r} 不是 "
                "true 或 false",
            )
        )
    high_speed = usb["high_speed"]
    _setting_int("USB.usb0.tx_buffer_size", usb["tx_buffer_size"])
    _setting_int("USB.usb0.rx_buffer_size", usb["rx_buffer_size"])
    try:
        vid = stm32._integer("USB.usb0.vid", usb["vid"], 0, 0xFFFF)
        pid = stm32._integer("USB.usb0.pid", usb["pid"], 0, 0xFFFF)
        bcd = stm32._integer("USB.usb0.bcd", usb["bcd"], 0, 0xFFFF)
    except stm32.LibXRConfigError as error:
        _fail(str(error))
    if not stm32._is_valid_bcd(bcd):
        logging.warning(
            tr(
                f"USB usb0: bcd 0x{bcd:04X} is not valid BCD (each hex digit must be 0-9); "
                "using 0x0100",
                f"USB usb0：bcd 0x{bcd:04X} 不是有效的 BCD 编码（每位十六进制数字须为 0-9），"
                "改用 0x0100",
            )
        )
        bcd = 0x0100
        usb["bcd"] = bcd
    strings = {}
    for key in ("manufacturer", "product", "serial"):
        value = "" if usb.get(key) is None else usb[key]
        strings[key] = stm32._text(f"USB.usb0.{key}", value)
        usb[key] = strings[key]

    cdcs_raw = usb.get("cdc")
    if (
        not isinstance(cdcs_raw, list)
        or not cdcs_raw
        or any(not isinstance(item, dict) for item in cdcs_raw)
    ):
        _fail(
            tr(
                f"{stm32.libxr_config_origin}: USB.usb0.cdc must be a non-empty list of mappings",
                f"{stm32.libxr_config_origin}：USB.usb0.cdc 必须是非空的映射列表",
            )
        )
    max_cdc = (HPM_USB_MAX_ENDPOINTS - 1) // 2
    if len(cdcs_raw) > max_cdc:
        _fail(
            tr(
                f"{stm32.libxr_config_origin}: USB.usb0.cdc lists {len(cdcs_raw)} CDCs, "
                f"exceeding the {max_cdc}-CDC limit of USB0 ({HPM_USB_MAX_ENDPOINTS} endpoints)",
                f"{stm32.libxr_config_origin}：USB.usb0.cdc 列出了 {len(cdcs_raw)} 路 CDC，"
                f"超过了 USB0（{HPM_USB_MAX_ENDPOINTS} 个端点）最多 {max_cdc} 路的上限",
            )
        )
    cdcs = []
    for index, item in enumerate(cdcs_raw):
        entry = {}
        for field, default in (("queue_size", 8), ("tx_fifo_size", 512), ("rx_fifo_size", 512)):
            val = default if item.get(field) is None else item[field]
            entry[field] = _setting_int(f"USB.usb0.cdc[{index}].{field}", val)
            item[field] = entry[field]
        interface = ""
        if "interface" in item and item["interface"] is not None:
            interface = stm32._text(f"USB.usb0.cdc[{index}].interface", item["interface"])
            item["interface"] = interface
        entry["interface"] = interface
        cdcs.append(entry)

    hardware = {"high_speed": high_speed}
    tx_sz = stm32._settle_usb_buffer("usb0", usb, "tx_buffer_size", hardware)
    rx_sz = stm32._settle_usb_buffer("usb0", usb, "rx_buffer_size", hardware)
    pins = usb0_record.get("Pins", {}) if isinstance(usb0_record, dict) else {}
    return {
        "high_speed": high_speed,
        "tx_sz": tx_sz,
        "rx_sz": rx_sz,
        "vid": vid,
        "pid": pid,
        "bcd": bcd,
        "strings": strings,
        "cdcs": cdcs,
        "has_vbus_pin": "VBUS" in pins,
    }


def _terminal_section(usb_info: dict | None) -> list[str]:
    """终端：USB 启用且首次未配置 terminal_source 时默认绑定首路 CDC（usb0_cdc）；显式空串或
    none 关闭终端，指向不存在或未启用的终端源时给出警告。
    The terminal: defaults to usb0_cdc on first generation when USB is enabled and
    terminal_source is unset; an empty string or none keeps the terminal off, and an invalid or
    disabled source logs a warning.
    """
    document = stm32.libxr_config_document
    raw_source = stm32.libxr_settings.get("terminal_source")
    source = stm32._text("terminal_source", raw_source)
    if (
        source == ""
        and raw_source is None
        and usb_info is not None
        and (document is None or "terminal_source" not in document)
    ):
        source = "usb0_cdc"
        stm32.libxr_settings["terminal_source"] = source
        logging.info(
            tr(
                f"terminal_source is not set; using {source}",
                f"未设置 terminal_source；使用 {source}",
            )
        )
    lower = source.lower()
    if lower in ("", "none"):
        return []
    if stm32.registered_devices.get(lower) != "UART":
        if re.fullmatch(r"usb0_cdc\d*", lower) and usb_info is None:
            logging.warning(
                tr(
                    f"terminal_source '{source}' has no effect: USB.usb0.enable is false in "
                    "libxr_config.yaml",
                    f"terminal_source '{source}' 无效：libxr_config.yaml 中 USB.usb0.enable 为 "
                    "false",
                )
            )
        else:
            logging.warning(
                tr(
                    f"terminal_source '{source}' has no effect: it is not one of the generated "
                    "USB CDC UARTs",
                    f"terminal_source '{source}' 无效：不是已生成的 USB CDC 串口",
                )
            )
        return []
    term_config = stm32._settings("Terminal")
    params = []
    for key, default in (
        ("read_buff_size", 32),
        ("max_line_size", 32),
        ("max_arg_number", 5),
        ("max_history_number", 5),
    ):
        val = default if term_config.get(key) is None else term_config[key]
        checked = _setting_int(f"Terminal.{key}", val)
        term_config[key] = checked
        params.append(checked)
    terminal_type = f"Terminal<{', '.join(map(str, params))}>"
    stm32._register_device("ramfs", "RamFS")
    stm32._register_device("terminal", terminal_type)
    lines = [
        f"{INDENT}// Terminal on {lower}",
        f"{INDENT}STDIO::read_ = {lower}.Read.Port();",
        f"{INDENT}STDIO::write_ = {lower}.Write.Port();",
        f'{INDENT}static RamFS ramfs("XRobot");',
        f"{INDENT}static {terminal_type} terminal(ramfs);",
    ]
    lines += layout_statement(
        "static auto terminal_task = Timer::CreateTask",
        ["terminal.TaskFun", "&terminal", "10"],
    )
    lines.append(f"{INDENT}Timer::Add(terminal_task);")
    lines.append(f"{INDENT}Timer::Start(terminal_task);")
    return lines


def _registrations(use_xrobot: bool) -> list[str]:
    """XRobot 登记表：每个对象一行 XR_REGISTER，按种类分组。
    The XRobot registrations: one XR_REGISTER line per object, grouped by kind.
    """
    if not use_xrobot:
        return []
    return stm32.generate_xrobot_registrations()


def _sections(
    project_data: dict,
    peripherals: dict[str, list],
    gpio: dict[str, dict],
    usb_info: dict | None,
    use_xrobot: bool,
) -> list[str]:
    """app_main 函数体的各段：时基、GPIO、I2C、PWM、USB、终端和登记。
    The sections of the app_main body: timebase, GPIO, I2C, PWM, USB, terminal and the
    registrations.
    """
    blocks = [
        [
            f"{INDENT}// Timebase and platform",
            f"{INDENT}static HPMTimebase timebase;",
            f"{INDENT}PlatformInit();",
            f"{INDENT}static HPMPowerManager power_manager;",
        ],
        _gpio_section(project_data, gpio),
        _i2c_section(peripherals.get("I2C", [])),
        _pwm_section(peripherals.get("PWM", [])),
        _usb_section(usb_info),
        _terminal_section(usb_info),
    ]
    registrations = _registrations(use_xrobot)
    if registrations:
        blocks.append([f"{INDENT}// Hardware registration"] + registrations)
    return stm32.join_blocks([block for block in blocks if block])


def _usb_storage(usb_info: dict | None) -> list[str]:
    """USB0 在文件作用域的 .noncacheable.bss（DLM）存储与端点槽缓冲区定义。
    Namespace-scope .noncacheable.bss (DLM) storage and endpoint slot buffers for USB0.
    """
    if usb_info is None:
        return []
    lines = stm32.wrap_comment(
        "USB0 DMA buffers: HPMUSBDevice carries a 2048-byte-aligned dQH table in noncacheable "
        "DLM, and each endpoint buffer is 32-byte aligned."
    )
    lines += stm32._dma_declaration(
        stm32.DmaBuffer(
            "usb0_storage", "uint8_t", 0, ".noncacheable.bss", "sizeof(HPMUSBDevice)", 2048
        ),
        2048,
    )
    plan = stm32._usb_buffer_plan(
        len(usb_info["cdcs"]),
        64,
        usb_info["tx_sz"],
        usb_info["rx_sz"],
        usb_info["high_speed"],
        ep0_dma=False,
        is_otg=True,
    )
    for suffix, size in sorted(plan, key=lambda item: stm32._natural_key(item[0])):
        lines += stm32._dma_declaration(
            stm32.DmaBuffer(
                f"usb0_{suffix}",
                "uint8_t",
                size,
                ".noncacheable.bss",
                size,
                stm32._USB_SLOT_ALIGN,
            ),
            stm32._USB_SLOT_ALIGN,
        )
    return lines


def _usb_section(usb_info: dict | None) -> list[str]:
    """在 app_main 中保证毫秒节拍源与 USB0 时钟/内部 VBUS，并构造 CDC 串口与 HPMUSBDevice。
    Ensure the millisecond tick source, USB0 clock and internal VBUS in app_main, then
    construct the CDC UARTs and HPMUSBDevice.
    """
    if usb_info is None:
        return []
    cdcs = usb_info["cdcs"]
    strings = usb_info["strings"]
    lines = [f"{INDENT}// USB0: {len(cdcs)} CDC"]
    lines += layout_statement(
        "static_assert",
        [
            f"{1 + len(cdcs)}U <= HPMUSBController::MAX_ENDPOINTS && "
            f"{1 + 2 * len(cdcs)}U <= HPMUSBController::MAX_ENDPOINTS",
            '"USB0 CDC endpoint count exceeds HPM controller limit"',
        ],
    )
    lines += [
        f"{INDENT}if (!DriverAsyncCondition::HasTickSource())",
        f"{INDENT}{{",
        f"{INDENT * 2}DriverAsyncCondition::RegisterTickSource();",
        *layout_statement(
            "static auto usb_tick_task = Timer::CreateTask",
            ["DriverAsyncCondition::OnTick", "uint32_t{1}", "1"],
            indent=2 * len(INDENT),
        ),
        f"{INDENT * 2}Timer::Add(usb_tick_task);",
        f"{INDENT * 2}Timer::Start(usb_tick_task);",
        f"{INDENT}}}",
        f"{INDENT}clock_add_to_group(clock_usb0, 0);",
    ]
    if not usb_info["has_vbus_pin"]:
        lines.append(f"{INDENT}usb_phy_using_internal_vbus(HPM_USB0);")
    lines.append(f"{INDENT}static HPMHardwareID hardware_id;")
    lines += layout_statement(
        "static constexpr auto usb0_strings = USB::DescriptorStrings::MakeLanguagePack",
        [
            "USB::DescriptorStrings::Language::EN_US",
            f'"{stm32._escape_cpp_string(strings["manufacturer"])}"',
            f'"{stm32._escape_cpp_string(strings["product"])}"',
            f'"{stm32._escape_cpp_string(strings["serial"])}"',
        ],
    )
    cdc_names = []
    for index, cdc in enumerate(cdcs):
        cdc_name = _object_name("usb0_cdc" + (str(index + 1) if index else ""), "UART")
        cdc_names.append(cdc_name)
        stm32._register_device(cdc_name, "UART")
        interface = stm32._escape_cpp_string(cdc["interface"])
        lines += layout_statement(
            f"static USB::CDCUart {cdc_name}",
            [
                f"USB::Endpoint::EPNumber::EP{2 * index + 1}",
                f"USB::Endpoint::EPNumber::EP{index + 1}",
                f"USB::Endpoint::EPNumber::EP{2 * index + 2}",
                str(cdc["rx_fifo_size"]),
                str(cdc["tx_fifo_size"]),
                str(cdc["queue_size"]),
                *([f'"{interface}"', f'"{interface}"'] if interface else []),
            ],
        )
    out_cfgs = [Braces("usb0_ep0_out_buf", "sizeof(usb0_ep0_out_buf)")]
    in_cfgs = [Braces("usb0_ep0_in_buf", "sizeof(usb0_ep0_in_buf)")]
    for index in range(len(cdcs)):
        out_cfgs.append(
            Braces(f"usb0_ep{index + 1}_out_buf", f"sizeof(usb0_ep{index + 1}_out_buf)")
        )
        in_cfgs.append(
            Braces(f"usb0_ep{2 * index + 1}_in_buf", f"sizeof(usb0_ep{2 * index + 1}_in_buf)")
        )
        in_cfgs.append(
            Braces(f"usb0_ep{2 * index + 2}_in_buf", f"sizeof(usb0_ep{2 * index + 2}_in_buf)")
        )
    lines += layout_statement(
        "static HPMUSBDevice* usb0 = new (usb0_storage) HPMUSBDevice",
        [
            "HPM_USB0",
            "IRQn_USB0",
            "true" if usb_info["high_speed"] else "false",
            Braces(*out_cfgs),
            Braces(*in_cfgs),
            f"0x{usb_info['vid']:X}",
            f"0x{usb_info['pid']:X}",
            f"0x{usb_info['bcd']:X}",
            Braces("&usb0_strings"),
            Braces(Braces(*(f"&{name}" for name in cdc_names))),
            "hardware_id.Data()",
        ],
    )
    if not usb_info["has_vbus_pin"]:
        lines.append(f"{INDENT}usb_phy_using_internal_vbus(HPM_USB0);")
    lines.append(f"{INDENT}usb0->Init(false);")
    lines.append(f"{INDENT}usb0->Start(false);")
    return lines


def _buffers(peripherals: dict[str, list]) -> list[str]:
    """DMA 缓冲区定义：每个 I2C 一个按 64 字节对齐的暂存缓冲区。
    The DMA buffer declarations: one 64-byte-aligned staging buffer per I2C instance.
    """
    i2cs = peripherals.get("I2C", [])
    if not i2cs:
        return []
    lines = stm32.wrap_comment(
        f"DMA buffers: {I2C_DMA_ALIGN}-byte-aligned dma_mgr staging buffer for each I2C."
    )
    for name, _instance, _record, _channel in i2cs:
        size = _i2c_buffer_size(name)
        lines.append(f"alignas({I2C_DMA_ALIGN}) static uint8_t {name}_buf[{size}];")
    return lines


def _notice(project_data: dict) -> list[str]:
    """文件开头的说明：由哪个 .hpmpc 生成、Pinmux Tool 和 BSP 各管什么、只改 User Code 区域。
    The notice at the start of the file: which .hpmpc it was generated from, what the Pinmux
    Tool and the BSP own and that only the User Code regions are for editing.
    """
    functions = _functions_text(project_data)
    if _main_calls(project_data):
        pins = f"configures the pins via {functions} in main.c"
    else:
        pins = f"defines the pins in {functions}, which main.c does not call,"
    return [GENERATED_NOTICE] + stm32.wrap_comment(
        f"Generated from {project_data.get('Hpmpc', 'the HPM Pinmux Tool project')}"
        f" ({project_data.get('Mcu', {}).get('Type', '')}); the Pinmux Tool {pins} and main.c"
        ' stays BSP-owned. Put application code between the "User Code Begin" and "User Code'
        ' End" markers.'
    )


def _main_calls(project_data: dict) -> bool:
    """main.c 是否真的调用了读到引脚的 pinmux 函数；为假时引脚取自 init_bsp_pins 兜底。旧的
    工程 YAML 没有 MainCalls，按调用了处理。
    Whether main.c really calls the pinmux functions the pins were read from; false when the
    pins come from the init_bsp_pins fallback. An older project YAML has no MainCalls and counts
    as calling them.
    """
    return bool(project_data.get("MainCalls", project_data.get("MainFunctions")))


def _functions_text(project_data: dict) -> str:
    """读到引脚的 pinmux 函数，写成 init_bsp_pins() 这样的列表；没有时为 "no pinmux function"。
    The pinmux functions the pins were read from, listed as init_bsp_pins(); "no pinmux
    function" when there is none.
    """
    names = project_data.get("MainFunctions") or []
    return ", ".join(f"{name}()" for name in names) or "no pinmux function"


def _includes(project_data: dict, use_xrobot: bool, usb_enabled: bool = False) -> list[str]:
    """include 列表：app_main.h，启用 USB 时的 <new>，libxr.hpp 与按字母序排列的驱动/SDK 头文件，
    XRobot 再加 xrobot_main.hpp。
    The includes: app_main.h, <new> when USB is enabled, libxr.hpp and the driver/SDK headers in
    alphabetical order, plus xrobot_main.hpp with XRobot.
    """
    peripherals = project_data.get("Peripherals", {})
    drivers = ["hpm_soc.h", "hpm_timebase.hpp", "hpm_power.hpp"]
    if project_data.get("GPIO"):
        drivers.append("hpm_gpio.hpp")
    for kind in ("I2C", "PWM"):
        if peripherals.get(kind):
            drivers.append(f"hpm_{kind.lower()}.hpp")
    if usb_enabled:
        drivers.extend(
            [
                "cdc_uart.hpp",
                "driver_async_condition.hpp",
                "hpm_clock_drv.h",
                "hpm_hardware_id.hpp",
                "hpm_usb.hpp",
                "hpm_usb_drv.h",
            ]
        )
    if use_xrobot:
        drivers.append("xrobot_main.hpp")
    lines = ['#include "app_main.h"', ""]
    if usb_enabled:
        lines += ["#include <new>", ""]
    lines += ['#include "libxr.hpp"', *[f'#include "{header}"' for header in sorted(drivers)]]
    return lines + ["", "using namespace LibXR;"]


def generate_full_code(project_data: dict, use_xrobot: bool, existing_code: str) -> str:
    """生成 app_main 源文件的完整内容，并填回已有代码中 User Code 区域的内容。
    Generate the full content of the app_main source file and put back the User Code bodies of
    the existing code.
    """
    peripherals = _peripherals(project_data)
    gpio, gpio_entries, existing_objects, type_errors = _gpio_names(project_data)
    usb_info = _usb_config(project_data)
    default_3 = (
        []
        if use_xrobot
        else [
            f"{INDENT}while (true)",
            f"{INDENT}{{",
            f"{INDENT * 2}Thread::Sleep(UINT32_MAX);",
            f"{INDENT}}}",
        ]
    )
    lines = _notice(project_data)
    lines += _includes(project_data, use_xrobot, usb_enabled=(usb_info is not None))
    lines += ["", "/* User Code Begin 1 */", "/* User Code End 1 */"]
    buffers = _buffers(peripherals)
    usb_storage = _usb_storage(usb_info)
    if buffers and usb_storage:
        lines += [""] + buffers + [""] + usb_storage
    elif buffers or usb_storage:
        lines += [""] + buffers + usb_storage
    lines += ["", 'extern "C" void app_main(void)', "{"]
    lines += [f"{INDENT}/* User Code Begin 2 */", f"{INDENT}/* User Code End 2 */", ""]
    lines += _sections(project_data, peripherals, gpio, usb_info, use_xrobot)
    lines += ["", f"{INDENT}/* User Code Begin 3 */"] + default_3
    lines.append(f"{INDENT}/* User Code End 3 */")
    if use_xrobot:
        lines.append(f"{INDENT}XROBOT_MAIN();")
    lines.append("}")
    generated = stm32._assemble_source(lines)
    problems = type_errors + stm32.gpio_name_problems(
        gpio_entries,
        generated,
        use_xrobot,
        vendor_problem=_hpm_vendor_problem,
        existing_objects=existing_objects,
    )
    if problems:
        _fail(
            tr(
                f"{stm32.libxr_config_origin}: rename these GPIO objects:\n  ",
                f"{stm32.libxr_config_origin}：请重命名以下 GPIO 对象：\n  ",
            )
            + "\n  ".join(problems)
        )
    return stm32._preserve_generated_regions(existing_code, generated)


def _check_soc(project_data: dict) -> None:
    """工程 YAML 的 SoC 和封装必须在芯片引脚数据里（大写）；不认识的 SoC 无法判断有没有 PWM
    外设，报错退出。
    The SoC and the package of the project YAML must be in the chip pin data (upper case); for
    an unknown SoC it cannot be told whether it has a PWM peripheral, so an error is logged and
    generation exits.
    """
    soc = str(project_data.get("Mcu", {}).get("Type") or "")
    try:
        pin_layout.layout_hpm(soc, project_data.get("Package"))
    except ValueError as error:
        _fail(str(error))


def initialize_registry(use_xrobot: bool) -> None:
    """清空生成对象的登记表，使同一次进程中的下一次生成不带上次的对象；use_xrobot 为真时先
    登记 power_manager（PowerManager）。
    Clear the registry of generated objects, so the next generation in the same process
    carries no objects over; with use_xrobot, power_manager (PowerManager) is registered
    first.
    """
    stm32.registered_devices.clear()
    stm32.registered_origins.clear()
    stm32.used_headers.clear()
    if use_xrobot:
        stm32._register_device("power_manager", "PowerManager", tr("power manager", "电源管理器"))


def reset_settings() -> None:
    """把生效的设置恢复为 HPM 的默认集合：STM32 专用的段剔除，I2C、PWM 和 GPIO 段补上。
    Restore the effective settings to the HPM default set: the STM32-only sections removed
    and the I2C, PWM and GPIO sections added.
    """
    stm32.reset_settings()
    for key in STM32_ONLY_SECTIONS:
        stm32.libxr_settings.pop(key, None)
    stm32.libxr_settings.pop("Terminal", None)
    stm32.libxr_settings.pop("software_timer", None)
    stm32.libxr_settings.pop("terminal_source", None)
    stm32._settings("I2C")
    stm32._settings("PWM")
    stm32._settings("GPIO")


def generate(
    input_path: str, output_path: str, use_xrobot: bool = False, libxr_config: str = ""
) -> None:
    """生成 output_path 指定的 app_main 源文件，以及同一目录中的 app_main.h 和 libxr_config.yaml。
    Generate the app_main source file output_path, and app_main.h and libxr_config.yaml in the
    same directory.

    每次从默认设置开始，合并 libxr_config（libxr_config.yaml 的路径或 URL，为空时读取输出目录中
    的文件）。全部文件先在内存中生成，没有错误时才写出，并且只写内容有变化的文件。已有输出文件
    中 User Code 区域的内容被保留。出错时记录错误（调试日志另记调用栈）并以状态 1 退出。
    Every run starts from the default settings and merges libxr_config, the path or URL of
    libxr_config.yaml, or the file in the output directory when empty. All files are generated
    in memory first and written only when nothing failed, and only the files whose content
    changed are written. The User Code bodies of an existing output file are kept. An error is
    logged, with the traceback at debug level, and exits with status 1.
    """
    try:
        output_dir = os.path.dirname(output_path) or os.curdir

        reset_settings()
        project_data = stm32.load_configuration(input_path)
        _check_soc(project_data)
        stm32.load_libxr_config(output_dir, libxr_config)
        # load_configuration 又写入了 SYSTEM（HPM 只有裸机），再剔除一次。
        # load_configuration has written SYSTEM again (HPM is bare metal only); remove it
        # once more.
        stm32.libxr_settings.pop("SYSTEM", None)
        stm32._settings("I2C")
        stm32._settings("PWM")
        stm32._settings("GPIO")
        initialize_registry(use_xrobot)

        existing_code = ""
        if os.path.exists(output_path):
            with open(output_path, encoding="utf-8") as file:
                existing_code = file.read()
        stm32.reject_user_hardware_container(existing_code, use_xrobot)
        if use_xrobot:
            stm32.reject_user_xrobot_main(existing_code)
            existing_code = stm32._without_default_loop(existing_code)

        files = {
            os.path.basename(output_path): generate_full_code(
                project_data, use_xrobot, existing_code
            ),
            "app_main.h": stm32.app_main_header(),
            "libxr_config.yaml": stm32.libxr_config_text(),
        }

        os.makedirs(output_dir, exist_ok=True)
        written, unchanged = [], []
        for name, text in files.items():
            path = os.path.join(output_dir, name)
            (written if stm32._write_if_changed(path, text) else unchanged).append(name)
        stm32._report_files(output_dir, written, unchanged, [])
    except SystemExit:
        raise
    except Exception as error:
        logging.error(tr(f"Generation failed: {str(error)}", f"生成失败：{str(error)}"))
        logging.debug(tr("Traceback:", "调用栈："), exc_info=True)
        sys.exit(1)
