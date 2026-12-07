"""Create and verify a compressed, read-only DMG using macOS system tools."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import time

from build_release import (APP_BUNDLE_NAME, ARCHITECTURE, DISPLAY_NAME, MINIMUM_SYSTEM,
                           PRODUCT_NAME, ROOT, audit_native_code)

OUTPUT = ROOT.parent / "outputs/release-2.3"
WORK = ROOT.parent / "work/release-2.3-20261106/dmg"
VOLUMES = Path("/Volumes")  # 暂存位置在其下时，自动要求对应外部卷保持挂载
WATCH_INTERVAL = 0.2  # 外部工具运行期间核对外部卷的间隔（秒）
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def verify_signature(app):
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)


def payload_bytes(app):
    return sum(path.stat().st_size for path in app.rglob("*") if path.is_file() and not path.is_symlink())


def verify_payload(mount, expected_app):
    if not os.statvfs(mount).f_flag & os.ST_RDONLY:
        raise RuntimeError("镜像未以只读方式挂载")
    names = {path.name for path in mount.iterdir() if not path.name.startswith(".")}
    if names != {expected_app, "Applications"}:
        raise RuntimeError("镜像内容与预期不一致")
    applications = mount / "Applications"
    if not applications.is_symlink() or os.readlink(applications) != "/Applications":
        raise RuntimeError("Applications 拖拽快捷方式无效")
    verify_signature(mount / expected_app)


def dmg_filename(info):
    version = info["CFBundleShortVersionString"]
    if (info["CFBundleName"], info["CFBundleDisplayName"], info["CFBundleIdentifier"]) != (
            PRODUCT_NAME, DISPLAY_NAME, "app.shiguang.desktop") or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise RuntimeError("应用名称、身份或版本不符合发行规范")
    return f"{PRODUCT_NAME}-{version}-macOS-{ARCHITECTURE}.dmg"


class VolumeGuard:
    """明确要求外部卷时：每个会写暂存处的步骤前后都核对卷仍挂载、设备未变、本次子目录仍是同一目录。
    不满足就停止，不再写 SHA256SUMS、verification.json 和安装说明，也不自动删除任何残留。"""

    def __init__(self, volume, local_devices):
        self.volume, self.run, self.identity, self.checks = volume, None, None, 0
        if not os.path.ismount(volume):
            raise SystemExit(f"要求的外部卷未挂载：{volume} 只是本机目录（可能是卸载后的同路径残留），拒绝写入本机。")
        self.device = device(volume)
        if self.device in local_devices:
            raise SystemExit(f"要求的外部卷与本机工作卷是同一文件系统：{volume}")

    def bind(self, run, handle):
        info, named = os.fstat(handle), os.lstat(run)
        self.run, self.handle, self.identity = run, handle, (info.st_dev, info.st_ino)
        if (named.st_dev, named.st_ino) != self.identity or device(run) != self.device:
            raise RuntimeError(f"本次暂存子目录不在要求的外部卷上：{run}")
        self.check("创建本次子目录后")

    def check(self, step):
        self.checks += 1
        problem = self.probe()
        if problem:
            raise RuntimeError(f"外部暂存卷在「{step}」时断开：{problem}（{self.volume}）。已停止，未写 SHA256SUMS、"
                               f"verification.json 和安装说明；若本机出现同路径残留，请人工核对：{self.run or self.volume}")

    def probe(self):
        """不抛异常的核对，供工具运行期间轮询；返回问题描述或 None。"""
        problem = None
        if not os.path.ismount(self.volume):
            problem = "卷已卸载"
        elif device(self.volume) != self.device:
            problem = "卷已被替换（设备号改变）"
        elif self.run is not None:
            try:
                info = os.lstat(self.run)
            except OSError:
                problem = "本次暂存子目录已消失"
            else:
                if (info.st_dev, info.st_ino) != self.identity:
                    problem = "本次暂存子目录已不是原目录"
        if problem is None and self.run is not None:
            try:  # 句柄本身：macOS 强制推出后句柄失效，fstat 报错或身份改变
                info = os.fstat(self.handle)
            except OSError:
                problem = "本次暂存子目录句柄已失效"
            else:
                if (info.st_dev, info.st_ino) != self.identity:
                    problem = "本次暂存子目录句柄已不是原目录"
        return problem


class NoGuard:
    checks = 0

    def bind(self, run, handle):
        pass

    def check(self, step):
        pass

    def probe(self):
        return None


def required_volume(staging, staging_volume):
    if staging_volume is not None:
        return Path(staging_volume)
    if staging.is_relative_to(VOLUMES) and staging != VOLUMES:
        return VOLUMES / staging.relative_to(VOLUMES).parts[0]
    return None


def explicit_staging(staging_dir, app, output, work_dir, staging_volume=None):
    """检查显式暂存根目录，返回本次专用的新子目录（只新建，不覆盖、不删除旧目录）、外部卷守卫和子目录句柄。
    G6：子目录经已打开的暂存根句柄新建并打开，之后本进程与外部工具都只经这个句柄写入，不再按绝对路径写。"""
    given = Path(staging_dir)
    if not given.is_absolute():
        raise SystemExit("显式暂存位置必须是绝对路径。")
    staging = given.resolve()
    if staging != Path(os.path.normpath(given)):
        raise SystemExit("显式暂存位置不能经过符号链接：" + str(given))
    guard, volume = NoGuard(), required_volume(staging, staging_volume)
    if volume is not None:  # 明确要求外部卷：先确认真的挂着，再看暂存目录
        if not volume.is_absolute() or volume.resolve() != Path(os.path.normpath(volume)):
            raise SystemExit("要求的外部卷必须是绝对路径且不能经过符号链接：" + str(volume))
        volume = Path(os.path.normpath(volume))
        if not staging.is_relative_to(volume):
            raise SystemExit(f"显式暂存位置不在要求的外部卷内：{staging} 不在 {volume}")
        if not volume.is_dir():
            raise SystemExit(f"要求的外部卷未挂载：{volume} 不存在。")
        local = {device(existing_parent(path)) for path in (work_dir, ROOT.parent, Path("/"))}
        guard = VolumeGuard(volume, local)
    if not staging.is_dir():
        raise SystemExit("显式暂存位置不存在或不是目录：" + str(staging))
    if volume is not None and device(staging) != guard.device:
        raise SystemExit(f"显式暂存位置跨入了外部卷内的其他文件系统：{staging}")
    project, work_root = ROOT.parent.resolve(), (ROOT.parent / "work").resolve()
    if staging.is_relative_to(project) and not staging.is_relative_to(work_root):
        raise SystemExit("显式暂存位置在项目内时只能位于 work/。")
    mount = work_dir / "mounted"
    for other in (app, output, mount):
        if staging.is_relative_to(other) or other.is_relative_to(staging):
            raise SystemExit("显式暂存位置不能与 App、交付目录或挂载点互相包含：" + str(other))
    run = staging / ("lumesift-dmg-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
    parent = os.open(staging, _DIR_FLAGS)
    try:
        opened, named = os.fstat(parent), os.stat(staging)
        if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
            raise SystemExit(f"显式暂存位置在核对后被替换：{staging}")
        guard.check("创建本次子目录前")
        os.mkdir(run.name, dir_fd=parent)
        handle = os.open(run.name, _DIR_FLAGS, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        guard.bind(run, handle)
    except BaseException:
        os.close(handle)
        raise
    return run, guard, handle


def refuse_existing(paths):
    for path in paths:
        if path.exists() or path.is_symlink():  # is_symlink 覆盖悬空链接
            raise SystemExit("拒绝覆盖已有封装产物：" + str(path))


def write_new(path, text):
    """只新建：已有文件、目录或任何符号链接（含悬空）一律拒绝，不跟随链接写到别处。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        handle = os.open(path, flags, 0o644)
    except FileExistsError:
        raise SystemExit("拒绝覆盖已有封装产物：" + str(path)) from None
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(text)


