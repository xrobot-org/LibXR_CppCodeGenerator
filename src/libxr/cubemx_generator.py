#!/usr/bin/env python

"""以 `-sj`（`--script-json`）模式运行 STM32CubeMX 生成工程代码并校验 JSON 返回结果。
Run STM32CubeMX in `-sj` (`--script-json`) mode to generate project code and verify JSON results.

通过 `project generate noFirmwareDownload` 避免缺包挂起，在 `--download` 下预先调用 `swmgr`
安装 `.ioc` 声明的固件包，并在末尾执行 `status` 核对实际生成状态。
Uses `project generate noFirmwareDownload` to fail fast on missing firmware, optionally pre-installs
the package declared in `.ioc` via `swmgr` under `--download`, and appends `status` to verify the
final generation outcome.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from xr_syntax.i18n import tr

LOGGER = logging.getLogger(__name__)

DEFAULT_EXPECT_PATHS = ("Core/Inc", "Drivers")
DEFAULT_GENERATE_CODE_EXPECT_PATHS = ("Inc", "Src")

_FW_PACKAGE_RE = re.compile(
    r"STM32Cube\s+FW_([A-Za-z0-9]+)\s+V?(\d+(?:\.\d+)+(?:[A-Za-z0-9._-]+)?)"
)


def _friendly_path_name(path: str) -> str:
    """路径的末级名称，用于提示信息（'.' 显示为当前目录名）；没有末级名称（如根目录）时为绝对路径。
    The last component of a path for messages, so '.' shows the current folder name; the
    absolute path when there is none, as for a root directory.
    """
    abs_path = os.path.abspath(path)
    base = os.path.basename(abs_path.rstrip(os.sep))
    return base or abs_path


def _resolve_existing_path(path_or_cmd: str) -> str:
    """把路径或命令名解析为已存在路径的绝对路径：先展开 ~ 和环境变量，再查文件系统和 PATH。
    Resolve a path or command name to the absolute path of an existing path: ~ and environment
    variables are expanded, then the file system and PATH are searched.

    Raises:
        FileNotFoundError: 路径不存在，PATH 中也找不到。
            The path does not exist and is not found on PATH.
    """
    expanded = os.path.expandvars(os.path.expanduser(path_or_cmd))
    if os.path.exists(expanded):
        return os.path.abspath(expanded)
    found = shutil.which(expanded)
    if found:
        return os.path.abspath(found)
    raise FileNotFoundError(
        tr(
            f"{path_or_cmd} does not exist and is not a command on PATH",
            f"{path_or_cmd} 不存在，PATH 中也没有这个命令",
        )
    )


def _iter_cubemx_candidates() -> Iterable[str]:
    """按顺序给出 STM32CubeMX 的候选位置：先是环境变量 STM32CUBEMX_CMD、CUBEMX_CMD、STM32CUBEMX
    中的非空值，再是当前平台的默认安装位置。
    Yield candidate STM32CubeMX locations in order: the non-empty values of the environment
    variables STM32CUBEMX_CMD, CUBEMX_CMD and STM32CUBEMX, then the platform's default install
    locations.
    """
    env_candidates = (
        os.environ.get("STM32CUBEMX_CMD", ""),
        os.environ.get("CUBEMX_CMD", ""),
        os.environ.get("STM32CUBEMX", ""),
    )
    for value in env_candidates:
        if value:
            yield value

    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        program_files = os.environ.get("PROGRAMFILES", "")
        candidates = [
            "STM32CubeMX.exe",
            os.path.join(local_appdata, "Programs", "STM32CubeMX", "STM32CubeMX.exe"),
            os.path.join(
                program_files, "STMicroelectronics", "STM32Cube", "STM32CubeMX", "STM32CubeMX.exe"
            ),
        ]
    else:
        home = os.path.expanduser("~")
        candidates = [
            "STM32CubeMX",
            os.path.join(home, "STM32CubeMX", "STM32CubeMX"),
            "/opt/st/stm32cubemx/STM32CubeMX",
            "/usr/local/bin/STM32CubeMX",
        ]

    yield from candidates


def resolve_cubemx_command(explicit_cmd: str = "") -> str:
    """STM32CubeMX 的绝对路径：给出 explicit_cmd 时只解析它，否则取第一个存在的候选位置。
    The absolute path of STM32CubeMX: explicit_cmd alone when given, else the first candidate
    location that exists.

    Raises:
        FileNotFoundError: 找不到 STM32CubeMX。
            STM32CubeMX was not found.
    """
    if explicit_cmd:
        return _resolve_existing_path(explicit_cmd)

    for candidate in _iter_cubemx_candidates():
        try:
            return _resolve_existing_path(candidate)
        except FileNotFoundError:
            continue

    raise FileNotFoundError(
        tr(
            "Unable to locate STM32CubeMX. Pass --cubemx-cmd or set STM32CUBEMX_CMD.",
            "找不到 STM32CubeMX。请传入 --cubemx-cmd 或设置 STM32CUBEMX_CMD。",
        )
    )


def _iter_java_candidates(cubemx_cmd: str) -> Iterable[str]:
    """按顺序给出 Java 的候选位置：环境变量 STM32CUBEMX_JAVA、JAVA_CMD 中的非空值，JAVA_HOME 下的
    java，CubeMX 同目录 jre 中的 java，最后是命令名 java。
    Yield candidate Java locations in order: the non-empty values of the environment variables
    STM32CUBEMX_JAVA and JAVA_CMD, java under JAVA_HOME, java in the jre next to CubeMX, and
    finally the command name java.
    """
    env_candidates = (
        os.environ.get("STM32CUBEMX_JAVA", ""),
        os.environ.get("JAVA_CMD", ""),
    )
    for value in env_candidates:
        if value:
            yield value

    java_home = os.environ.get("JAVA_HOME", "")
    if java_home:
        yield os.path.join(java_home, "bin", "java.exe" if os.name == "nt" else "java")

    cubemx_dir = os.path.dirname(os.path.abspath(cubemx_cmd))
    bundled_java = os.path.join(cubemx_dir, "jre", "bin", "java.exe" if os.name == "nt" else "java")
    yield bundled_java
    yield "java"


def resolve_java_command(cubemx_cmd: str, java_cmd: str = "") -> str:
    """运行 CubeMX .jar 所用 Java 的绝对路径：给出 java_cmd 时只解析它，否则取第一个存在的候选位置。
    The absolute path of the Java that runs a CubeMX .jar: java_cmd alone when given, else the
    first candidate location that exists.

    Raises:
        FileNotFoundError: 找不到 Java。
            No Java runtime was found.
    """
    if java_cmd:
        return _resolve_existing_path(java_cmd)

    for candidate in _iter_java_candidates(cubemx_cmd):
        try:
            return _resolve_existing_path(candidate)
        except FileNotFoundError:
            continue

    raise FileNotFoundError(
        tr(
            "Unable to locate Java runtime for STM32CubeMX. "
            "Pass --java-cmd or use --launch-mode direct.",
            "找不到运行 STM32CubeMX 所需的 Java。请传入 --java-cmd 或使用 --launch-mode direct。",
        )
    )


def _is_java_archive(cubemx_cmd: str) -> bool:
    """路径的扩展名为 .jar 时为 True，不区分大小写。
    True when the path has the .jar extension, ignoring case.
    """
    return os.path.splitext(cubemx_cmd)[1].lower() == ".jar"


def _format_script_path(path: str) -> str:
    """把路径写成 CubeMX 脚本中的形式：绝对路径，Windows 上用正斜杠，含空白时加双引号。
    Format a path for a CubeMX script: absolute, with forward slashes on Windows, and in double
    quotes when it contains whitespace.
    """
    normalized = os.path.abspath(path)
    if os.name == "nt":
        normalized = normalized.replace("\\", "/")
    if any(ch.isspace() for ch in normalized):
        return f'"{normalized}"'
    return normalized


def _ioc_firmware_package(ioc_path: str) -> str | None:
    """从 .ioc 读取 ProjectManager.FirmwarePackage 并转为 swmgr 小写包名，无法解析时返回 None。
    Read ProjectManager.FirmwarePackage from an .ioc file and convert it to a lowercase swmgr
    package name, or return None if absent or unrecognized.
    """
    try:
        with open(ioc_path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                stripped = line.strip()
                if not stripped.startswith("ProjectManager.FirmwarePackage="):
                    continue
                _, _, value = stripped.partition("=")
                match = _FW_PACKAGE_RE.fullmatch(value.strip())
                if match:
                    return f"stm32cube_{match.group(1).lower()}_{match.group(2).lower()}"
                return None
    except OSError:
        return None
    return None


def build_cubemx_script(
    ioc_path: str,
    generate_code_dir: str = "",
    *,
    download: bool = False,
) -> str:
    """构造 CubeMX 脚本：可选先用 swmgr 安装固件包，再加载 .ioc、生成代码、检查 status 后 exit。
    注意 `generate code <目录>` 只向目标目录输出 Inc/ 与 Src/，不生成完整工具链工程，也不接受
    noFirmwareDownload。
    Build the CubeMX script: optionally install the firmware package via swmgr, load the .ioc,
    generate code, query status, and exit. Note that `generate code <dir>` emits only `Inc/` and
    `Src/` directly into `<dir>` rather than a full toolchain project, and ignores firmware checks.
    """
    script_lines: list[str] = []
    if download:
        package = _ioc_firmware_package(ioc_path)
        if not package:
            raise ValueError(
                tr(
                    f"Cannot determine STM32Cube firmware package from {ioc_path} for --download",
                    f"无法从 {ioc_path} 解析 STM32Cube 固件包名，无法执行 --download",
                )
            )
        script_lines.append("swmgr wait")
        script_lines.append(f"swmgr install {package} accept")
    script_lines.append(f"config load {_format_script_path(ioc_path)}")
    if generate_code_dir:
        script_lines.append(f"generate code {_format_script_path(generate_code_dir)}")
    else:
        script_lines.append("project generate noFirmwareDownload")
    script_lines.append("status")
    script_lines.append("exit")
    return "\n".join(script_lines) + "\n"


def _shell_join(args: Sequence[str]) -> str:
    """把参数拼成一行按 shell 规则引用的命令，用于日志。
    Join arguments into one shell-quoted command line for logs.
    """
    return shlex.join(args)


def _java_user_state_options() -> list[str]:
    """以 java -jar 启动 CubeMX 时附加的 JVM 参数：user.home 设为当前用户主目录，Java 首选项
    根目录设为其中的 .java。
    JVM options added when CubeMX is started through java -jar: user.home set to the current
    user's home directory and the Java preferences root to .java inside it.
    """
    java_home = os.path.abspath(os.path.expanduser("~"))
    prefs_root = os.path.join(java_home, ".java")
    return [
        f"-Duser.home={java_home}",
        f"-Djava.util.prefs.userRoot={prefs_root}",
    ]


def _bundled_cubemx(cubemx_cmd: str) -> tuple[str, str] | None:
    """CubeMX 安装中的 (jar, 自带 JRE 的 java)：jar 是可执行文件旁边的 STM32CubeMX.jar，没有时是
    可执行文件本身（CubeMX 6.18 起 jar 嵌在 STM32CubeMX.exe 中）；找不到 jar 或 JRE 时为 None。
    The (jar, java of the bundled JRE) of a CubeMX installation: the jar is STM32CubeMX.jar next
    to the executable, or else the executable itself (from CubeMX 6.18 the jar is embedded in
    STM32CubeMX.exe); None when the jar or the JRE is missing.
    """
    if _is_java_archive(cubemx_cmd):
        return None
    folder = os.path.dirname(os.path.abspath(cubemx_cmd))
    java = os.path.join(folder, "jre", "bin", "java.exe" if os.name == "nt" else "java")
    if not os.path.isfile(java):
        return None
    jar = os.path.join(folder, "STM32CubeMX.jar")
    if os.path.isfile(jar):
        return jar, java
    if zipfile.is_zipfile(cubemx_cmd):
        return os.path.abspath(cubemx_cmd), java
    return None


def _launcher_options(cubemx_cmd: str) -> list[str]:
    """CubeMX 启动器配置（与可执行文件同名的 .l4j.ini）中的 JVM 参数；没有该文件时为空。
    The JVM options in the CubeMX launcher configuration (the .l4j.ini named like the
    executable); empty when there is no such file.
    """
    ini_path = os.path.splitext(os.path.abspath(cubemx_cmd))[0] + ".l4j.ini"
    try:
        with open(ini_path, encoding="utf-8") as stream:
            lines = stream.read().splitlines()
    except OSError:
        return []
    options = []
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#"):
            options.extend(line.split())
    return options


def build_cubemx_command(
    cubemx_cmd: str,
    script_path: str,
    launch_mode: str = "auto",
    java_cmd: str = "",
    silent: bool = False,
) -> list[str]:
    """组成让 STM32CubeMX 以 `-sj`（`--script-json`）执行 script_path 脚本的命令行。
    Build the command line that runs STM32CubeMX in `-sj` (`--script-json`) mode on script_path.

    launch_mode 为 java，或为 auto 且能找到 .jar（cubemx_cmd 本身，或带自带 JRE 的安装中的 jar，
    见 _bundled_cubemx）时，用 java -jar 启动并带上启动器配置中的 JVM 参数。否则直接启动，其中
    .py 文件用当前 Python 解释器运行。silent 参数仅为兼容保留，不附加会打开日志噪音的 -s。
    With launch_mode java, or auto when a .jar is found, CubeMX is started through java -jar with
    its launcher JVM options. Otherwise it is launched directly, running .py files via the current
    Python interpreter. The silent parameter is kept for compatibility only and does not append -s.

    Raises:
        ValueError: launch_mode 不是 auto、direct、java 之一，或 java 模式下找不到 CubeMX 的 .jar。
            launch_mode is not auto, direct or java, or java mode finds no CubeMX .jar.
        FileNotFoundError: 需要 java -jar 启动但找不到 Java。
            java -jar is needed but no Java runtime was found.
    """
    del silent
    launch_mode = launch_mode.lower()
    if launch_mode not in {"auto", "direct", "java"}:
        raise ValueError(
            tr(f"Unsupported launch mode: {launch_mode}", f"不支持的启动方式：{launch_mode}")
        )

    is_jar = _is_java_archive(cubemx_cmd)
    bundled = _bundled_cubemx(cubemx_cmd)
    use_java = launch_mode == "java" or (launch_mode == "auto" and (is_jar or bundled is not None))

    if use_java and not is_jar and bundled is None:
        raise ValueError(
            tr(
                "Java launch mode requires an STM32CubeMX .jar path, or an installation with its "
                "jre folder and STM32CubeMX.jar (or a jar embedded in the executable).",
                "java 启动方式需要 STM32CubeMX 的 .jar 路径，或带 jre 目录和 STM32CubeMX.jar"
                "（或可执行文件内嵌 jar）的安装。",
            )
        )

    if use_java:
        if is_jar:
            jar = cubemx_cmd
            java = resolve_java_command(cubemx_cmd, java_cmd)
            options = []
        else:
            jar, bundled_java = bundled
            java = _resolve_existing_path(java_cmd) if java_cmd else bundled_java
            options = _launcher_options(cubemx_cmd)
        return [java, *_java_user_state_options(), *options, "-jar", jar, "-sj", script_path]

    if cubemx_cmd.lower().endswith(".py"):
        return [sys.executable, cubemx_cmd, "-sj", script_path]

    if os.path.basename(cubemx_cmd).lower() == "stm32cubemx.exe":
        LOGGER.warning(
            tr(
                "STM32CubeMX.exe starts CubeMX and returns at once, so the generation is not "
                "awaited; use --launch-mode auto",
                "STM32CubeMX.exe 启动 CubeMX 后立即返回，不会等待生成结束；"
                "请使用 --launch-mode auto",
            )
        )
    return [cubemx_cmd, "-sj", script_path]


def find_ioc_file(directory: str) -> str | None:
    """目录中唯一的 .ioc 文件的路径；没有时为 None。
    The path of the only .ioc file in the directory; None when there is none.

    Raises:
        ValueError: 目录中有多个 .ioc 文件。
            The directory holds several .ioc files.
    """
    ioc_files = sorted(name for name in os.listdir(directory) if name.endswith(".ioc"))
    if len(ioc_files) > 1:
        raise ValueError(
            tr(
                f"{directory} holds several .ioc files ({', '.join(ioc_files)}); pass --ioc",
                f"{directory} 中有多个 .ioc 文件（{'、'.join(ioc_files)}）；请用 --ioc 指定",
            )
        )
    return os.path.join(directory, ioc_files[0]) if ioc_files else None


@dataclass
class CubeMXRunResult:
    """一次 STM32CubeMX 运行的命令、脚本路径、标准输出、标准错误、退出码和日志目录。
    The command, script path, stdout, stderr, exit code and log directory of one STM32CubeMX run.

    没有写日志时 log_dir 为空字符串。临时脚本在返回前已删除，此时 script_path 只记录其原位置。
    log_dir is an empty string when no logs were written. A temporary script is deleted before
    the result is returned; script_path then only records where it was.
    """

    command: list[str]
    script_path: str
    stdout: str
    stderr: str
    returncode: int
    log_dir: str = ""


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """结束进程及其子进程：Windows 上执行 taskkill /T /F；其他平台向进程组发送 SIGTERM，3 秒后仍未
    退出则发送 SIGKILL。
    Terminate a process and its children: taskkill /T /F on Windows; elsewhere SIGTERM to the
    process group, then SIGKILL when it has not exited after 3 seconds.

    上述操作无法执行时只结束该进程本身；进程已退出时不做任何事。
    When that cannot be done, only the process itself is killed; an exited process is left alone.
    """
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return
        except Exception:
            pass
    elif hasattr(os, "killpg"):
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
            return
        except ProcessLookupError:
            return
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
                return
            except ProcessLookupError:
                return
            except Exception:
                pass
        except Exception:
            pass
    process.kill()


def _tail_text(text: str, lines: int = 40) -> str:
    """文本的最后 lines 行（默认 40 行），用于错误信息。
    The last lines of a text, 40 by default, for error messages.
    """
    text_lines = text.splitlines()
    return "\n".join(text_lines[-lines:])


def _write_text_file(path: str, content: str) -> None:
    """以 UTF-8 和 LF 换行写入文本文件，覆盖已有内容。
    Write a text file as UTF-8 with LF line endings, replacing any existing content.
    """
    with open(path, "w", encoding="utf-8", newline="\n") as file:
        file.write(content)


def _prepare_script_path(project_dir: str, script_path: str, keep_script: bool) -> tuple[str, bool]:
    """决定 CubeMX 脚本的写入位置。
    Choose where the CubeMX script is written.

    Returns:
        (脚本路径, 运行后是否删除)：给出 script_path 时用它；keep_script 时为工程目录中的
        cubemx_generate.txt；否则为在工程目录中新建的临时文件，运行后删除。
        (script path, whether to delete it after the run): script_path when given;
        cubemx_generate.txt in the project directory with keep_script; otherwise a new
        temporary file in the project directory, deleted after the run.
    """
    if script_path:
        return os.path.abspath(script_path), False
    if keep_script:
        return os.path.join(project_dir, "cubemx_generate.txt"), False

    fd, name = tempfile.mkstemp(prefix="cubemx_generate_", suffix=".txt", dir=project_dir)
    os.close(fd)
    return name, True


def _simple_cortex_m_folder(context: dict) -> str:
    """从简单 Cortex-M 上下文（如 CORTEXM7、CORTEXM0PLUS）推导 CubeMX 子目录名（CM7、CM0PLUS）。
    Derive CubeMX's core subfolder name (e.g. CM7, CM0PLUS) from a simple Cortex-M context.
    """
    return f"CM{context['normalized'][len('CORTEXM') :]}"


def _default_expect_paths(ioc_file: str, *, generate_code_dir: str = "") -> Sequence[str]:
    """默认的生成结果检查路径：未指定 generate_code_dir 时（project generate），单核为根目录
    的 Core/Inc 和 Drivers，多核为各核子工程的 Core/Inc；指定 generate_code_dir 时
    （generate code），CubeMX 直接按核心名输出到目标目录，单核检查 Inc 和 Src，多核统一由
    `.ioc` 上下文推导各核的 CM<core>/Inc。
    The default paths generation must produce: for `project generate`, Core/Inc and Drivers on
    single-core or every core's Core/Inc on multicore; for `generate code <dir>`, CubeMX emits
    directly under `<dir>`, so check Inc and Src on single-core or each core's `CM<core>/Inc`
    from the `.ioc` contexts on multicore.
    """
    from libxr.config_cubemx_project import (
        _is_simple_cortex_m_context,
        detect_cube_contexts,
        select_cube_contexts,
    )

    if generate_code_dir:
        try:
            raw_contexts = detect_cube_contexts(ioc_file)
        except (OSError, ValueError):
            raw_contexts = []
        if len(raw_contexts) >= 2 and all(
            _is_simple_cortex_m_context(context) for context in raw_contexts
        ):
            return [
                os.path.join(_simple_cortex_m_folder(context), "Inc") for context in raw_contexts
            ]
        return DEFAULT_GENERATE_CODE_EXPECT_PATHS

    try:
        contexts = select_cube_contexts(ioc_file)
    except (OSError, ValueError):
        contexts = []
    if contexts:
        return [os.path.join(context["project_dir"], "Core", "Inc") for context in contexts]
    return DEFAULT_EXPECT_PATHS


def _normalize_expect_paths(base_dir: str, expect_paths: Sequence[str]) -> list[str]:
    """把期望路径转为绝对路径，相对路径以 base_dir 为基准。
    Make expected paths absolute, resolving relative ones against base_dir.
    """
    resolved = []
    for path in expect_paths:
        if os.path.isabs(path):
            resolved.append(os.path.abspath(path))
        else:
            resolved.append(os.path.abspath(os.path.join(base_dir, path)))
    return resolved


def _expected_command_prefix(script_line: str) -> str:
    """提取脚本行对应的 JSON `command` 前缀，便于逐条校验 `-sj` 输出顺序。
    Extract the expected JSON `command` prefix for a script line to verify `-sj` ordering.
    """
    if script_line.startswith("config load"):
        return "config load"
    if script_line.startswith("project generate"):
        return "project generate"
    if script_line.startswith("generate code"):
        return "generate code"
    if script_line.startswith("swmgr "):
        parts = script_line.split(maxsplit=2)
        if len(parts) >= 2:
            return f"{parts[0]} {parts[1]}"
    return script_line


def _command_matches(actual_command: str, script_line: str) -> bool:
    """判断实际 JSON `command` 字段是否与脚本行的命令前缀一致。
    Return True when an emitted JSON `command` matches the expected script line prefix.
    """
    prefix = _expected_command_prefix(script_line)
    return actual_command == prefix or actual_command.startswith(prefix + " ")


def _check_script_json_results(script_text: str, stdout_text: str) -> None:
    """解析 STM32CubeMX `-sj` 输出中的逐命令 JSON 与末尾 `status`，任一命令失败、命令序列或
    数量不匹配，或 `generationStatus == "failure"` 时抛出 RuntimeError。
    Parse per-command JSON objects and the trailing `status` object from CubeMX `-sj` stdout;
    raise RuntimeError when any command fails, the JSON sequence/count mismatches, or generation fails.
    """
    commands = [line.strip() for line in script_text.splitlines() if line.strip()]
    commands = [command for command in commands if command != "exit"]

    records: list[dict] = []
    for raw_line in stdout_text.splitlines():
        stripped = raw_line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "command" in parsed and "result" in parsed:
            records.append(parsed)

    for record in records:
        result_val = record.get("result")
        command_name = str(record.get("command") or "unknown")
        error_obj = record.get("error") if isinstance(record.get("error"), dict) else {}
        data_obj = record.get("data") if isinstance(record.get("data"), dict) else {}
        if result_val == "success":
            continue
        if result_val == "warning":
            warn_msg = str(error_obj.get("message") or data_obj.get("warnings") or "").strip()
            LOGGER.warning(
                tr(
                    f"STM32CubeMX command '{command_name}' completed with warnings: {warn_msg}",
                    f"STM32CubeMX 命令 '{command_name}' 执行返回警告：{warn_msg}",
                )
                if warn_msg
                else tr(
                    f"STM32CubeMX command '{command_name}' completed with warnings",
                    f"STM32CubeMX 命令 '{command_name}' 执行返回警告",
                )
            )
            continue
        code = str(error_obj.get("code") or "")
        message = str(error_obj.get("message") or data_obj.get("warnings") or "")
        suggested = str(data_obj.get("suggestedCommand") or "")

        details: list[str] = []
        if code:
            details.append(f"[{code}]")
        if message:
            details.append(message)
        if suggested:
            details.append(tr(f"Suggested: {suggested}", f"建议命令：{suggested}"))
        if code == "FIRMWARE_PACKAGE_UNAVAILABLE":
            details.append(
                tr(
                    "Or pass --download to install the missing firmware package automatically.",
                    "或传入 --download 自动安装缺少的固件包。",
                )
            )
        detail_text = " ".join(details) if details else _tail_text(stdout_text, 15)
        raise RuntimeError(
            tr(
                f"STM32CubeMX command '{command_name}' failed: {detail_text}",
                f"STM32CubeMX 命令 '{command_name}' 失败：{detail_text}",
            )
        )

    if len(records) < len(commands):
        version_hint = (
            " "
            + tr(
                "(STM32CubeMX 6.19.0 or newer is required for -sj/--script-json mode)",
                "（请确认使用 STM32CubeMX 6.19.0 及以上版本，仅 6.19+ 支持 -sj/--script-json 模式）",
            )
            if len(records) == 0
            else ""
        )
        raise RuntimeError(
            tr(
                f"STM32CubeMX did not complete all script commands "
                f"({len(records)}/{len(commands)}){version_hint}",
                f"STM32CubeMX 未完成全部脚本命令（{len(records)}/{len(commands)}）{version_hint}",
            )
            + "\n"
            + _tail_text(stdout_text, 15)
        )
    if len(records) > len(commands):
        raise RuntimeError(
            tr(
                f"STM32CubeMX returned unexpected extra JSON records ({len(records)}/{len(commands)})",
                f"STM32CubeMX 返回了多余的 JSON 命令记录（{len(records)}/{len(commands)}）",
            )
            + "\n"
            + _tail_text(stdout_text, 15)
        )

    for index, (script_line, record) in enumerate(zip(commands, records, strict=True), start=1):
        actual_command = str(record.get("command") or "")
        if not _command_matches(actual_command, script_line):
            expected_prefix = _expected_command_prefix(script_line)
            raise RuntimeError(
                tr(
                    f"STM32CubeMX JSON command mismatch at step {index}: "
                    f"expected '{expected_prefix}', got '{actual_command}'",
                    f"STM32CubeMX 第 {index} 步 JSON 命令不匹配：预期 '{expected_prefix}'，"
                    f"实际 '{actual_command}'",
                )
                + "\n"
                + _tail_text(stdout_text, 15)
            )

    if "status" in commands:
        status_record = next((r for r in reversed(records) if r.get("command") == "status"), None)
        if status_record is None:
            raise RuntimeError(
                tr(
                    "STM32CubeMX did not return a status JSON record",
                    "STM32CubeMX 未返回 status JSON 记录",
                )
            )
        status_data = (
            status_record.get("data") if isinstance(status_record.get("data"), dict) else {}
        )
        last_gen = (
            status_data.get("lastGeneration")
            if isinstance(status_data.get("lastGeneration"), dict)
            else {}
        )
        gen_status = status_data.get("generationStatus")
        last_result = last_gen.get("result")
        if gen_status == "failure" or last_result == "failure":
            gen_msg = str(last_gen.get("message") or "")
            raise RuntimeError(
                tr(
                    f"STM32CubeMX generation failed: {gen_msg}",
                    f"STM32CubeMX 生成失败：{gen_msg}",
                )
                if gen_msg
                else tr(
                    "STM32CubeMX reported generationStatus=failure",
                    "STM32CubeMX 返回 generationStatus=failure",
                )
            )
        expected_gen = next(
            (
                _expected_command_prefix(c)
                for c in commands
                if c.startswith(("project generate", "generate code"))
            ),
            None,
        )
        last_cmd = last_gen.get("command")
        if (
            gen_status not in ("success", "warning")
            or last_result not in ("success", "warning")
            or (
                expected_gen is not None and not _command_matches(str(last_cmd or ""), expected_gen)
            )
        ):
            raise RuntimeError(
                tr(
                    "STM32CubeMX status did not confirm generation success "
                    f"(generationStatus={gen_status!r}, lastGeneration={last_gen!r})",
                    "STM32CubeMX 的 status 未确认生成成功"
                    f"（generationStatus={gen_status!r}, lastGeneration={last_gen!r}）",
                )
            )


def generate_cubemx_project(
    project_dir: str,
    ioc_file: str = "",
    cubemx_cmd: str = "",
    java_cmd: str = "",
    launch_mode: str = "auto",
    generate_code_dir: str = "",
    expect_paths: Sequence[str] | None = None,
    log_dir: str = "",
    script_path: str = "",
    keep_script: bool = False,
    silent: bool = False,
    firmware: str | None = None,
    download: bool = False,
    timeout: int = 1200,
) -> CubeMXRunResult:
    """以 `-sj`（`--script-json`）模式运行 STM32CubeMX 生成工程，校验 JSON 状态并检查输出路径。
    Run STM32CubeMX in `-sj` (`--script-json`) mode to generate a project, verify JSON command
    results and `status`, and check expected output paths.

    Args:
        launch_mode: auto、direct 或 java，含义见 build_cubemx_command。
            auto, direct or java, as described in build_cubemx_command.
        generate_code_dir: 给出时脚本执行 `generate code <目录>`（向目标目录输出 Inc/ 和 Src/），
            相对 expect_paths 也以此目录为基准。
            When given, runs `generate code <dir>` (which emits `Inc/` and `Src/`) and resolves
            relative `expect_paths` against it.
        expect_paths: 生成后必须存在的路径；None 时为默认路径（`project generate` 为 Core/Inc 和
            Drivers 或多核各核 Core/Inc，`generate code` 为 Inc 和 Src 或多核相对 Inc）。
            Paths that must exist after generation; defaults to Core/Inc and Drivers (or each
            core's Core/Inc) for `project generate`, or Inc and Src for `generate code`.
        script_path, keep_script: 脚本位置，见 _prepare_script_path；默认用运行后删除的临时文件。
            Where the script goes, see _prepare_script_path; deleted after the run by default.
        silent: 为兼容保留（`-sj` 模式始终为机器可读 JSON 输出，不再传 `-s`）。
            Kept for compatibility (`-sj` mode is used and `-s` is not passed).
        firmware: 为兼容旧调用方保留，无副作用。
            Kept for caller compatibility with no side effect.
        download: 为 True 时在生成前调用 `swmgr install <pkg> accept` 并接受许可协议；为 False 时
            使用 `project generate noFirmwareDownload`，缺包直接失败。
            When True, installs the firmware package via `swmgr` before generating; when False,
            uses `project generate noFirmwareDownload` to fail fast on missing packages.
        timeout: CubeMX 运行的时限（秒），超时后结束整个进程树。
            Time limit in seconds; terminates the whole process tree on expiry.

    Raises:
        FileNotFoundError: 找不到工程目录、.ioc 文件、STM32CubeMX 或 Java。
            The project directory, `.ioc` file, STM32CubeMX, or Java was not found.
        ValueError: 目录中有多个 .ioc，或 launch_mode / java 参数无效。
            Multiple `.ioc` files exist without `--ioc`, or launch options are invalid.
        TimeoutError: CubeMX 在 timeout 秒内没有结束。
            STM32CubeMX exceeded timeout.
        RuntimeError: CubeMX 退出码非零、JSON 命令失败、`status` 报错或期望输出路径缺失。
            Non-zero exit code, failed JSON command/status, or missing expected output paths.
    """
    if firmware is not None:
        LOGGER.warning(
            tr(
                "--firmware is kept for compatibility only and has no effect in -sj mode",
                "--firmware 仅为兼容保留；-sj 模式下不再拦截旧版工程迁移弹窗",
            )
        )
    project_dir = os.path.abspath(project_dir)
    if not os.path.isdir(project_dir):
        raise FileNotFoundError(
            tr(f"Project directory not found: {project_dir}", f"找不到工程目录：{project_dir}")
        )

    ioc_path = os.path.abspath(ioc_file) if ioc_file else find_ioc_file(project_dir)
    if not ioc_path:
        project_name = _friendly_path_name(project_dir)
        raise FileNotFoundError(
            tr(
                f"No .ioc file found in {project_name}",
                f"{project_name} 中没有 .ioc 文件",
            )
        )
    if not os.path.isfile(ioc_path):
        raise FileNotFoundError(
            tr(f".ioc file not found: {ioc_path}", f"找不到 .ioc 文件：{ioc_path}")
        )

    resolved_cubemx_cmd = resolve_cubemx_command(cubemx_cmd)
    actual_script_path, should_cleanup_script = _prepare_script_path(
        project_dir, script_path, keep_script
    )
    try:
        command = build_cubemx_command(
            resolved_cubemx_cmd,
            actual_script_path,
            launch_mode=launch_mode,
            java_cmd=java_cmd,
            silent=silent,
        )
        script_text = build_cubemx_script(ioc_path, generate_code_dir, download=download)
        _write_text_file(actual_script_path, script_text)

        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
            _write_text_file(os.path.join(log_dir, "cubemx_generate.txt"), script_text)
        command_line = _shell_join(command)
        LOGGER.info(
            tr(f"Running CubeMX command: {command_line}", f"运行 CubeMX 命令：{command_line}")
        )

        stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        license_prompt_error: list[RuntimeError] = []

        def handle_license_prompt(payload: dict, child_stdin) -> None:
            """处理 CubeMX swmgr 发出的交互式许可确认事件；非交互环境下拒绝并迅速退出。
            Handle CubeMX swmgr interactive license_prompt events; refuse cleanly in
            non-interactive environments so the process exits instead of timing out.
            """
            product = str(payload.get("product") or "STM32Cube firmware")
            license_file = str(payload.get("licenseFile") or "")
            message = str(payload.get("message") or "")
            if sys.stdin is not None and sys.stdin.isatty():
                prompt_text = tr(
                    f"\n{message or f'License acceptance required for {product}.'}"
                    + (f"\nLicense file: {license_file}" if license_file else "")
                    + "\nType yes to accept or no to refuse: ",
                    f"\n{message or f'需要确认 {product} 的许可协议。'}"
                    + (f"\n许可文件：{license_file}" if license_file else "")
                    + "\n输入 yes 接受或 no 拒绝：",
                )
                try:
                    answer = input(prompt_text).strip() or "no"
                except EOFError:
                    answer = "no"
                if child_stdin is not None:
                    with contextlib.suppress(OSError, ValueError):
                        child_stdin.write(answer + "\n")
                        child_stdin.flush()
                if answer.lower() != "yes":
                    license_prompt_error.append(
                        RuntimeError(
                            tr(
                                f"Firmware license rejected for {product} ({license_file})",
                                f"用户拒绝了 {product} 的固件许可协议（{license_file}）",
                            )
                        )
                    )
                return

            loc_hint = f" ({license_file})" if license_file else ""
            license_prompt_error.append(
                RuntimeError(
                    tr(
                        f"STM32CubeMX requires interactive license acceptance for {product}"
                        f"{loc_hint}; run `--download` in an interactive terminal or install it "
                        "in STM32CubeMX GUI",
                        f"STM32CubeMX 安装 {product}{loc_hint} 需要用户交互确认许可协议；"
                        "请在交互式终端中运行 `--download`，或在 STM32CubeMX 界面中先安装该固件包",
                    )
                )
            )
            if child_stdin is not None:
                with contextlib.suppress(OSError, ValueError):
                    child_stdin.write("no\n")
                    child_stdin.flush()
                    child_stdin.close()

        with contextlib.ExitStack() as logs:
            stdout_handle = None
            stderr_handle = None
            if log_dir:
                stdout_handle = logs.enter_context(
                    open(
                        os.path.join(log_dir, "cubemx_stdout.log"),
                        "w",
                        encoding="utf-8",
                        newline="\n",
                    )
                )
                stderr_handle = logs.enter_context(
                    open(
                        os.path.join(log_dir, "cubemx_stderr.log"),
                        "w",
                        encoding="utf-8",
                        newline="\n",
                    )
                )
                _write_text_file(
                    os.path.join(log_dir, "cubemx_command.txt"), _shell_join(command) + "\n"
                )

            def consume_stream(stream, sink: list[str], handle, child_stdin=None) -> None:
                """逐行读取子进程的输出流存入 sink，并在 stdout 遇到许可提示事件时即时响应。
                Read a child process stream line by line into sink, handling interactive
                license_prompt JSON events on stdout as they arrive.
                """
                try:
                    for line in iter(stream.readline, ""):
                        sink.append(line)
                        if handle is not None:
                            handle.write(line)
                            handle.flush()
                        if child_stdin is not None and line.lstrip().startswith("{"):
                            try:
                                parsed = json.loads(line)
                            except json.JSONDecodeError:
                                parsed = None
                            if isinstance(parsed, dict) and parsed.get("event") == "license_prompt":
                                handle_license_prompt(parsed, child_stdin)
                finally:
                    stream.close()

            popen_kwargs = {}
            if os.name != "nt":
                popen_kwargs["start_new_session"] = True
            env = os.environ.copy()
            if not env.get("LIBXR_PYTHON"):
                env["LIBXR_PYTHON"] = sys.executable

            process = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                command,
                cwd=project_dir,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                bufsize=1,
                shell=False,
                **popen_kwargs,
            )

            stdout_thread = threading.Thread(
                target=consume_stream,
                args=(process.stdout, stdout_lines, stdout_handle, process.stdin),
                daemon=True,
            )
            stderr_thread = threading.Thread(
                target=consume_stream,
                args=(process.stderr, stderr_lines, stderr_handle),
                daemon=True,
            )
            stdout_thread.start()
            stderr_thread.start()

            timeout_error: TimeoutError | None = None
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(process)
                returncode = process.wait(timeout=5)
                timeout_error = TimeoutError(
                    tr(
                        f"STM32CubeMX timed out after {timeout} seconds",
                        f"STM32CubeMX 运行超过 {timeout} 秒，已超时",
                    )
                )
            finally:
                if process.stdin is not None:
                    with contextlib.suppress(OSError, ValueError):
                        process.stdin.close()

            stdout_thread.join(timeout=2.0)
            stderr_thread.join(timeout=2.0)

            stdout_text = "".join(stdout_lines)
            stderr_text = "".join(stderr_lines)

        result = CubeMXRunResult(
            command=command,
            script_path=actual_script_path,
            stdout=stdout_text,
            stderr=stderr_text,
            returncode=returncode,
            log_dir=os.path.abspath(log_dir) if log_dir else "",
        )
    finally:
        if should_cleanup_script:
            with contextlib.suppress(OSError):
                os.remove(actual_script_path)

    if timeout_error is not None:
        raise timeout_error

    if license_prompt_error:
        raise license_prompt_error[0]

    if returncode != 0:
        stdout_tail = _tail_text(stdout_text)
        stderr_tail = _tail_text(stderr_text)
        raise RuntimeError(
            tr(
                "STM32CubeMX generation failed with exit code "
                f"{returncode}\nSTDOUT tail:\n{stdout_tail}\nSTDERR tail:\n{stderr_tail}",
                f"STM32CubeMX 生成失败，退出码 {returncode}\n"
                f"标准输出末尾：\n{stdout_tail}\n标准错误末尾：\n{stderr_tail}",
            )
        )

    _check_script_json_results(script_text, stdout_text)

    effective_expect_paths = (
        _default_expect_paths(ioc_path, generate_code_dir=generate_code_dir)
        if expect_paths is None
        else expect_paths
    )
    expect_base_dir = os.path.abspath(generate_code_dir) if generate_code_dir else project_dir
    missing_paths = [
        path
        for path in _normalize_expect_paths(expect_base_dir, effective_expect_paths)
        if not os.path.exists(path)
    ]
    if missing_paths:
        raise RuntimeError(
            tr(
                "STM32CubeMX finished but expected paths are still missing: ",
                "STM32CubeMX 已结束，但仍缺少期望的路径：",
            )
            + ", ".join(missing_paths)
        )

    LOGGER.info(tr("STM32CubeMX generation finished successfully.", "STM32CubeMX 生成完成。"))
    return result


if __name__ == "__main__":
    from libxr.legacy import run

    raise SystemExit(run("xr_cubemx_generate"))
