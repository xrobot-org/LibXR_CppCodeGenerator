"""由厂商的引脚数据生成 libxr pins 使用的 src/libxr/pin_data/ 数据文件。
Build the data files in src/libxr/pin_data/ that libxr pins reads, from the vendors' pin data.

数据来源有三个：
There are three sources:

- STM32：ST 公开的 STM32_open_pin_data 仓库（BSD-3-Clause）的 mcu/*.xml。
  STM32: mcu/*.xml of ST's public STM32_open_pin_data repository (BSD-3-Clause).
- MSPM0：TI SysConfig 安装目录下 dist/deviceData/MSPM0*/ 中的器件 JSON（TI 有限许可，只可用于
  TI 器件）；以及 MSPM0 SDK 中 source/ti/boards/.meta/ 的板子定义（每块 LaunchPad 的器件和封装，
  BSD-3-Clause），用于由 .syscfg 中的 --board 得到封装。
  MSPM0: the device JSON in dist/deviceData/MSPM0*/ of a TI SysConfig installation (TI limited
  license, for TI devices only); and the board definitions in source/ti/boards/.meta/ of the MSPM0
  SDK (the device and package of each LaunchPad, BSD-3-Clause), which give the package of a
  .syscfg that names a --board.
- HPM：HPM SDK（BSD-3-Clause）的 hpm_iomux.h 与系列数据手册 PINMUX 表。
  HPM: hpm_iomux.h from HPM SDK (BSD-3-Clause) and the series datasheet PINMUX tables.

用法 / Usage:
    python scripts/build_pin_data.py --st-data <STM32_open_pin_data> --sysconfig <SysConfig> \\
        --mspm0-sdk <mspm0-sdk>
"""

import argparse
import gzip
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from build_pin_data_hpm import build_hpm  # noqa: E402
from build_pin_data_mspm0 import board_license, build_mspm0, read_boards  # noqa: E402
from build_pin_data_stm32 import build_stm32  # noqa: E402

REPOSITORY = Path(__file__).resolve().parents[1]


def git_commit(directory: Path) -> str:
    """directory 这个 Git 仓库的当前提交。
    The current commit of the Git repository in directory.
    """
    return subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def write_gzip_json(path: Path, data: dict) -> None:
    """把 data 写成压缩的 JSON；不写时间戳，同样的数据得到同样的文件。
    Write data as compressed JSON; no timestamp is written, so the same
    data gives the same file.
    """
    # 键保持写入顺序（按型号名排序）：相近的型号相邻，压缩得更小。
    # The keys keep the order written (sorted by part name): similar parts sit together, which
    # compresses better.
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    with open(path, "wb") as file, gzip.GzipFile(fileobj=file, mode="wb", mtime=0) as zipped:
        zipped.write(text.encode("utf-8"))


