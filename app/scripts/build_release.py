"""Build a self-contained macOS arm64 distribution without private user data."""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import struct
import subprocess
import sys

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
ARCHITECTURE = "arm64"
PRODUCT_NAME = "LumeSift"
DISPLAY_NAME = "拾光 · LumeSift"
APP_BUNDLE_NAME = f"{PRODUCT_NAME}.app"
# NumPy/SciPy and other bundled native dependencies already require macOS 14.
MINIMUM_SYSTEM = "14.0"
DEFAULT_WORK = ROOT.parent / "work/release-2.3-20261106/build"
SKIP = {"__pycache__", ".DS_Store", ".pytest_cache", ".git", "direct_url.json",
        "_virtualenv.py", "_virtualenv.pth", ".agent_harnesses.json", "token", "stored_tokens",
        ".locks", "xet", "tests", "test"}
RUNTIME_REQUIREMENTS = (
    "Pillow", "imagehash", "flask", "pillow-heif", "numpy", "scipy",
    "opencv-contrib-python", "rawpy", "torch", "torchvision", "transformers",
    "insightface", "onnxruntime", "pyiqa", "timm", "openai", "piexif",
    "psutil", "matplotlib", "pyvips[binary]>=3.2,<4", "pillow-jxl-plugin>=1.3,<2",
    # openai-clip imports pkg_resources, which needs this outside setuptools' defaults.
    "platformdirs",
)
# The contrib build provides cv2 for all callers, including third-party packages.
DEPENDENCY_ALIASES = {"opencv-python": "opencv-contrib-python",
                      "opencv-python-headless": "opencv-contrib-python"}
# pyiqa lists its development commands as unconditional dependencies.
PYIQA_DEVELOPMENT = {"pre-commit", "pytest", "ruff", "yapf"}


def version_tuple(value):
    parts = tuple(int(part) for part in value.split("."))
    return (parts + (0, 0, 0))[:3]