def _rename_exclusive(src, dst):
    """不覆盖地改名：Linux 用 renameat2(RENAME_NOREPLACE)，macOS 用 renamex_np(RENAME_EXCL)；都不可用时不提交。"""
    import ctypes
    import errno as errnos
    libc = ctypes.CDLL(None, use_errno=True)
    if hasattr(libc, "renamex_np"):
        result = libc.renamex_np(os.fsencode(src), os.fsencode(dst), 0x4)
    elif hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dst), 1)
    else:
        raise OSError(errnos.ENOTSUP, "当前系统不支持不覆盖改名，未提交成品", str(dst))
    if result != 0:
        code = ctypes.get_errno()
        if code == errnos.EEXIST:
            raise FileExistsError(code, os.strerror(code), str(dst))
        raise OSError(code, os.strerror(code), str(dst))


def commit_image(pending, final):
    """把已校验的镜像以正式名挂上，绝不覆盖已有文件。返回回滚函数。"""
    try:
        os.link(pending, final)  # 已存在则 FileExistsError
    except FileExistsError:
        raise SystemExit("拒绝覆盖已有封装产物：" + str(final)) from None
    except OSError:  # 例如 SMB 不支持硬链接：改为不覆盖改名
        try:
            _rename_exclusive(pending, final)
        except FileExistsError:
            raise SystemExit("拒绝覆盖已有封装产物：" + str(final)) from None
        return lambda: _rename_exclusive(final, pending)
    return lambda: final.unlink()


