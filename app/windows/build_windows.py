"""Build an isolated Windows x64 candidate from a local checkout."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from pathlib import PureWindowsPath
import platform
import shutil
import struct
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def manifest(root):
    rows = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            rows.append({"path": path.relative_to(root).as_posix(), "bytes": path.stat().st_size, "sha256": digest})
    return rows


def write_nsis_uninstall(rows, destination):
    directories = set()
    commands = []
    for row in rows:
        path = PureWindowsPath(row["path"])
        if path.is_absolute() or path.drive or not path.parts or any(
            part in {".", ".."} or any(char in part for char in '"$\r\n:') for part in path.parts
        ):
            raise ValueError(f"Unsafe installer payload path: {path}")
        commands.append(f'Delete "$INSTDIR\\{path}"')
        directories.update(parent for parent in path.parents if parent.parts)
    for directory in sorted(directories, key=lambda path: (-len(path.parts), str(path))):
        commands.append(f'RMDir "$INSTDIR\\{directory}"')
    destination.write_text("\n".join(commands) + "\n", encoding="utf-8-sig")


def main(argv=None):
    parser = argparse.ArgumentParser(description="在 Windows x64 上构建拾光验收版")
    parser.add_argument("--output", type=Path, required=True, help="尚不存在的本地输出目录")
    parser.add_argument("--exiftool", type=Path, required=True, help="解压后的官方 Windows ExifTool 目录")
    parser.add_argument("--nsis", type=Path, help="可选：本机 makensis.exe")
    args = parser.parse_args(argv)
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"} or struct.calcsize("P") != 8:
        parser.error("必须在 Windows x64 上使用 64 位 Python 构建；PyInstaller 不支持交叉编译。")
    output = args.output.resolve()
    exif = args.exiftool.resolve()
    if output.drive.startswith("\\\\") or output.exists():
        parser.error("请选择一个不存在的 Windows 本地输出目录。")
    exe = next((exif / name for name in ("exiftool.exe", "exiftool(-k).exe") if (exif / name).is_file()), None)
    if exe is None or not (exif / "exiftool_files").is_dir():
        parser.error("需要 Windows ExifTool 独立版 EXE 和同目录的 exiftool_files。")
    if args.nsis and not args.nsis.is_file():
        parser.error("找不到 makensis.exe。")
    output.mkdir(parents=True)
    runtime = output / "resources"
    shutil.copytree(exif / "exiftool_files", runtime / "exiftool" / "exiftool_files")
    shutil.copy2(exe, runtime / "exiftool" / "exiftool.exe")
    from pic_selecter.edition import VERSION
    (runtime / "release.json").write_text(json.dumps({"product": "拾光2.3", "version": VERSION,
        "platform": "windows-x64", "channel": "validation"}, ensure_ascii=False), encoding="utf-8")
    # Models are never copied out of the source checkout by the packager.
    environment = {**os.environ, "SHIGUANG_WIN_BUILD_RESOURCES": str(runtime)}
    subprocess.run([sys.executable, "-m", "PyInstaller", "--clean", "--distpath", str(output / "dist"),
                    "--workpath", str(output / "build"), str(ROOT / "windows/shiguang.spec")],
                   cwd=ROOT, env=environment, check=True)
    app = output / "dist/Shiguang"
    for name in ("Shiguang.exe", "ShiguangBackend.exe", "_internal/release.json", "_internal/static/index.html",
                 "_internal/tools/exiftool/exiftool.exe"):
        if not (app / name).is_file():
            raise RuntimeError(f"打包产物缺少 {name}")
    if args.nsis:
        removals = runtime / "uninstall-files.nsh"
        write_nsis_uninstall(manifest(app), removals)
        subprocess.run([str(args.nsis.resolve()), f"/DAPP_DIR={app}",
                        f"/DUNINSTALL_FILES={removals}",
                        f"/DOUTPUT_EXE={output / 'Shiguang-Windows-x64-validation-setup.exe'}",
                        str(ROOT / "windows/installer.nsi")], check=True)
    (output / "BUILD-MANIFEST.json").write_text(json.dumps(manifest(output / "dist"),
                                                           ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Windows 验收构建：{app}")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