def macho_slices(path):
    """Read deployment targets and library bindings without executing native code."""
    def thin(stream, offset):
        stream.seek(offset)
        header = stream.read(32)
        magic = header[:4]
        if magic not in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce"):
            return []
        endian = "<" if magic[0] in (0xcf, 0xce) else ">"
        cpu, _, kind, commands = struct.unpack_from(endian + "IIII", header, 4)
        stream.seek(offset + (32 if magic in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf") else 28))
        minimum, platform, bindings = None, 1, []
        for _ in range(commands):
            command, size = struct.unpack(endian + "II", stream.read(8))
            if size < 8:
                raise ValueError("Invalid Mach-O load command")
            data = stream.read(size - 8)
            if command == 0x32:  # LC_BUILD_VERSION
                platform, minimum = struct.unpack_from(endian + "II", data)
            elif command == 0x24:  # LC_VERSION_MIN_MACOSX
                minimum = struct.unpack_from(endian + "I", data)[0]
            elif command in (0xc, 0x80000018, 0x8000001f, 0x80000023):
                start = struct.unpack_from(endian + "I", data)[0] - 8
                bindings.append(data[start:].split(b"\0", 1)[0].decode("utf-8", errors="replace"))
        return [{"architecture": {0x100000c: "arm64", 0x1000007: "x86_64"}.get(cpu, hex(cpu)),
                 "filetype": kind, "platform": platform,
                 "minimum": None if minimum is None else f"{minimum >> 16}.{(minimum >> 8) & 255}.{minimum & 255}",
                 "bindings": bindings}]

    with Path(path).open("rb") as stream:
        magic = stream.read(4)
        if magic in (b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"):
            endian = ">" if magic[0] == 0xca else "<"
            count = struct.unpack(endian + "I", stream.read(4))[0]
            wide = magic in (b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca")
            offsets = []
            for _ in range(count):
                entry = stream.read(32 if wide else 20)
                offsets.append(struct.unpack_from(endian + ("Q" if wide else "I"), entry, 8)[0])
            return [item for offset in offsets for item in thin(stream, offset)]
        return thin(stream, 0)


def audit_native_code(destination):
    destination = Path(destination)
    records = []
    for path in sorted(destination.rglob("*")):
        if path.is_symlink():
            if not path.resolve(strict=True).is_relative_to(destination.resolve()):
                raise RuntimeError("发行包存在外部依赖链接：" + str(path.relative_to(destination)))
            continue
        if not path.is_file():
            continue
        slices = [item for item in macho_slices(path) if item["filetype"] in (2, 6, 8)]
        if not slices:
            continue
        relative = str(path.relative_to(destination))
        arm = next((item for item in slices if item["architecture"] == ARCHITECTURE), None)
        if arm is None or arm["platform"] != 1 or arm["minimum"] is None:
            raise RuntimeError("发行原生依赖缺少 macOS arm64 目标：" + relative)
        if version_tuple(arm["minimum"]) > version_tuple(MINIMUM_SYSTEM):
            raise RuntimeError("发行原生依赖高于最低系统声明：" + relative + " (" + arm["minimum"] + ")")
        for binding in arm["bindings"]:
            if binding.startswith("/") and not binding.startswith(("/System/Library/", "/usr/lib/")):
                raise RuntimeError("发行原生依赖绑定本机目录：" + relative)
        records.append({"path": relative, "architectures": [item["architecture"] for item in slices],
                        "minimum": arm["minimum"]})
    native = "Contents/MacOS/Shiguang"
    main = next((item for item in records if item["path"] == native), None)
    if main is None or main["architectures"] != [ARCHITECTURE] or version_tuple(main["minimum"]) != version_tuple(MINIMUM_SYSTEM):
        raise RuntimeError("主程序架构或最低系统目标与发行声明不一致")
    with (destination / "Contents/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    if version_tuple(info["LSMinimumSystemVersion"]) != version_tuple(MINIMUM_SYSTEM):
        raise RuntimeError("Info.plist 最低系统字段与发行声明不一致")
    return records


def ignore(directory, names):
    return [name for name in names if name in SKIP or name.endswith((".pyc", ".log", ".lock"))]


def copy_file(source, destination):
    source, destination = Path(source), Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.stat().st_size >= 1_000_000 and sys.platform == "darwin":
        if subprocess.run(["/bin/cp", "-cL", str(source), str(destination)], stderr=subprocess.DEVNULL).returncode == 0:
            return str(destination)
    return shutil.copy2(source, destination)


def copy_tree(source, destination, *, extra_skip=()):
    def excluded(directory, names):
        return ignore(directory, names) + [name for name in names if name in extra_skip]
    shutil.copytree(source, destination, ignore=excluded, copy_function=copy_file)


def runtime_distributions(sites, requirements=RUNTIME_REQUIREMENTS):
    installed = {canonicalize_name(d.metadata["Name"]): d
                 for d in importlib.metadata.distributions(path=[str(sites)])}
    selected, visited = {}, set()
    pending = [Requirement(name) for name in requirements]
    while pending:
        requirement = pending.pop()
        name = canonicalize_name(requirement.name)
        name = DEPENDENCY_ALIASES.get(name, name)
        identity = (name, frozenset(requirement.extras))
        if identity in visited:
            continue
        visited.add(identity)
        if name not in installed:
            raise RuntimeError("发行依赖缺失：" + name)
        distribution = installed[name]
        if distribution.version not in requirement.specifier:
            raise RuntimeError("发行依赖版本不兼容：" + str(requirement))
        selected[name] = distribution
        for raw in distribution.requires or []:
            dependency = Requirement(raw)
            if name == "pyiqa" and canonicalize_name(dependency.name) in PYIQA_DEVELOPMENT:
                continue
            contexts = {"", *requirement.extras}
            if dependency.marker is None or any(dependency.marker.evaluate({"extra": extra}) for extra in contexts):
                pending.append(dependency)
    return selected


def copy_runtime_packages(sites, destination):
    distributions = runtime_distributions(sites)
    included = set()
    for distribution in distributions.values():
        if not distribution.files:
            raise RuntimeError("发行依赖缺少文件清单：" + distribution.metadata["Name"])
        included.update(entry.parts[0] for entry in distribution.files
                        if entry.parts and not entry.is_absolute() and ".." not in entry.parts)
    excluded = {path.name for path in sites.iterdir()} - included
    copy_tree(sites, destination, extra_skip=excluded)
    return {"included": sorted(distributions), "excluded_entries": sorted(excluded - SKIP)}


def copy_models(source, destination):
    source, destination = Path(source), Path(destination)
    shutil.copytree(source, destination, ignore=ignore, copy_function=copy_file, symlinks=True)
    preserved_link_bytes, preserved_links = 0, 0
    # Keep model-cache references internal and relative so the App can be relocated.
    for path in sorted(destination.rglob("*")):
        if not path.is_symlink():
            continue
        resolved = (source / path.relative_to(destination)).resolve(strict=True)
        if not resolved.is_relative_to(source.resolve()):
            raise RuntimeError("模型链接指向资源目录之外：" + str(path.relative_to(destination)))
        preserved_link_bytes += resolved.stat().st_size
        preserved_links += 1
        target = destination / resolved.relative_to(source.resolve())
        path.unlink()
        path.symlink_to(os.path.relpath(target, path.parent))
    seen, removed_bytes, removed_files = {}, 0, 0
    for path in sorted(destination.rglob("*")):
        if path.is_symlink() or not path.is_file() or path.stat().st_size < 1_000_000:
            continue
        size = path.stat().st_size
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        identity = (size, digest)
        if identity in seen:
            path.unlink()
            path.symlink_to(os.path.relpath(seen[identity], path.parent))
            removed_bytes += size
            removed_files += 1
        else:
            seen[identity] = path
    for path in destination.rglob("*"):
        if path.is_symlink() and not path.is_file():
            raise RuntimeError("模型链接目标缺失：" + str(path.relative_to(destination)))
    return {"deduplicated_bytes": removed_bytes, "deduplicated_files": removed_files,
            "preserved_link_bytes": preserved_link_bytes, "preserved_links": preserved_links}


def dependency_notices(sites, destination):
    destination.mkdir(parents=True)
    packages = []
    for distribution in importlib.metadata.distributions(path=[str(path) for path in sites]):
        name, version = distribution.metadata["Name"], distribution.version
        folder = destination / (name.replace("/", "_") + "-" + version)
        folder.mkdir(exist_ok=True)
        licenses = []
        for entry in distribution.files or []:
            if not any(part.lower().startswith(("license", "copying", "notice")) for part in entry.parts):
                continue
            source = Path(distribution.locate_file(entry))
            if source.is_file():
                target = folder / str(entry).replace("../", "").lstrip("/")
                copy_file(source, target)
                licenses.append(str(target.relative_to(destination)))
        packages.append({"name": name, "version": version,
                         "license": distribution.metadata.get("License-Expression") or distribution.metadata.get("License", ""),
                         "license_files": licenses})
    (destination / "dependencies.json").write_text(json.dumps(packages, ensure_ascii=False, indent=2))
    driver = ROOT / "static/vendor/driverjs-1.14.0"
    copy_file(driver / "LICENSE", destination / "Driver.js-1.14.0-LICENSE.txt")
    copy_file(driver / "README.md", destination / "Driver.js-1.14.0-SOURCE.md")
    copy_file(ROOT / "pic_selecter/vendor/fgaesq/NOTICE.md", destination / "FGAesQ-NOTICE.md")
    (destination / "Source-Provenance.txt").write_text(
        "本项目基于 Pianke（片刻）源码开发。\n"
        "本地 README 标示 MIT，但当前源码未附 LICENSE 原文；发行前须核对上游版权与许可证。\n"
        "来源：https://github.com/zhaoyue4810/pianke\n", encoding="utf-8")
    (destination / "README.txt").write_text(
        "依赖许可原文见各组件目录；模型权重许可需单独核验。\n"
        "生成安装包不代表取得第三方商业分发许可。\n"
        "FGAesQ 接入版本未附 LICENSE，商业授权待确认。\n"
        "InsightFace 预训练权重及其他打包权重也需在正式分发前核验授权。\n", encoding="utf-8")


def finalize(destination, marker):
    destination = Path(destination)
    # Import probes and nested code signing must finish before sealing resources.
    for path in destination.rglob("*.pyc"):
        path.unlink()
    for path in sorted(destination.rglob("__pycache__"), key=lambda item: len(item.parts), reverse=True):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
    records = audit_native_code(destination)
    # Model caches and uv wheels may be read-only; only our copied bundle is changed.
    for path in destination.rglob("*"):
        if not path.is_symlink() and not path.stat().st_mode & stat.S_IWUSR:
            path.chmod(path.stat().st_mode | stat.S_IWUSR)
    subprocess.run(["xattr", "-cr", str(destination)], check=True)
    for item in sorted(records, key=lambda item: len(Path(item["path"]).parts), reverse=True):
        subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none",
                        str(destination / item["path"])], check=True)
    resources = destination / "Contents/Resources"
    (resources / "release-manifest.json").write_text(json.dumps({**marker, "files": [
        {"path": str(path.relative_to(destination)), "bytes": path.stat().st_size}
        for path in sorted(destination.rglob("*")) if path.is_file()
        and path.name != "release-manifest.json" and "_CodeSignature" not in path.parts]}, ensure_ascii=False))
    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", str(destination)], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(destination)], check=True)
    return records


def release_shell(source, info):
    """Stamp release labels in generated Swift, preserving frozen product sources."""
    label = f"{info['CFBundleShortVersionString']} (build {info['CFBundleVersion']})"
    script = """(() => {
  const label = LABEL;
  document.title += ' · ' + label;
  const tag = document.querySelector('.site-tag');
  if (tag) tag.textContent = 'AI 摄影选片工作台 · 版本 ' + label;
  const tasks = document.querySelector('.task-panel-title');
  if (tasks) tasks.textContent = '全部任务 · ' + label;
})();""".replace("LABEL", json.dumps(label, ensure_ascii=False))
    replacements = {
        'window.title = PRODUCT_DISPLAY_NAME + " · 决定性的那一张"':
            'window.title = PRODUCT_DISPLAY_NAME + ' + json.dumps(' · 决定性的那一张 · ' + label, ensure_ascii=False),
        'let conf = WKWebViewConfiguration()':
            'let conf = WKWebViewConfiguration()\n'
            '        conf.userContentController.addUserScript(WKUserScript(source: #"""\n'
            + script + '\n"""#, injectionTime: .atDocumentEnd, forMainFrameOnly: true))',
    }
    for before, after in replacements.items():
        if source.count(before) != 1:
            raise RuntimeError("原生版本标识构建锚点不唯一：" + before)
        source = source.replace(before, after)
    return source, script


def build(destination, *, work_dir=DEFAULT_WORK, build_number=None):
    if sys.platform != "darwin":
        raise SystemExit("此构建入口仅支持 macOS。")
    destination = destination.absolute()
    if destination.suffix != ".app" or destination.exists():
        raise SystemExit("请指定一个尚不存在的 .app 路径，避免覆盖已有应用。")
    with (ROOT / "desktop-shell-src/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    if build_number is not None:
        if not str(build_number).isascii() or not str(build_number).isdecimal() or int(build_number) <= 0:
            raise SystemExit("构建号必须为正整数。")
        info["CFBundleVersion"] = str(build_number)
    work_dir = Path(work_dir).resolve()
    if not work_dir.is_relative_to((ROOT.parent / "work").resolve()):
        raise SystemExit("构建中间产物必须位于项目 work/。")
    work_dir.mkdir(parents=True, exist_ok=True)
    for name in ("tmp", "swift-cache", "runtime-cache", "runtime-data"):
        (work_dir / name).mkdir(exist_ok=True)
    build_env = {**os.environ, "MACOSX_DEPLOYMENT_TARGET": MINIMUM_SYSTEM,
                 "TMPDIR": str(work_dir / "tmp"), "PYTHONDONTWRITEBYTECODE": "1",
                 "CLANG_MODULE_CACHE_PATH": str(work_dir / "swift-cache")}
    base = Path(sys.base_prefix).resolve()
    sites = ROOT / ".venv/lib/python3.12/site-packages"
    required = [base / "bin/python3.12", base / "lib", sites, ROOT / "models",
                ROOT / "var/local_models", ROOT / "var/vendor"]
    if not all(path.exists() for path in required):
        raise SystemExit("构建依赖不完整，请使用项目 Python 3.12 环境。")
    resources = destination / "Contents/Resources"
    backend, runtime = resources / "backend", resources / "Python"
    backend.mkdir(parents=True)
    runtime.mkdir()
    for name in ("app.py", "main.py"):
        copy_file(ROOT / name, backend / name)
    for name in ("pic_selecter", "static", "assets", "tools"):
        # ExifTool's t/ contains old-architecture binary and photo test fixtures.
        copy_tree(ROOT / name, backend / name, extra_skip={"t"} if name == "tools" else ())
    model_packing = copy_models(ROOT / "models", backend / "models")
    copy_tree(ROOT / "var/local_models", backend / "model_assets/local_models", extra_skip={"torch"})
    copy_tree(ROOT / "var/vendor", backend / "vendor")
    marker = {"product": info["CFBundleDisplayName"], "version": info["CFBundleShortVersionString"],
              "build": info["CFBundleVersion"], "architecture": ARCHITECTURE,
              "minimum_system_version": MINIMUM_SYSTEM, "signature": "ad-hoc", "notarized": False,
              "built_at": datetime.now(timezone.utc).isoformat(), "distribution": "third-party-ad-hoc"}
    copy_tree(base / "lib", runtime / "lib", extra_skip={"site-packages"})
    runtime_sites = runtime / "lib/python3.12/site-packages"
    dependency_packing = copy_runtime_packages(sites, runtime_sites)
    marker["packing"] = {"models": model_packing, "dependencies": dependency_packing}
    (backend / "release.json").write_text(json.dumps(marker, ensure_ascii=False, indent=2))
    copy_file(base / "bin/python3.12", runtime / "bin/python3.12")
    for name in ("python", "python3"):
        (runtime / "bin" / name).symlink_to("python3.12")
    for source in (base / "LICENSE", base / "lib/python3.12/LICENSE.txt"):
        if source.is_file():
            copy_file(source, runtime / source.name)
    dependency_notices([runtime_sites, ROOT / "var/vendor"], resources / "ThirdPartyNotices")
    native = destination / "Contents/MacOS/Shiguang"
    native.parent.mkdir()
    shell, labels = release_shell((ROOT / "desktop-shell-src/main.swift").read_text(), info)
    generated_shell = work_dir / "release-main.swift"
    generated_shell.write_text(shell)
    (work_dir / "release-labels.js").write_text(labels)
    subprocess.run(["xcrun", "swiftc", str(generated_shell), "-O",
                    "-target", f"{ARCHITECTURE}-apple-macosx{MINIMUM_SYSTEM}",
                    "-module-cache-path", str(work_dir / "swift-cache"),
                    "-framework", "AppKit", "-framework", "WebKit", "-o", str(native)],
                   cwd=ROOT, env=build_env, check=True)
    info["LSMinimumSystemVersion"] = MINIMUM_SYSTEM
    with (destination / "Contents/Info.plist").open("wb") as stream:
        plistlib.dump(info, stream)
    copy_file(ROOT / "desktop-shell-src/icon.icns", resources / "icon.icns")
    # Python package bytecode and local installation provenance are intentionally excluded.
    for path in destination.rglob("*"):
        if path.is_symlink() and not path.resolve().is_relative_to(destination.resolve()):
            raise RuntimeError("发行包存在外部依赖链接：" + str(path.relative_to(destination)))
    runtime_env = {**build_env, "SHIGUANG_DATA_DIR": str(work_dir / "runtime-data"),
                   "XDG_CACHE_HOME": str(work_dir / "runtime-cache"),
                   "MPLCONFIGDIR": str(work_dir / "runtime-cache/matplotlib"),
                   "HF_HOME": str(work_dir / "runtime-cache/huggingface"),
                   "TORCH_HOME": str(work_dir / "runtime-cache/torch"),
                   "NUMBA_CACHE_DIR": str(work_dir / "runtime-cache/numba"),
                   "HF_HUB_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1",
                   "TRANSFORMERS_OFFLINE": "1", "PIC_SELECTER_NO_REGISTRY": "1"}
    subprocess.run([str(runtime / "bin/python3"), "-I", "-B", "-c",
                    "import ssl,sqlite3,multiprocessing,torch,transformers,flask,cv2,rawpy; "
                    "import clip,pyiqa,onnxruntime,pillow_heif,imagehash,piexif,psutil; "
                    "assert hasattr(cv2, 'saliency'); print('Bundled runtime OK')"],
                   cwd=work_dir, env=runtime_env, check=True)
    records = finalize(destination, marker)
    (work_dir / "native-audit.json").write_text(json.dumps({
        "architecture": ARCHITECTURE, "minimum_system_version": MINIMUM_SYSTEM,
        "records": records}, ensure_ascii=False, indent=2))
    print("Built:", destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK)
    parser.add_argument("--build-number", type=int, help="覆盖产物 CFBundleVersion，不修改源 Info.plist")
    args = parser.parse_args()
    build(args.destination, work_dir=args.work_dir, build_number=args.build_number)