def existing_parent(path):
    while not path.exists():
        path = path.parent
    return path


def device(path):
    return os.stat(path).st_dev


def _mkdir_at(handle, name, exist_ok=False):
    """经目录句柄建一级目录：卷已掉时句柄不会指向本机同路径，不会在本机重建路径。"""
    try:
        os.mkdir(name, dir_fd=handle)
    except FileExistsError:
        info = os.stat(name, dir_fd=handle, follow_symlinks=False)
        if not exist_ok or (info.st_mode & 0o170000) != 0o040000:
            raise


def _spawn(command, env, handle, capture):
    """在本次暂存子目录句柄内启动外部工具：子进程先 fchdir 到句柄，相对路径只会落在该目录。"""
    return subprocess.Popen(command, env=env, pass_fds=(handle,), preexec_fn=lambda: os.fchdir(handle),
                            stdout=subprocess.PIPE if capture else None, stderr=None)


def run_watched(command, env, handle, guard, step, capture_output=False):
    """运行外部工具；运行期间每 WATCH_INTERVAL 秒核对外部卷，一旦断开立即终止子进程并报「…进行中」断开。"""
    guard.check(step + "前")
    try:
        process = _spawn(command, env, handle, capture_output)
    except Exception:
        guard.check(step + "失败后")
        raise
    stdout = None
    while True:
        try:
            stdout, _ = process.communicate(timeout=WATCH_INTERVAL)
            break
        except subprocess.TimeoutExpired:
            problem = guard.probe()
            if problem:
                process.kill()
                process.communicate()
                guard.check(step + "进行中")  # 会抛出：带卷路径和残留提示
                raise RuntimeError(f"外部暂存卷在「{step}进行中」时断开：{problem}")  # 兜底，正常不会走到
    if process.returncode:
        guard.check(step + "失败后")
        raise subprocess.CalledProcessError(process.returncode, command, output=stdout)
    guard.check(step + "后")
    return subprocess.CompletedProcess(command, 0, stdout=stdout)