def main() -> None:
    """解析参数，生成数据文件和许可证文本。
    Parse the arguments and write the data files and the license texts.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--st-data", type=Path, help="STM32_open_pin_data checkout")
    parser.add_argument("--sysconfig", type=Path, help="TI SysConfig installation")
    parser.add_argument("--mspm0-sdk", type=Path, help="TI MSPM0 SDK checkout")
    parser.add_argument("--hpm-sdk", type=Path, help="HPM SDK checkout")
    parser.add_argument("--hpm-datasheet", type=Path, help="HPM series datasheet PDF")
    parser.add_argument("--hpm-series", help="the HPM series the datasheet covers (HPM5300)")
    parser.add_argument(
        "--output", type=Path, default=REPOSITORY / "src" / "libxr" / "pin_data", help="output dir"
    )
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if (args.sysconfig is None) != (args.mspm0_sdk is None):
        parser.error("--sysconfig and --mspm0-sdk go together")
    if (args.hpm_sdk is None) != (args.hpm_datasheet is None):
        parser.error("--hpm-sdk and --hpm-datasheet go together")
    if args.hpm_sdk is not None and not args.hpm_series:
        parser.error("--hpm-series names the series the datasheet covers (HPM5300)")
    if args.st_data is None and args.sysconfig is None and args.hpm_sdk is None:
        parser.error(
            "give --st-data, --sysconfig with --mspm0-sdk, or --hpm-datasheet with --hpm-sdk"
        )
    obsolete_paths: list[Path] = []
    with tempfile.TemporaryDirectory(dir=args.output, prefix=".staging-") as tmp_dir:
        staging = Path(tmp_dir)
        if args.st_data is not None:
            obsolete_paths.extend(args.output.glob("stm32*.json.gz"))
            obsolete_paths.append(args.output / "LICENSE-ST.txt")
            index, shards = build_stm32(args.st_data)
            write_gzip_json(staging / "stm32.json.gz", index)
            for shard, sets in shards.items():
                write_gzip_json(staging / f"stm32-{shard}.json.gz", sets)
            (staging / "LICENSE-ST.txt").write_bytes((args.st_data / "LICENSE").read_bytes())
        if args.sysconfig is not None:
            mspm0_files = (
                "mspm0.json.gz",
                "mspm0_boards.json",
                "LICENSE-TI-BOARDS.txt",
                "LICENSE-TI.txt",
            )
            obsolete_paths.extend(args.output / name for name in mspm0_files)
            write_gzip_json(staging / "mspm0.json.gz", build_mspm0(args.sysconfig))
            boards = {
                "source": {
                    "vendor": "Texas Instruments",
                    "dataset": "MSPM0 SDK source/ti/boards/.meta",
                    "commit": git_commit(args.mspm0_sdk),
                    "license": "BSD-3-Clause",
                },
                "boards": read_boards(args.mspm0_sdk),
            }
            (staging / "mspm0_boards.json").write_text(
                json.dumps(boards, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
            )
            (staging / "LICENSE-TI-BOARDS.txt").write_text(
                board_license(args.mspm0_sdk), encoding="utf-8", newline="\n"
            )
            # 许可证原文随数据分发。TI 的文件不是 UTF-8，转成 UTF-8 写出。
            # The license texts are distributed with the data. TI's file is not UTF-8; it is written
            # as UTF-8.
            ti_bytes = (args.sysconfig / "dist" / "license.txt").read_bytes()
            ti_text = ti_bytes.decode("cp1252").replace("\r\n", "\n")
            (staging / "LICENSE-TI.txt").write_text(ti_text, encoding="utf-8", newline="\n")
        if args.hpm_sdk is not None:
            hpm_files = ("hpm.json.gz", "LICENSE-HPM.txt")
            obsolete_paths.extend(args.output / name for name in hpm_files)
            write_gzip_json(
                staging / "hpm.json.gz",
                build_hpm(args.hpm_sdk, args.hpm_datasheet, args.hpm_series),
            )
            # SDK 的许可证原文随数据分发。
            # The SDK's license text is distributed with the data.
            (staging / "LICENSE-HPM.txt").write_bytes((args.hpm_sdk / "LICENSE").read_bytes())

        _publish_staged(staging, args.output, obsolete_paths)


def _publish_staged(staging: Path, output: Path, obsolete_paths: list[Path]) -> None:
    """把暂存目录中的产出原子替换进 output 并移除过期文件；任一步骤失败时回滚已替换和已移出的旧文件。
    Publish staged artifacts into output with backup and rollback so any replace failure restores
    the previous state cleanly.
    """
    staged_files = sorted(staging.iterdir())
    written_names = {path.name for path in staged_files}
    unique_obsolete: list[Path] = []
    seen_obsolete: set[Path] = set()
    for old in obsolete_paths:
        if old.name not in written_names and old not in seen_obsolete:
            seen_obsolete.add(old)
            unique_obsolete.append(old)

    with tempfile.TemporaryDirectory(dir=output, prefix=".backup-") as backup_dir:
        backup = Path(backup_dir)
        undo_log: list[tuple[Path, Path | None]] = []
        try:
            for staged in staged_files:
                dst = output / staged.name
                if dst.exists():
                    bkp = backup / staged.name
                    os.replace(dst, bkp)
                    undo_log.append((dst, bkp))
                else:
                    undo_log.append((dst, None))
                os.replace(staged, dst)
            for old in unique_obsolete:
                if old.exists():
                    bkp = backup / old.name
                    os.replace(old, bkp)
                    undo_log.append((old, bkp))
        except BaseException:
            for dst, bkp in reversed(undo_log):
                if bkp is None:
                    dst.unlink(missing_ok=True)
                elif bkp.exists():
                    os.replace(bkp, dst)
            raise


if __name__ == "__main__":
    main()
