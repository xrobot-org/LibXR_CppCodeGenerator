"""STM32CubeMX 生成后步骤（libxr.stm32_cubemx_sync）：生成后脚本的登记、.ioc 摘要和
LibXR.CMake 中的摘要检查，以及 sync 保持 .ioc 只读与失败时的日志。
The STM32CubeMX post-generation step (libxr.stm32_cubemx_sync): registration of the
post-generation script, the .ioc digest and its check in LibXR.CMake, read-only .ioc
handling in sync, and the log of a failed sync.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fixtures import MULTICORE_IOC, MULTICORE_MXPROJECT, GeneratorTestCase, TestCase

from libxr import generator_stm32_cmake as stm32_cmake
from libxr import stm32_cubemx_sync as cubemx_sync

# CubeMX 默认设置下 OTG_FS 的相关行：main() 调用 MX_USB_OTG_FS_PCD_Init（static），NVIC 生成
# OTG_FS_IRQHandler。CubeMX 在 Windows 上写 CRLF。
# The OTG_FS lines with the CubeMX defaults: main() calls MX_USB_OTG_FS_PCD_Init (static) and
# NVIC generates OTG_FS_IRQHandler. CubeMX writes CRLF on Windows.
IOC = (
    "#MicroXplorer Configuration settings - do not modify\r\n"
    "NVIC.OTG_FS_IRQn=true\\:5\\:0\\:false\\:false\\:true\\:true\\:true\\:true\\:true\r\n"
    "NVIC.TIM6_DAC_IRQn=true\\:0\\:0\\:false\\:false\\:true\\:true\\:true\\:true\\:true\r\n"
    "ProjectManager.UAScriptAfterPath=\r\n"
    "ProjectManager.UAScriptBeforePath=\r\n"
    "ProjectManager.functionlistsort=1-SystemClock_Config-RCC-false-HAL-false,"
    "2-MX_GPIO_Init-GPIO-false-HAL-true,3-MX_USB_OTG_FS_PCD_Init-USB_OTG_FS-false-HAL-true\r\n"
)


class IocChanges(TestCase):
    """生成后脚本只登记一次，不覆盖已有脚本，且摘要忽略换行差异。
    The post-generation script is registered once without replacing an existing user script,
    and the digest ignores line endings.
    """

    def test_the_post_generation_script_is_registered_once(self):
        text, other = cubemx_sync.set_after_script(IOC, cubemx_sync.HOOK_CMD)
        self.assertIsNone(other)
        self.assertIn("ProjectManager.UAScriptAfterPath=cmake/libxr_after_cubemx.cmd\r\n", text)
        self.assertEqual(cubemx_sync.set_after_script(text, cubemx_sync.HOOK_CMD), (text, None))

    def test_a_script_of_the_user_is_kept(self):
        mine = IOC.replace("UAScriptAfterPath=", "UAScriptAfterPath=tools/mine.cmd")
        self.assertEqual(
            cubemx_sync.set_after_script(mine, cubemx_sync.HOOK_CMD), (mine, "tools/mine.cmd")
        )

    def test_a_missing_key_is_inserted_in_key_order(self):
        text = IOC.replace("ProjectManager.UAScriptAfterPath=\r\n", "")
        text, _ = cubemx_sync.set_after_script(text, cubemx_sync.HOOK_CMD)
        self.assertIn(
            "ProjectManager.UAScriptAfterPath=cmake/libxr_after_cubemx.cmd\r\n"
            "ProjectManager.UAScriptBeforePath=\r\n",
            text,
        )

    def test_the_digest_ignores_line_endings(self):
        with tempfile.TemporaryDirectory() as directory:
            crlf = Path(directory, "crlf.ioc")
            lf = Path(directory, "lf.ioc")
            crlf.write_bytes(IOC.encode())
            lf.write_bytes(IOC.replace("\r\n", "\n").encode())
            self.assertEqual(cubemx_sync.ioc_digest(crlf), cubemx_sync.ioc_digest(lf))
            self.assertRegex(cubemx_sync.ioc_digest(crlf), "^[0-9a-f]{16}$")


class HookScripts(TestCase):
    """生成后脚本：同一个文件对 cmd 和 sh 都成立。
    The post-generation script: one file valid for both cmd and sh.
    """

    def test_the_first_line_hands_over_to_sh_and_is_a_label_for_cmd(self):
        first = cubemx_sync.HOOK_CMD_TEXT.split("\n")[0]
        # A colon starts a label in cmd; in sh it is the empty command.
        self.assertTrue(first.startswith(":;"))
        # The comment at the end absorbs the carriage return of a CRLF checkout.
        self.assertTrue(first.endswith(" #"))

    def test_sh_quotes_libxr_python_with_spaces(self):
        self.assertIn('command -v "$LIBXR_PYTHON"', cubemx_sync.HOOK_SH_TEXT)
        self.assertIn(
            'exec "$LIBXR_PYTHON" -m libxr stm32 sync --after-cubemx -d .', cubemx_sync.HOOK_SH_TEXT
        )
        self.assertNotIn("for py in ${LIBXR_PYTHON:-}", cubemx_sync.HOOK_SH_TEXT)

    @unittest.skipUnless(shutil.which("sh"), "sh is not available")
    def test_sh_reports_a_missing_libxr_in_the_log(self):
        with tempfile.TemporaryDirectory() as directory:
            os.makedirs(os.path.join(directory, "cmake"))
            bin_dir = os.path.join(directory, "bin")
            os.makedirs(bin_dir)
            for cmd in ("sh", "dirname", "mkdir", "cat", "tr"):
                found = shutil.which(cmd)
                if found:
                    os.symlink(found, os.path.join(bin_dir, cmd))
            for relative, text in (
                (cubemx_sync.HOOK_CMD, cubemx_sync.HOOK_CMD_TEXT),
                (cubemx_sync.HOOK_SH, cubemx_sync.HOOK_SH_TEXT),
            ):
                Path(directory, relative).write_text(text, encoding="utf-8", newline="\n")
            # A PATH without any python: the script must say so instead of failing silently.
            result = subprocess.run(
                ["sh", cubemx_sync.HOOK_CMD],
                cwd=directory,
                capture_output=True,
                text=True,
                env={"PATH": bin_dir, "LIBXR_PYTHON": ""},
            )
            self.assertEqual(result.returncode, 1)
            log = Path(directory, cubemx_sync.SYNC_LOG).read_text(encoding="utf-8")
            self.assertIn("[LibXR] FAILED: no Python with a libxr that has", log)
            self.assertIn("pip install -U libxr", log)
            self.assertIn(log.strip(), result.stdout)

    @unittest.skipUnless(shutil.which("sh"), "sh is not available")
    def test_sh_tolerates_crlf_hook_sh(self):
        with tempfile.TemporaryDirectory() as directory:
            os.makedirs(os.path.join(directory, "cmake"))
            bin_dir = os.path.join(directory, "bin")
            os.makedirs(bin_dir)
            for cmd in ("sh", "dirname", "mkdir", "cat", "tr"):
                found = shutil.which(cmd)
                if found:
                    os.symlink(found, os.path.join(bin_dir, cmd))
            for relative, text in (
                (cubemx_sync.HOOK_CMD, cubemx_sync.HOOK_CMD_TEXT),
                (cubemx_sync.HOOK_SH, cubemx_sync.HOOK_SH_TEXT),
            ):
                Path(directory, relative).write_text(text, encoding="utf-8", newline="\r\n")
            result = subprocess.run(
                ["sh", cubemx_sync.HOOK_CMD],
                cwd=directory,
                capture_output=True,
                text=True,
                env={"PATH": bin_dir, "LIBXR_PYTHON": ""},
            )
            self.assertEqual(result.returncode, 1)
            log = Path(directory, cubemx_sync.SYNC_LOG).read_text(encoding="utf-8")
            self.assertIn("[LibXR] FAILED: no Python with a libxr that has", log)

    def test_hook_scripts_try_libxr_cli_and_quote_cd(self):
        self.assertIn("tr -d '\\r'", cubemx_sync.HOOK_CMD_TEXT)
        self.assertIn("LIBXR_HOOK_DIR=", cubemx_sync.HOOK_CMD_TEXT)
        self.assertIn("LIBXR_CACHED_PYTHON", cubemx_sync.HOOK_CMD_TEXT)
        self.assertIn("call libxr stm32 sync --help >nul 2>&1", cubemx_sync.HOOK_CMD_TEXT)
        self.assertIn("call libxr stm32 sync --after-cubemx -d .", cubemx_sync.HOOK_CMD_TEXT)
        self.assertIn('in "%CD%".', cubemx_sync.HOOK_CMD_TEXT)
        self.assertIn("${LIBXR_HOOK_DIR:-", cubemx_sync.HOOK_SH_TEXT)
        self.assertIn(".libxr/python", cubemx_sync.HOOK_SH_TEXT)
        self.assertIn(
            "if command -v libxr >/dev/null 2>&1 && libxr stm32 sync --help >/dev/null 2>&1; then",
            cubemx_sync.HOOK_SH_TEXT,
        )
        self.assertIn("exec libxr stm32 sync --after-cubemx -d .", cubemx_sync.HOOK_SH_TEXT)

    @unittest.skipUnless(os.name == "nt", "Windows cmd.exe only")
    def test_cmd_calls_bat_libxr_shim_and_continues(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "project"
            shim_dir = Path(directory) / "shim"
            (project / "cmake").mkdir(parents=True)
            shim_dir.mkdir(parents=True)
            (project / cubemx_sync.HOOK_CMD).write_text(
                cubemx_sync.HOOK_CMD_TEXT, encoding="utf-8", newline="\r\n"
            )
            calls_log = project / "shim_calls.log"
            (shim_dir / "libxr.bat").write_text(
                f'@echo off\n>> "{calls_log}" echo %*\nexit /b 0\n',
                encoding="utf-8",
                newline="\r\n",
            )
            system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
            system32 = os.path.join(system_root, "System32")
            result = subprocess.run(
                ["cmd.exe", "/c", str(Path(cubemx_sync.HOOK_CMD))],
                cwd=project,
                capture_output=True,
                text=True,
                env={"PATH": f"{shim_dir};{system32}", "SYSTEMROOT": system_root},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = calls_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                [line.strip() for line in calls],
                ["stm32 sync --help", "stm32 sync --after-cubemx -d ."],
            )

    @unittest.skipUnless(os.name == "nt", "Windows cmd.exe only")
    def test_cmd_uses_cached_python_file(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "cmake").mkdir(parents=True)
            (project / ".libxr").mkdir(parents=True)
            (project / cubemx_sync.HOOK_CMD).write_text(
                cubemx_sync.HOOK_CMD_TEXT, encoding="utf-8", newline="\r\n"
            )
            (project / cubemx_sync.CACHED_PYTHON).write_text(
                sys.executable + "\n", encoding="utf-8", newline="\n"
            )
            src_dir = str(Path(__file__).resolve().parents[1] / "src")
            system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
            system32 = os.path.join(system_root, "System32")
            result = subprocess.run(
                ["cmd.exe", "/c", str(Path(cubemx_sync.HOOK_CMD))],
                cwd=project,
                capture_output=True,
                text=True,
                env={
                    "PATH": system32,
                    "SYSTEMROOT": system_root,
                    "PYTHONPATH": src_dir,
                    "XR_LANG": "en",
                },
            )
            self.assertEqual(result.returncode, 1)
            log = (project / cubemx_sync.SYNC_LOG).read_text(encoding="utf-8")
            self.assertIn("missing Core/ directory", log)
            self.assertNotIn("no Python with a libxr that has", log)

    def test_install_hook_records_cached_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ioc_path = root / "Board.ioc"
            ioc_path.write_text(IOC, encoding="utf-8")
            with self.assertLogs(level="INFO"):
                cubemx_sync.install_hook(str(root), str(ioc_path))
            cached = (root / cubemx_sync.CACHED_PYTHON).read_text(encoding="utf-8")
            self.assertEqual(cached, sys.executable + "\n")

    @unittest.skipUnless(os.name == "nt", "Windows cmd.exe only")
    def test_cmd_reports_missing_libxr_in_path_with_special_chars(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "Board (Rev2) & Test"
            (project / "cmake").mkdir(parents=True)
            (project / cubemx_sync.HOOK_CMD).write_text(
                cubemx_sync.HOOK_CMD_TEXT, encoding="utf-8", newline="\r\n"
            )
            system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
            system32 = os.path.join(system_root, "System32")
            result = subprocess.run(
                ["cmd.exe", "/c", str(Path(cubemx_sync.HOOK_CMD))],
                cwd=project,
                capture_output=True,
                text=True,
                env={"PATH": system32, "SYSTEMROOT": system_root},
            )
            self.assertEqual(result.returncode, 1)
            log = (project / cubemx_sync.SYNC_LOG).read_text(encoding="utf-8")
            self.assertIn("[LibXR] FAILED: no Python with a libxr that has", log)
            self.assertIn(f'"{project}"', log)

    def test_install_hook_makes_both_cmd_and_sh_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ioc_path = root / "Board.ioc"
            ioc_path.write_text(IOC, encoding="utf-8")
            with (
                mock.patch.object(cubemx_sync, "_make_executable") as make_exec,
                self.assertLogs(level="INFO"),
            ):
                cubemx_sync.install_hook(str(root), str(ioc_path))
            self.assertEqual(
                make_exec.call_args_list,
                [
                    mock.call(str(root), cubemx_sync.HOOK_CMD),
                    mock.call(str(root), cubemx_sync.HOOK_SH),
                ],
            )


class GeneratedRecords(GeneratorTestCase):
    """生成器记下 .ioc 摘要。
    The generator records the .ioc digest.
    """

    def test_the_notice_names_the_ioc_digest(self):
        project = self.project()
        project["Ioc"] = "Board.ioc"
        project["IocDigest"] = "0123456789abcdef"
        code = self.generate(project)
        self.assertIn("// Board.ioc digest: 0123456789abcdef\n", code)


@unittest.skipUnless(shutil.which("cmake"), "cmake is not available")
class CMakeDigestCheck(TestCase):
    """LibXR.CMake 的 CubeMX 块：摘要一致时配置通过，不一致时失败并附上生成后步骤的日志。
    The CubeMX block of LibXR.CMake: configuring passes with a matching digest and fails with the
    log of the post-generation step otherwise.
    """

    def configure(self, directory, digest, log=None):
        """在 directory 中写出 Board.ioc、记下 digest 的 app_main.cpp、可选的日志和只含 CubeMX 块的
        CMakeLists.txt，运行 CMake 配置并返回结果。
        Write Board.ioc, an app_main.cpp recording digest, the optional log and a CMakeLists.txt
        with only the CubeMX block into directory, run the CMake configuration and return the
        result.
        """
        Path(directory, "Board.ioc").write_bytes(IOC.encode())
        Path(directory, "User").mkdir(exist_ok=True)
        Path(directory, "User", "app_main.cpp").write_text(
            f"// Board.ioc digest: {digest}\n", encoding="utf-8"
        )
        if log is not None:
            Path(directory, ".libxr").mkdir(exist_ok=True)
            Path(directory, cubemx_sync.SYNC_LOG).write_text(log, encoding="utf-8")
        Path(directory, "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.22)\nproject(t NONE)\n"
            + stm32_cmake.CUBEMX_BLOCK
            + "\n",
            encoding="utf-8",
        )
        return subprocess.run(
            ["cmake", "-S", directory, "-B", os.path.join(directory, "build")],
            capture_output=True,
            text=True,
        )

    def test_a_matching_digest_configures(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "Board.ioc").write_bytes(IOC.encode())
            digest = cubemx_sync.ioc_digest(os.path.join(directory, "Board.ioc"))
            result = self.configure(directory, digest)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_another_digest_fails_with_the_log(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.configure(
                directory, "0000000000000000", log="[ERROR] something; with a semicolon\n"
            )
            self.assertNotEqual(result.returncode, 0)
            # CMake wraps the message; compare the words.
            message = " ".join(result.stderr.split())
            self.assertIn("changed after User/app_main.cpp was generated", message)
            self.assertIn("python -m libxr stm32 sync", message)
            self.assertIn("[ERROR] something; with a semicolon", message)


class FailedSync(TestCase):
    """sync 失败时，日志的最后一行说明怎样手动重试。
    When sync fails, the last line of the log tells how to retry by hand.
    """

    def test_the_log_ends_with_the_command_to_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertLogs(level="ERROR"):
                self.assertEqual(cubemx_sync.sync(directory, after_cubemx=True), 1)
            log = Path(directory, cubemx_sync.SYNC_LOG).read_text(encoding="utf-8")
            self.assertIn("missing Core/ directory", log)
            self.assertIn("python -m libxr stm32 sync", log.strip().splitlines()[-1])

    def test_sync_keeps_ioc_untouched_and_adds_gitignore(self):
        valid_ioc = (
            "#MicroXplorer Configuration settings - do not modify\r\n"
            "Mcu.Family=STM32F4\r\n"
            "Mcu.Name=STM32F407I(E-G)Hx\r\n"
            "Mcu.CPN=STM32F407IGH6\r\n"
            "Mcu.IP0=USB_OTG_FS\r\n"
            "Mcu.IPNb=1\r\n"
            "Mcu.UserName=STM32F407IGH6\r\n"
            "USB_OTG_FS.IPParameters=VirtualMode\r\n"
            "USB_OTG_FS.VirtualMode=Device_Only\r\n"
            "NVIC.OTG_FS_IRQn=true\\:5\\:0\\:false\\:false\\:true\\:true\\:true\\:true\\:true\r\n"
            "ProjectManager.functionlistsort=1-SystemClock_Config-RCC-false-HAL-false,"
            "2-MX_USB_OTG_FS_PCD_Init-USB_OTG_FS-false-HAL-true\r\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Core" / "Src").mkdir(parents=True)
            (root / "User").mkdir()
            (root / "Board.ioc").write_bytes(valid_ioc.encode("utf-8"))
            (root / "CMakeLists.txt").write_text("project(Board)\n", encoding="utf-8")
            (root / ".gitignore").write_text("build/**\n", encoding="utf-8")
            with self.assertLogs(level="INFO"):
                rc = cubemx_sync.sync(str(root), after_cubemx=False)
            self.assertEqual(rc, 0)
            self.assertEqual((root / "Board.ioc").read_bytes(), valid_ioc.encode("utf-8"))
            self.assertTrue((root / "User" / "app_main.cpp").is_file())
            self.assertIn(".libxr/\n", (root / ".gitignore").read_text(encoding="utf-8"))
            self.assertEqual(
                (root / cubemx_sync.CACHED_PYTHON).read_text(encoding="utf-8"),
                sys.executable + "\n",
            )

    def test_sync_rejects_enabled_wkup_without_touching_ioc(self):
        wkup_ioc = (
            "#MicroXplorer Configuration settings - do not modify\r\n"
            "Mcu.Family=STM32F4\r\n"
            "Mcu.Name=STM32F407I(E-G)Hx\r\n"
            "Mcu.CPN=STM32F407IGH6\r\n"
            "Mcu.IP0=USB_OTG_FS\r\n"
            "Mcu.IPNb=1\r\n"
            "Mcu.UserName=STM32F407IGH6\r\n"
            "USB_OTG_FS.IPParameters=VirtualMode\r\n"
            "USB_OTG_FS.VirtualMode=Device_Only\r\n"
            "NVIC.OTG_FS_IRQn=true\\:5\\:0\\:false\\:false\\:true\\:true\\:true\\:true\\:true\r\n"
            "NVIC.OTG_FS_WKUP_IRQn=true\\:5\\:0\\:false\\:false\\:true\\:true\\:true\\:true\\:true\r\n"
            "ProjectManager.functionlistsort=1-SystemClock_Config-RCC-false-HAL-false,"
            "2-MX_USB_OTG_FS_PCD_Init-USB_OTG_FS-false-HAL-true\r\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Core" / "Src").mkdir(parents=True)
            (root / "User").mkdir()
            (root / "Board.ioc").write_bytes(wkup_ioc.encode("utf-8"))
            (root / "CMakeLists.txt").write_text("project(Board)\n", encoding="utf-8")
            with self.assertLogs(level="ERROR"):
                rc = cubemx_sync.sync(str(root), after_cubemx=False)
            self.assertEqual(rc, 1)
            self.assertEqual((root / "Board.ioc").read_bytes(), wkup_ioc.encode("utf-8"))
            log = (root / cubemx_sync.SYNC_LOG).read_text(encoding="utf-8")
            self.assertIn("OTG_FS_WKUP_IRQn must be disabled in STM32CubeMX NVIC", log)


class MulticoreSync(TestCase):
    """多核工程下的 libxr stm32 sync：根目录写日志与 .ioc 只读，逐核生成各自配置与代码。
    libxr stm32 sync on a multicore project: keeps the root .ioc read-only, logs at root,
    and updates every core's configuration, C++ entry source and CMake integration.
    """

    def test_sync_updates_every_core_of_multicore_project(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ioc_bytes = MULTICORE_IOC.encode("utf-8")
            (root / "demo.ioc").write_bytes(ioc_bytes)
            (root / ".mxproject").write_text(MULTICORE_MXPROJECT, encoding="utf-8")
            (root / "Middlewares" / "Third_Party" / "LibXR").mkdir(parents=True)
            for core in ("CM7", "CM4"):
                (root / core / "Core" / "Inc").mkdir(parents=True)
                (root / core / "User").mkdir()
                (root / core / "CMakeLists.txt").write_text(f"project({core})\n", encoding="utf-8")
            with self.assertLogs(level="INFO"):
                rc = cubemx_sync.sync(str(root), after_cubemx=True)
            self.assertEqual(rc, 0)
            self.assertEqual((root / "demo.ioc").read_bytes(), ioc_bytes)
            log = (root / cubemx_sync.SYNC_LOG).read_text(encoding="utf-8")
            self.assertIn("[LibXR] OK", log)
            expected_digest = cubemx_sync.ioc_digest(str(root / "demo.ioc"))
            self.assertIn(
                "huart3", (root / "CM7" / "User" / "app_main.cpp").read_text(encoding="utf-8")
            )
            self.assertNotIn(
                "huart3", (root / "CM4" / "User" / "app_main.cpp").read_text(encoding="utf-8")
            )
            for core in ("CM7", "CM4"):
                self.assertIn(
                    f" digest: {expected_digest}\n",
                    (root / core / "User" / "app_main.cpp").read_text(encoding="utf-8"),
                )
                self.assertIn(
                    "LIBXR_SOURCE_DIR",
                    (root / core / "CMakeLists.txt").read_text(encoding="utf-8"),
                )

    @unittest.skipUnless(shutil.which("cmake"), "cmake is not available")
    def test_multicore_subproject_digest_check_reads_parent_ioc_and_log(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Board.ioc").write_bytes(IOC.encode())
            digest = cubemx_sync.ioc_digest(str(root / "Board.ioc"))
            core = root / "CM7"
            (core / "User").mkdir(parents=True)
            (core / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.22)\nproject(cm7 NONE)\n"
                + stm32_cmake.CUBEMX_BLOCK
                + "\n",
                encoding="utf-8",
            )
            (core / "User" / "app_main.cpp").write_text(
                f"// Board.ioc digest: {digest}\n", encoding="utf-8"
            )
            ok_res = subprocess.run(
                ["cmake", "-S", str(core), "-B", str(core / "build_ok")],
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok_res.returncode, 0, ok_res.stderr)

            (core / "User" / "app_main.cpp").write_text(
                "// Board.ioc digest: 0000000000000000\n", encoding="utf-8"
            )
            (root / ".libxr").mkdir(exist_ok=True)
            (root / cubemx_sync.SYNC_LOG).write_text("[ERROR] root sync log\n", encoding="utf-8")
            fail_res = subprocess.run(
                ["cmake", "-S", str(core), "-B", str(core / "build_fail")],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(fail_res.returncode, 0)
            message = " ".join(fail_res.stderr.split())
            self.assertIn("[ERROR] root sync log", message)
            self.assertIn("changed after User/app_main.cpp was generated", message)


if __name__ == "__main__":
    unittest.main()