def check_space(needs):
    """needs：[(路径, 字节)]。同一文件系统的需求相加，再加 1 GiB 余量，分别核对可用空间。"""
    groups = {}
    for path, amount in needs:
        place = existing_parent(path)
        group = groups.setdefault(device(place), {"paths": [], "required": 1024**3, "place": place})
        group["paths"].append(str(path))
        group["required"] += amount
    checks = []
    for group in groups.values():
        free = shutil.disk_usage(group["place"]).free
        checks.append({"paths": group["paths"], "required_bytes": group["required"], "free_bytes": free})
        if free < group["required"]:
            raise SystemExit(f"空间不足（{'、'.join(group['paths'])}）：建议 {group['required'] / 1024**3:.1f} GiB，"
                             f"可用 {free / 1024**3:.1f} GiB")
    return checks


def build_dmg(app, output=OUTPUT, work_dir=WORK, staging_dir=None, staging_volume=None):
    state = {}
    try:
        return _build_dmg(app, output, work_dir, staging_dir, staging_volume, state)
    except BaseException as error:
        pending = state.get("pending")
        if pending is not None and (pending.exists() or pending.is_symlink()):
            note = f"未校验镜像保留在 {pending}（不是正式成品，未写 SHA256SUMS）；核对后可移走，重跑不受影响。"
            error.add_note(note)
            print(note, file=sys.stderr)
        raise


def _build_dmg(app, output, work_dir, staging_dir, staging_volume, state):
    app, output, work_dir = (Path(value).resolve() for value in (app, output, work_dir))
    allowed = [(ROOT.parent / name).resolve() for name in ("outputs", "work")]
    if not any(app.is_relative_to(root) for root in allowed) or app.name != APP_BUNDLE_NAME:
        raise SystemExit(f"仅封装项目 outputs/ 或 work/ 中的独立 {APP_BUNDLE_NAME}。")
    if not any(output.is_relative_to(root) for root in allowed):
        raise SystemExit("交付物必须位于项目 outputs/ 或 work/。")
    if not work_dir.is_relative_to((ROOT.parent / "work").resolve()):
        raise SystemExit("镜像暂存必须位于项目 work/。")
    with (app / "Contents/Info.plist").open("rb") as stream:
        info = plistlib.load(stream)
    dmg = output / dmg_filename(info)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + f"-{os.getpid()}"
    # 生成和校验期间只用这个名字；全部通过后才以正式名提交。失败时它留作故障定位，不挡重跑。
    pending = output / f"{dmg.stem}.unverified-{run_id}{dmg.suffix}"
    state["pending"] = pending
    if info["LSMinimumSystemVersion"] != MINIMUM_SYSTEM:
        raise RuntimeError("最低系统声明不一致")
    records = audit_native_code(app)
    verify_signature(app)
    checksums, instructions = output / "SHA256SUMS", output / "安装与验证.md"
    mount, report_path = work_dir / "mounted", work_dir / "verification.json"
    finals = (dmg, checksums, instructions, report_path)
    refuse_existing((*finals, mount, pending))
    if staging_volume is not None and not staging_dir:
        raise SystemExit("--staging-volume 需与 --staging-dir 一起使用。")
    if staging_dir:
        scratch, guard, handle = explicit_staging(staging_dir, app, output, work_dir, staging_volume)
    else:
        work_dir.mkdir(parents=True, exist_ok=True)
        scratch, guard, handle = work_dir, NoGuard(), os.open(work_dir, _DIR_FLAGS)
    try:
        return _build_in(app, output, work_dir, staging_dir, info, dmg, pending, records, finals,
                         checksums, instructions, mount, report_path, scratch, guard, handle)
    finally:
        os.close(handle)


