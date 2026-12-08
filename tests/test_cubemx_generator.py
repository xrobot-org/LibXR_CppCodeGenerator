"""libxr stm32 cubemx-gen（libxr.cubemx_generator）：命令行组装、脚本构建，以及用假 STM32CubeMX
运行 -sj（--script-json）测试（成功、命令 JSON 失败、缺包与 status 失败、--generate-code-dir
路径检查、缺少输出、非零退出码、超时）。
libxr stm32 cubemx-gen (libxr.cubemx_generator): command/script building and -sj
(--script-json) runs with a fake STM32CubeMX in Python (success, JSON command failure,
missing firmware package / status failure, --generate-code-dir expectation base, missing output,
non-zero exit code, timeout).
"""

import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fixtures import MULTICORE_IOC, MULTICORE_MXPROJECT, TestCase

from libxr.cubemx_generator import (
    DEFAULT_EXPECT_PATHS,
    _default_expect_paths,
    _ioc_firmware_package,
    build_cubemx_command,
    build_cubemx_script,
    generate_cubemx_project,
)

# 假 CubeMX 按真实的 `-sj` 输出每条脚本命令及对应的 JSON 对象（exit 打印 Bye bye）：
# ok（默认）对 project generate 生成 Core/Inc 和 Drivers，对 generate code <dir> 生成目标
# 目录下的 Inc 和 Src（若 .ioc 含多核 Mcu.Context 则按 CM7/CM4 等子目录输出）；
# missing-fw 以退出码 0 模拟 project generate noFirmwareDownload 返回 FIRMWARE_PACKAGE_UNAVAILABLE；
# status-failure 模拟 commands 全 success 但 status.generationStatus == "failure"；
# warning 模拟生成命令返回 "result": "warning" 且 lastGeneration.command 带子参数；
# no-json 模拟旧版 CubeMX 仅输出普通文本而无 JSON 记录；
# license-prompt 模拟 swmgr install 弹出许可确认事件后从 stdin 读取 yes/no；
# empty-status 模拟 status 返回空 data={}；
# incomplete 模拟遗漏末尾 status JSON 输出；
# duplicate-skip-status 模拟重复输出 config load 且省略 status，使 JSON 总数仍等于命令数；
# fail 以 23 退出；no-output 不建输出目录；timeout 启动持续写心跳文件的子进程并等待。
FAKE_CUBEMX = r"""
import json
import os
import subprocess
import sys
import time


def main() -> int:
    if "-sj" not in sys.argv:
        print("missing -sj", file=sys.stderr)
        return 2

    script_path = sys.argv[sys.argv.index("-sj") + 1]
    with open(script_path, "r", encoding="utf-8") as script_file:
        script_text = script_file.read()

    mode = os.environ.get("FAKE_CUBEMX_MODE", "ok")
    if mode == "fail":
        print("fake CubeMX failure", file=sys.stderr)
        return 23
    if mode == "no-json":
        print("STM32CubeMX legacy output without -sj JSON records")
        return 0

    if mode == "timeout":
        heartbeat_file = os.environ["FAKE_CUBEMX_HEARTBEAT_FILE"]
        child_code = (
            "import pathlib, sys, time\n"
            "heartbeat = pathlib.Path(sys.argv[1])\n"
            "while True:\n"
            "    heartbeat.write_text(str(time.time()), encoding='utf-8')\n"
            "    time.sleep(0.1)\n"
        )
        subprocess.Popen([sys.executable, "-c", child_code, heartbeat_file])
        for _ in range(50):
            if os.path.exists(heartbeat_file):
                break
            time.sleep(0.02)
        time.sleep(30)
        return 0

    lines = [line.strip() for line in script_text.splitlines() if line.strip()]
    out_dir = os.getcwd()
    gen_cmd = "project generate"
    ioc_path = ""
    for line in lines:
        if line.startswith("config load "):
            ioc_path = line[len("config load ") :].strip().strip('"')
        elif line.startswith("generate code "):
            out_dir = line[len("generate code ") :].strip().strip('"')
            gen_cmd = "generate code"
        elif line.startswith("project generate"):
            out_dir = os.getcwd()
            gen_cmd = "project generate"

    multicore_dirs = []
    if ioc_path and os.path.isfile(ioc_path):
        with open(ioc_path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                s = raw.strip()
                if s.startswith("Mcu.Context") and "=" in s and not s.startswith("Mcu.ContextNb"):
                    ctx = s.split("=", 1)[1].strip().upper().replace("+", "PLUS")
                    if ctx.startswith("CORTEXM"):
                        multicore_dirs.append("CM" + ctx[len("CORTEXM") :])

    for line in lines:
        print(line)
        if line == "exit":
            print("Bye bye")
            continue
        if line.startswith("project generate"):
            cmd = "project generate"
        elif line.startswith("generate code"):
            cmd = "generate code"
        elif line.startswith("config load"):
            cmd = line
        elif line.startswith("swmgr "):
            cmd = line.split()[0] + " " + line.split()[1]
        else:
            cmd = line

        if mode in ("incomplete", "duplicate-skip-status") and cmd == "status":
            continue

        if cmd == "status":
            if mode == "empty-status":
                payload = {"command": "status", "result": "success", "data": {}, "error": None}
            else:
                gen_status = (
                    "failure"
                    if mode in ("missing-fw", "status-failure")
                    else ("warning" if mode == "warning" else "success")
                )
                last_gen_cmd = (
                    f"{gen_cmd} noFirmwareDownload"
                    if mode == "warning" and gen_cmd == "project generate"
                    else gen_cmd
                )
                payload = {
                    "command": "status",
                    "result": "success",
                    "data": {
                        "version": "6.19.0",
                        "modelLoaded": True,
                        "generationStatus": gen_status,
                        "lastGeneration": {
                            "command": last_gen_cmd,
                            "result": gen_status,
                            "message": (
                                "status reported failure" if gen_status == "failure" else "ok"
                            ),
                        },
                    },
                    "error": None,
                }
        elif cmd == "swmgr install" and mode == "license-prompt":
            print(
                json.dumps(
                    {
                        "event": "license_prompt",
                        "ok": True,
                        "message": "Licence acceptance required for CubeFw F1 1.8.0.",
                        "product": "CubeFw F1 1.8.0",
                        "licenseFile": "/tmp/License.md",
                    }
                ),
                flush=True,
            )
            answer = sys.stdin.readline().strip().lower()
            if answer != "yes":
                print(
                    json.dumps(
                        {
                            "command": "swmgr install",
                            "result": "failure",
                            "data": {},
                            "error": {"code": "LICENSE_REFUSED", "message": "License refused"},
                        }
                    ),
                    flush=True,
                )
                return 1
            payload = {"command": cmd, "result": "success", "data": {}, "error": None}
        elif cmd == "project generate" and mode == "missing-fw":
            payload = {
                "command": cmd,
                "result": "failure",
                "data": {
                    "option": "noFirmwareDownload",
                    "suggestedCommand": "swmgr install stm32cube_f1_1.8.6 accept",
                },
                "error": {
                    "code": "FIRMWARE_PACKAGE_UNAVAILABLE",
                    "message": "Firmware package STM32Cube FW_F1 V1.8.6 is unavailable.",
                },
            }
        elif cmd == "project generate" and mode == "warning":
            payload = {
                "command": cmd,
                "result": "warning",
                "data": {"warnings": "SysTick used as FreeRTOS timebase"},
                "error": None,
            }
        else:
            payload = {"command": cmd, "result": "success", "data": {}, "error": None}
        print(json.dumps(payload))
        if mode == "duplicate-skip-status" and line.startswith("config load"):
            print(json.dumps(payload))

    if mode in (
        "ok",
        "warning",
        "license-prompt",
        "incomplete",
        "duplicate-skip-status",
        "empty-status",
    ):
        if gen_cmd == "generate code":
            if len(multicore_dirs) >= 2:
                for core in multicore_dirs:
                    os.makedirs(os.path.join(out_dir, core, "Inc"), exist_ok=True)
                    os.makedirs(os.path.join(out_dir, core, "Src"), exist_ok=True)
            else:
                os.makedirs(os.path.join(out_dir, "Inc"), exist_ok=True)
                os.makedirs(os.path.join(out_dir, "Src"), exist_ok=True)
        else:
            os.makedirs(os.path.join(out_dir, "Core", "Inc"), exist_ok=True)
            os.makedirs(os.path.join(out_dir, "Drivers"), exist_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


class CubeMXTestCase(TestCase):
    """临时目录中的假 CubeMX 和一个只有 demo.ioc 的工程。
    A fake CubeMX in a temporary directory, and a project holding only demo.ioc.
    """

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.fake = self.tmp / "fake_cubemx.py"
        with self.fake.open("w", encoding="utf-8", newline="\n") as fake:
            fake.write(f"#!{sys.executable}\n" + textwrap.dedent(FAKE_CUBEMX).lstrip())
        if os.name != "nt":
            self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)
        self.project = self.tmp / "project"
        self.project.mkdir()
        (self.project / "demo.ioc").write_text(
            "ProjectManager.ProjectName=demo\nProjectManager.FirmwarePackage=STM32Cube FW_F1 V1.8.6\n",
            encoding="utf-8",
        )

    def generate(self, mode="ok", **options):
        """以 FAKE_CUBEMX_MODE=mode 用假 CubeMX 生成工程。
        Generate the project with the fake CubeMX under FAKE_CUBEMX_MODE=mode.
        """
        options.setdefault("cubemx_cmd", str(self.fake))
        options.setdefault("launch_mode", "direct")
        options.setdefault("timeout", 5)
        with mock.patch.dict(os.environ, FAKE_CUBEMX_MODE=mode):
            return generate_cubemx_project(project_dir=str(self.project), **options)


class CommandLine(CubeMXTestCase):
    """启动 CubeMX 的命令行与脚本生成。
    The command line and script built for STM32CubeMX.
    """

    def test_launch_modes_use_sj_and_ignore_silent_flag(self):
        script = str(self.tmp / "cubemx script.txt")
        exe = str(self.tmp / "STM32CubeMX.exe")
        jar = str(self.tmp / "STM32CubeMX.jar")
        Path(exe).write_text("", encoding="utf-8")
        Path(jar).write_text("", encoding="utf-8")
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual(
                build_cubemx_command(exe, script, launch_mode="auto"), [exe, "-sj", script]
            )
        self.assertEqual(
            logs.output,
            [
                "WARNING:libxr.cubemx_generator:STM32CubeMX.exe starts CubeMX and returns at "
                "once, so the generation is not awaited; use --launch-mode auto"
            ],
        )
        java = build_cubemx_command(jar, script, launch_mode="auto", java_cmd=sys.executable)
        index = java.index("-jar")
        self.assertEqual(java[index + 1 : index + 4], [jar, "-sj", script])
        self.assertEqual(
            build_cubemx_command(str(self.fake), script, launch_mode="direct", silent=True),
            [sys.executable, str(self.fake), "-sj", script],
        )
        with self.assertRaisesMessage(
            ValueError,
            "Java launch mode requires an STM32CubeMX .jar path, or an installation with its "
            "jre folder and STM32CubeMX.jar (or a jar embedded in the executable).",
        ):
            build_cubemx_command(exe, script, launch_mode="java", java_cmd=sys.executable)

    def test_an_installation_is_started_through_its_own_java_without_access_bridge(self):
        install = self.tmp / "STM32CubeMX"
        java = install / "jre" / "bin" / ("java.exe" if os.name == "nt" else "java")
        java.parent.mkdir(parents=True)
        java.write_text("", encoding="utf-8")
        exe = install / "STM32CubeMX.exe"
        exe.write_text("", encoding="utf-8")
        (install / "STM32CubeMX.jar").write_text("", encoding="utf-8")
        (install / "STM32CubeMX.l4j.ini").write_text(
            "-Dfile.encoding=UTF8\n--add-opens java.desktop/java.awt=ALL-UNNAMED\n",
            encoding="utf-8",
        )
        command = build_cubemx_command(str(exe), "script.txt")
        self.assertEqual(command[0], str(java))
        jvm = command[command.index("-Dfile.encoding=UTF8") : command.index("-jar")]
        self.assertEqual(
            jvm, ["-Dfile.encoding=UTF8", "--add-opens", "java.desktop/java.awt=ALL-UNNAMED"]
        )
        self.assertEqual(
            command[command.index("-jar") :],
            ["-jar", str(install / "STM32CubeMX.jar"), "-sj", "script.txt"],
        )

        # CubeMX 6.18+ 将 jar 嵌在可执行文件中；无单独 jar 也无需 Access Bridge。
        (install / "STM32CubeMX.jar").unlink()
        with zipfile.ZipFile(exe, "w") as archive:
            archive.writestr("META-INF/MANIFEST.MF", "Main-Class: Demo\n")
        command = build_cubemx_command(str(exe), "script.txt")
        self.assertEqual(command[0], str(java))
        self.assertEqual(command[command.index("-jar") :], ["-jar", str(exe), "-sj", "script.txt"])

    def test_script_generation_handles_firmware_download_and_generate_code_dir(self):
        ioc = str(self.project / "demo.ioc")
        self.assertEqual(_ioc_firmware_package(ioc), "stm32cube_f1_1.8.6")

        default_script = build_cubemx_script(ioc)
        self.assertEqual(
            default_script.splitlines(),
            [
                f"config load {(self.project / 'demo.ioc').as_posix()}",
                "project generate noFirmwareDownload",
                "status",
                "exit",
            ],
        )

        dl_script = build_cubemx_script(ioc, download=True)
        self.assertEqual(
            dl_script.splitlines(),
            [
                "swmgr wait",
                "swmgr install stm32cube_f1_1.8.6 accept",
                f"config load {(self.project / 'demo.ioc').as_posix()}",
                "project generate noFirmwareDownload",
                "status",
                "exit",
            ],
        )

        out_dir = self.tmp / "out dir"
        dir_script = build_cubemx_script(ioc, generate_code_dir=str(out_dir))
        self.assertEqual(
            dir_script.splitlines(),
            [
                f"config load {(self.project / 'demo.ioc').as_posix()}",
                f'generate code "{out_dir.as_posix()}"',
                "status",
                "exit",
            ],
        )

        (self.project / "custom.ioc").write_text(
            "ProjectManager.FirmwarePackage=STM32Cube FW_H7RS V1.1.0\n", encoding="utf-8"
        )
        self.assertEqual(
            _ioc_firmware_package(str(self.project / "custom.ioc")), "stm32cube_h7rs_1.1.0"
        )
        (self.project / "rc.ioc").write_text(
            "ProjectManager.FirmwarePackage=STM32Cube FW_F4 V1.28.0RC1\n", encoding="utf-8"
        )
        self.assertEqual(
            _ioc_firmware_package(str(self.project / "rc.ioc")), "stm32cube_f4_1.28.0rc1"
        )
        (self.project / "nopkg.ioc").write_text("ProjectManager.ProjectName=x\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            build_cubemx_script(str(self.project / "nopkg.ioc"), download=True)

    def test_several_ioc_files_need_an_explicit_one(self):
        (self.project / "other.ioc").write_text("", encoding="utf-8")
        with self.assertRaisesMessage(
            ValueError,
            f"{self.project} holds several .ioc files (demo.ioc, other.ioc); pass --ioc",
        ):
            self.generate()
        self.assertEqual(self.generate(ioc_file=str(self.project / "demo.ioc")).returncode, 0)

    def test_a_command_that_cannot_be_built_leaves_no_script(self):
        exe = self.tmp / "STM32CubeMX.exe"
        exe.write_text("", encoding="utf-8")
        with self.assertRaisesMessage(
            ValueError,
            "Java launch mode requires an STM32CubeMX .jar path, or an installation with its "
            "jre folder and STM32CubeMX.jar (or a jar embedded in the executable).",
        ):
            self.generate(cubemx_cmd=str(exe), launch_mode="java", java_cmd=sys.executable)
        self.assertEqual([p.name for p in self.project.iterdir()], ["demo.ioc"])

        missing_ioc = str(self.tmp / "absent.ioc")
        with self.assertRaisesMessage(FileNotFoundError, f".ioc file not found: {missing_ioc}"):
            self.generate(ioc_file=missing_ioc, cubemx_cmd=str(self.tmp / "absent_cubemx.exe"))

    def test_a_missing_cubemx_is_named(self):
        absent = str(self.tmp / "absent" / "STM32CubeMX.exe")
        with self.assertRaisesMessage(
            FileNotFoundError, f"{absent} does not exist and is not a command on PATH"
        ):
            self.generate(cubemx_cmd=absent)


class DefaultExpectPaths(TestCase):
    """默认的生成结果检查路径：多核工程按每个核子工程的 Core/Inc 检查，单核按根目录。
    The default paths generation must produce: every core's Core/Inc for a multicore
    project, and the root paths for a single-core one.
    """

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name)

    def write_multicore(self):
        """写一个能解析出 CM7/CM4 子工程的多核 .ioc 和 .mxproject，返回 .ioc 路径。
        Write a multicore .ioc and .mxproject that resolve the CM7/CM4 subprojects and
        return the .ioc path.
        """
        (self.project / "demo.ioc").write_text(MULTICORE_IOC, encoding="utf-8")
        (self.project / ".mxproject").write_text(MULTICORE_MXPROJECT, encoding="utf-8")
        for core in ("CM7", "CM4"):
            (self.project / core / "Core" / "Inc").mkdir(parents=True)
        return str(self.project / "demo.ioc")

    def test_a_multicore_project_expects_every_cores_core_inc(self):
        ioc = self.write_multicore()
        expected = [
            os.path.join(os.path.realpath(self.project / core), "Core", "Inc")
            for core in ("CM7", "CM4")
        ]
        self.assertEqual(_default_expect_paths(ioc), expected)
        self.assertEqual(
            _default_expect_paths(ioc, generate_code_dir=str(self.project / "out")),
            [os.path.join(core, "Inc") for core in ("CM7", "CM4")],
        )

    def test_a_single_core_project_expects_the_root_paths(self):
        (self.project / "demo.ioc").write_text("Mcu.Name=STM32F103\n", encoding="utf-8")
        self.assertEqual(
            _default_expect_paths(str(self.project / "demo.ioc")), DEFAULT_EXPECT_PATHS
        )

    def test_an_unreadable_layout_falls_back_to_the_root_paths(self):
        (self.project / "demo.ioc").write_text(MULTICORE_IOC, encoding="utf-8")
        self.assertEqual(
            _default_expect_paths(str(self.project / "demo.ioc")), DEFAULT_EXPECT_PATHS
        )


class Generation(CubeMXTestCase):
    """运行 CubeMX 并检查 -sj JSON 结果、status 与输出路径。
    Running CubeMX and checking -sj JSON results, status, and output paths.
    """

    def test_a_successful_generation_is_logged_and_removes_its_script(self):
        logs = self.tmp / "logs"
        result = self.generate(log_dir=str(logs))
        self.assertEqual(result.returncode, 0)
        self.assertFalse(Path(result.script_path).exists())
        script = (logs / "cubemx_generate.txt").read_text(encoding="utf-8")
        self.assertIn("config load", script)
        self.assertIn("project generate noFirmwareDownload", script)
        self.assertIn("status", script)
        self.assertIn(str(self.fake), (logs / "cubemx_command.txt").read_text(encoding="utf-8"))
        self.assertTrue((self.project / "Core" / "Inc").is_dir())
        self.assertTrue((self.project / "Drivers").is_dir())

    def test_download_mode_installs_firmware_and_runs_generate(self):
        logs = self.tmp / "logs"
        result = self.generate(log_dir=str(logs), download=True)
        self.assertEqual(result.returncode, 0)
        script = (logs / "cubemx_generate.txt").read_text(encoding="utf-8")
        self.assertIn("swmgr wait", script)
        self.assertIn("swmgr install stm32cube_f1_1.8.6 accept", script)
        self.assertIn("\nproject generate noFirmwareDownload\n", script)

    def test_warning_result_and_firmware_compat_warning_and_legacy_version_hint(self):
        with self.assertLogs(level="WARNING") as logs:
            result = self.generate("warning", firmware="keep")
        self.assertEqual(result.returncode, 0)
        self.assertTrue(
            any("SysTick used as FreeRTOS timebase" in msg for msg in logs.output), logs.output
        )
        self.assertTrue(any("--firmware" in msg for msg in logs.output), logs.output)

        with self.assertRaises(RuntimeError) as ctx:
            self.generate("no-json")
        self.assertIn("6.19.0", str(ctx.exception))

    def test_download_license_prompt_non_interactive_and_interactive(self):
        with mock.patch("sys.stdin") as fake_stdin:
            fake_stdin.isatty.return_value = False
            with self.assertRaises(RuntimeError) as ctx:
                self.generate("license-prompt", download=True, timeout=5)
        self.assertIn("CubeFw F1 1.8.0", str(ctx.exception))
        self.assertIn("/tmp/License.md", str(ctx.exception))

        with (
            mock.patch("sys.stdin") as fake_stdin,
            mock.patch("builtins.input", return_value="yes"),
        ):
            fake_stdin.isatty.return_value = True
            result = self.generate("license-prompt", download=True, timeout=5)
        self.assertEqual(result.returncode, 0)

    def test_generate_code_dir_resolves_relative_expect_paths_in_target_dir(self):
        out_dir = self.tmp / "generated_out"
        out_dir.mkdir()
        result = self.generate(generate_code_dir=str(out_dir))
        self.assertEqual(result.returncode, 0)
        self.assertTrue((out_dir / "Inc").is_dir())
        self.assertTrue((out_dir / "Src").is_dir())
        self.assertFalse((out_dir / "Core").exists())
        self.assertFalse((self.project / "Core").exists())
        self.assertFalse((self.project / "Inc").exists())

    def test_multicore_generate_code_dir_checks_target_dir_not_source_project(self):
        (self.project / "demo.ioc").write_text(MULTICORE_IOC, encoding="utf-8")
        out_dir = self.tmp / "empty_multicore_out"
        out_dir.mkdir()
        # 仅含 .ioc 的首次生成（无 .mxproject 与源 CM7/CM4 目录）同样按 CM7/Inc、CM4/Inc 验收
        expected_missing = ", ".join(
            os.path.abspath(os.path.join(str(out_dir), core, "Inc")) for core in ("CM7", "CM4")
        )
        with self.assertRaisesMessage(
            RuntimeError,
            f"STM32CubeMX finished but expected paths are still missing: {expected_missing}",
        ):
            self.generate("no-output", generate_code_dir=str(out_dir))

        first_out = self.tmp / "fresh_multicore_out"
        first_out.mkdir()
        result = self.generate(generate_code_dir=str(first_out))
        self.assertEqual(result.returncode, 0)
        for core in ("CM7", "CM4"):
            self.assertTrue((first_out / core / "Inc").is_dir())
            self.assertFalse((self.project / core).exists())

        # 源工程的子工程位于嵌套路径（如 legacy/CM7）且带 .mxproject 时，generate code 仍检查 out/CM7/Inc
        nested_proj = self.tmp / "nested_proj"
        nested_proj.mkdir()
        (nested_proj / "demo.ioc").write_text(MULTICORE_IOC, encoding="utf-8")
        (nested_proj / ".mxproject").write_text(
            MULTICORE_MXPROJECT.replace("..\\CM7\\", "..\\legacy\\CM7\\").replace(
                "..\\CM4\\", "..\\legacy\\CM4\\"
            ),
            encoding="utf-8",
        )
        for core in ("CM7", "CM4"):
            (nested_proj / "legacy" / core / "Core" / "Inc").mkdir(parents=True)
        self.assertEqual(
            _default_expect_paths(str(nested_proj / "demo.ioc"), generate_code_dir=str(out_dir)),
            [os.path.join("CM7", "Inc"), os.path.join("CM4", "Inc")],
        )
        nested_out = self.tmp / "nested_out"
        nested_out.mkdir()
        res = generate_cubemx_project(
            project_dir=str(nested_proj),
            cubemx_cmd=str(self.fake),
            launch_mode="direct",
            generate_code_dir=str(nested_out),
            timeout=5,
        )
        self.assertEqual(res.returncode, 0)
        for core in ("CM7", "CM4"):
            self.assertTrue((nested_out / core / "Inc").is_dir())
            self.assertFalse((nested_out / "legacy").exists())

    def test_log_dir_failure_removes_temporary_script(self):
        with self.assertRaises(FileExistsError):
            self.generate(log_dir=str(self.project / "demo.ioc"))
        self.assertEqual([p.name for p in self.project.iterdir()], ["demo.ioc"])

    def test_missing_firmware_json_failure_raises_even_on_zero_exit(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.generate("missing-fw")
        msg = str(ctx.exception)
        self.assertIn("FIRMWARE_PACKAGE_UNAVAILABLE", msg)
        self.assertIn("swmgr install stm32cube_f1_1.8.6 accept", msg)
        self.assertIn("--download", msg)

    def test_status_generation_failure_raises(self):
        with self.assertRaisesMessage(
            RuntimeError, "STM32CubeMX generation failed: status reported failure"
        ):
            self.generate("status-failure")

    def test_incomplete_script_json_output_raises(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.generate("incomplete")
        self.assertIn("STM32CubeMX did not complete all script commands (2/3)", str(ctx.exception))

    def test_duplicate_json_command_with_missing_status_raises(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.generate("duplicate-skip-status")
        self.assertIn(
            "STM32CubeMX JSON command mismatch at step 2: expected 'project generate', got 'config load",
            str(ctx.exception),
        )

    def test_empty_status_data_raises_even_when_outputs_exist(self):
        (self.project / "Core" / "Inc").mkdir(parents=True)
        (self.project / "Drivers").mkdir(parents=True)
        with self.assertRaises(RuntimeError) as ctx:
            self.generate("empty-status")
        self.assertIn("STM32CubeMX status did not confirm generation success", str(ctx.exception))

    def test_missing_expected_paths_fail_the_run(self):
        missing = ", ".join(
            os.path.abspath(os.path.join(str(self.project), p)) for p in ("Core/Inc", "Drivers")
        )
        with self.assertRaisesMessage(
            RuntimeError, f"STM32CubeMX finished but expected paths are still missing: {missing}"
        ):
            self.generate("no-output")

    def test_a_non_zero_exit_reports_the_code_and_output(self):
        with self.assertRaisesMessage(
            RuntimeError,
            "STM32CubeMX generation failed with exit code 23\nSTDOUT tail:\n\n"
            "STDERR tail:\nfake CubeMX failure",
        ):
            self.generate("fail")

    def test_a_timeout_stops_cubemx_and_its_children(self):
        heartbeat = self.tmp / "child.heartbeat"
        with (
            mock.patch.dict(os.environ, FAKE_CUBEMX_HEARTBEAT_FILE=str(heartbeat)),
            self.assertRaisesMessage(TimeoutError, "STM32CubeMX timed out after 3 seconds"),
        ):
            self.generate("timeout", timeout=3)
        # 心跳文件在 0.5 秒内不再变化时，子进程已停止。
        # The child has stopped once the heartbeat file no longer changes within 0.5 seconds.
        deadline = time.time() + 3
        while time.time() < deadline:
            before = heartbeat.read_text(encoding="utf-8")
            time.sleep(0.5)
            if heartbeat.read_text(encoding="utf-8") == before:
                return
        self.fail("the child of the fake CubeMX kept running after the timeout")

    def test_generation_sets_libxr_python_in_child_env_when_unset(self):
        real_popen = subprocess.Popen
        seen_envs = []

        def record_popen(*args, **kwargs):
            seen_envs.append(kwargs.get("env"))
            return real_popen(*args, **kwargs)

        cleaned_env = {k: v for k, v in os.environ.items() if k != "LIBXR_PYTHON"}
        cleaned_env["FAKE_CUBEMX_MODE"] = "ok"
        with (
            mock.patch.dict(os.environ, cleaned_env, clear=True),
            mock.patch("libxr.cubemx_generator.subprocess.Popen", side_effect=record_popen),
        ):
            generate_cubemx_project(
                project_dir=str(self.project),
                cubemx_cmd=str(self.fake),
                launch_mode="direct",
                timeout=5,
            )
        self.assertEqual(len(seen_envs), 1)
        self.assertEqual(seen_envs[0]["LIBXR_PYTHON"], sys.executable)

        with (
            mock.patch.dict(os.environ, {"FAKE_CUBEMX_MODE": "ok", "LIBXR_PYTHON": "/custom/py"}),
            mock.patch("libxr.cubemx_generator.subprocess.Popen", side_effect=record_popen),
        ):
            generate_cubemx_project(
                project_dir=str(self.project),
                cubemx_cmd=str(self.fake),
                launch_mode="direct",
                timeout=5,
            )
        self.assertEqual(len(seen_envs), 2)
        self.assertEqual(seen_envs[1]["LIBXR_PYTHON"], "/custom/py")


if __name__ == "__main__":
    unittest.main()