def _build_in(app, output, work_dir, staging_dir, info, dmg, pending, records, finals,
              checksums, instructions, mount, report_path, scratch, guard, handle):
    stage, copied = scratch / "staging", scratch / "copied" / APP_BUNDLE_NAME
    refuse_existing((stage, copied))
    for path in (scratch / "tmp", copied.parent):  # 已有目录可沿用（默认模式），但不能是链接
        if path.is_symlink():
            raise SystemExit("暂存子路径不能是符号链接：" + str(path))

    def tool(command, step, capture_output=False):
        # 非零退出或启动失败：先看是不是外部卷掉了，是就报掉盘；运行中掉盘立即终止子进程
        return run_watched(command, env, handle, guard, step, capture_output=capture_output)

    output.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    size = payload_bytes(app)
    # 暂存副本、hdiutil 临时文件、挂载后复制副本都在暂存处；DMG 写入交付目录；挂载点只占目录项
    space = check_space([(stage, size), (scratch / "tmp", size), (copied, size), (pending, size), (mount, 0)])
    temporary = scratch / "tmp"
    guard.check("建暂存目录前")
    _mkdir_at(handle, temporary.name, exist_ok=staging_dir is None)
    env = {**os.environ, "TMPDIR": str(temporary)}
    _mkdir_at(handle, stage.name)
    guard.check("建暂存目录后")
    # G6：目标是相对句柄的路径，不给 ditto 任何指向暂存卷的绝对路径
    tool(["ditto", str(app), f"{stage.name}/{app.name}"], "复制暂存副本")
    os.symlink("/Applications", f"{stage.name}/Applications", dir_fd=handle)
    verify_signature(stage / app.name)
    guard.check("核对暂存副本签名后")
    tool(["hdiutil", "create", "-srcfolder", str(stage), "-volname", PRODUCT_NAME,
          "-fs", "HFS+", "-format", "UDZO", "-imagekey", "zlib-level=6", str(pending)], "生成镜像")
    tool(["hdiutil", "verify", str(pending)], "校验镜像")
    image = plistlib.loads(tool(["hdiutil", "imageinfo", "-plist", str(pending)], "读取镜像信息",
                                capture_output=True).stdout)
    if image.get("Format") != "UDZO":
        raise RuntimeError("镜像不是预期的 UDZO 压缩只读格式")
    mount.mkdir()
    attached = False
    try:
        guard.check("只读挂载前")
        try:
            subprocess.run(["hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen",
                            "-mountpoint", str(mount), str(pending)], env=env, check=True)
        except Exception:
            guard.check("只读挂载失败后")
            raise
        attached = True  # 先记下已挂载，再核对外部卷，保证 finally 一定卸载
        guard.check("只读挂载后")
        verify_payload(mount, app.name)
        volume = plistlib.loads(tool(["diskutil", "info", "-plist", str(mount)], "读取卷信息",
                                     capture_output=True).stdout)
        if volume.get("VolumeName") != PRODUCT_NAME:
            raise RuntimeError("镜像卷名不符合预期")
        guard.check("建复制目录前")
        _mkdir_at(handle, copied.parent.name, exist_ok=staging_dir is None)  # 经句柄建一级目录
        tool(["ditto", str(mount / app.name), f"{copied.parent.name}/{copied.name}"], "复制挂载副本")
        verify_signature(copied)
        guard.check("核对复制副本后")
        if audit_native_code(copied) != records:
            raise RuntimeError("复制后的原生代码与最低系统证据不一致")
    finally:
        if attached:
            subprocess.run(["hdiutil", "detach", str(mount)], env=env, check=True)
    guard.check("写交付文件前")
    refuse_existing(finals)  # 运行期间若有人放入同名文件或链接，一个都不写
    with pending.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    dmg_bytes = pending.stat().st_size
    report = {"created_at": datetime.now(timezone.utc).isoformat(),
              "version": info["CFBundleShortVersionString"], "build": info["CFBundleVersion"],
              "architecture": ARCHITECTURE,
              "minimum_system_version": MINIMUM_SYSTEM, "verified_host": platform.mac_ver()[0],
              "signature": "ad-hoc", "notarized": False, "app_bytes": size,
              "dmg_bytes": dmg_bytes, "sha256": digest, "image_format": "UDZO",
              "volume_name": PRODUCT_NAME, "readonly_mount": True, "signature_verified": True,
              "copied_signature_verified": True, "native_files": len(records),
              "gui_test": "not run; delegated separately", "staging_dir": str(scratch),
              "mount_point": str(mount), "space_checks": space,
              "staging_volume": None if isinstance(guard, NoGuard) else {
                  "path": str(guard.volume), "device": guard.device, "mount_checks": guard.checks}}
    created, rollback = [], commit_image(pending, dmg)
    try:
        write_new(report_path, json.dumps(report, ensure_ascii=False, indent=2))
        created.append(report_path)
        write_new(checksums, f"{digest}  {dmg.name}\n")
        created.append(checksums)
        write_new(instructions,
            f"# {DISPLAY_NAME} {info['CFBundleShortVersionString']} 安装与封装验证\n\n"
            f"构建号：{info['CFBundleVersion']}。\n\n"
            "架构：Apple Silicon（arm64）。适用系统：macOS 14+（最低部署目标 14.0）。\n"
            f"封装校验主机：macOS {report['verified_host']}；未在 macOS 14 实机验证，不承诺其他系统的运行兼容性。\n\n"
            "本包使用 ad-hoc 签名，未经过 Apple 公证。签名完整性验证不等于 Developer ID 身份认证；其他渠道下载后的系统放行行为尚未验证。\n\n"
            "## 安装\n\n"
            f"在交付目录执行 `shasum -a 256 -c SHA256SUMS` 核对镜像；打开 DMG，将“{APP_BUNDLE_NAME}”拖到 Applications。"
            "若另有旧版「拾光.app」，先退出旧版再启动新版；两者沿用相同的任务和配置位置，请勿同时运行。"
            "本次封装验证未安装或替换现有工作版。\n\n"
            "## 已完成验证\n\n"
            "- App、DMG 暂存副本、只读挂载副本及复制副本均通过 `codesign --verify --deep --strict`。\n"
            f"- `hdiutil verify` 通过；UDZO 格式、卷名“{PRODUCT_NAME}”、只读挂载及 Applications 快捷方式均已核对。\n"
            "- 主程序 arm64、Mach-O 最低目标及 Info.plist 均为 macOS 14.0；内置依赖的 arm64 最低目标不高于该值。\n"
            "- 未启动 GUI、连接评分接口、修改原片、任务、当前偏好或 /Applications 中的工作版。GUI 验证另行记录。\n\n"
            f"App 普通文件逻辑体积：{size / 1024**3:.3f} GiB；DMG：{dmg_bytes / 1024**3:.3f} GiB。\n"
            f"DMG SHA-256：`{digest}`。\n\n"
            "## 保留的授权待查事项\n\n"
            "包内 Contents/Resources/ThirdPartyNotices 保留第三方许可及来源。FGAesQ 接入修订未附 LICENSE，"
            "InsightFace 预训练权重及上游源码许可原文仍需在公开发布前核查；生成 DMG 不代表授权已解决，"
            "也不把尚未核实等同于已证实禁止分发。\n")
        created.append(instructions)
    except BaseException:
        for path in reversed(created):  # 只撤本次自己新建的文件
            path.unlink(missing_ok=True)
        rollback()  # 撤下正式名，镜像回到未校验名
        raise
    if pending.exists():  # 硬链接提交：去掉未校验名，只留正式成品
        pending.unlink()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--work-dir", type=Path, default=WORK)
    parser.add_argument("--staging-dir", type=Path, default=None,
                        help="显式暂存根目录（如已挂载的外部卷）；挂载点仍在 --work-dir，避免嵌套挂载")
    parser.add_argument("--staging-volume", type=Path, default=None,
                        help="要求暂存所在的外部卷挂载点；暂存位置在 /Volumes/<卷> 下时自动取该卷")
    args = parser.parse_args()
    build_dmg(args.app, args.output, args.work_dir, args.staging_dir, args.staging_volume)
