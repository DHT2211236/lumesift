"""DMG 显式暂存：路径边界、按文件系统分别核对空间、挂载点不嵌套在暂存卷内、断连后可在新子目录重跑；
G3 起：交付文件（含 verification.json）及其悬空链接不被覆盖，明确要求外部卷时未挂载／同路径残留／中途掉盘均不回写本机。
不调用真实 hdiutil／codesign／ditto：用记录命令的假 subprocess 代替，只验证 build_dmg 的决策与顺序。
挂载状态与设备号在本文件中是模拟的；真实挂载见 handoff 下的 Linux tmpfs 探针，SMB／APFS／macOS 需本机验收。"""
import importlib
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
from types import SimpleNamespace

import pytest

GIB = 1024**3
REAL_STATVFS = os.statvfs


def readonly_statvfs(path):
    """只把挂载标志改为只读，其余字段沿用真实值（disk_usage 也走 statvfs）。"""
    real = REAL_STATVFS(path)
    fields = {name: getattr(real, name) for name in dir(real) if name.startswith("f_")}
    return SimpleNamespace(**{**fields, "f_flag": os.ST_RDONLY})


class _Done:
    """G6：build_dmg 经 _spawn（Popen）启动工具；本文件的假工具仍写成 subprocess.run 形式，由此适配。"""

    def __init__(self, returncode, stdout):
        self.returncode, self.stdout = returncode, stdout

    def communicate(self, timeout=None):
        return self.stdout, None

    def kill(self):
        pass


def run_backed_spawn(module):
    def spawn(command, env, handle, capture):
        # 与真实子进程一样在暂存句柄内解析相对路径：进入句柄执行假工具，再回到原目录
        back = os.open(".", os.O_RDONLY)
        try:
            os.fchdir(handle)
            result = module.subprocess.run(command, env=env, check=True, capture_output=capture)
        except subprocess.CalledProcessError as error:
            return _Done(error.returncode, None)
        finally:
            os.fchdir(back)
            os.close(back)
        return _Done(0, getattr(result, "stdout", None))
    return spawn


REAL_SPAWN = {}


@pytest.fixture
def dmg(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    module = importlib.import_module("build_dmg")
    monkeypatch.setattr(module, "ROOT", tmp_path.resolve() / "project/source")
    REAL_SPAWN["spawn"] = module._spawn
    monkeypatch.setattr(module, "_spawn", run_backed_spawn(module))
    return module


def make_app(dmg, folder):
    app = folder / dmg.APP_BUNDLE_NAME
    (app / "Contents/MacOS").mkdir(parents=True)
    (app / "Contents/MacOS/LumeSift").write_bytes(b"x" * 1000)
    with (app / "Contents/Info.plist").open("wb") as stream:
        plistlib.dump({"CFBundleName": dmg.PRODUCT_NAME, "CFBundleDisplayName": dmg.DISPLAY_NAME,
                       "CFBundleIdentifier": "app.shiguang.desktop", "CFBundleShortVersionString": "2.4.0",
                       "CFBundleVersion": "2400", "LSMinimumSystemVersion": dmg.MINIMUM_SYSTEM}, stream)
    return app


class FakeTools:
    """按命令名模拟 ditto／hdiutil／diskutil；fail_on 指定在哪条命令上模拟外部卷断开。"""

    def __init__(self, dmg, fail_on=None, before=None):
        self.dmg, self.fail_on, self.calls, self.before = dmg, fail_on, [], before

    def __call__(self, command, env=None, check=False, capture_output=False):
        self.calls.append((list(command), dict(env or {})))
        name = command[0] + (" " + command[1] if command[0] == "hdiutil" else "")
        if self.before:  # 在该命令真正执行前插入外部事件（掉盘、他人放入文件等）
            self.before(name, list(command), sum(1 for c, _ in self.calls if c[0] == command[0]))
        if name == self.fail_on:
            raise subprocess.CalledProcessError(1, command)
        stdout = b""
        if command[0] == "ditto":
            shutil.copytree(command[1], command[2], symlinks=True)
        elif name == "hdiutil create":
            Path(command[-1]).write_bytes(b"fake dmg")
        elif name == "hdiutil imageinfo":
            stdout = plistlib.dumps({"Format": "UDZO"})
        elif name == "hdiutil attach":
            mount = Path(command[command.index("-mountpoint") + 1])
            source = next(Path(e["TMPDIR"]).parent / "staging" for _, e in self.calls if "TMPDIR" in e)
            for item in source.iterdir():
                if item.is_symlink():
                    (mount / item.name).symlink_to(os.readlink(item))
                else:
                    shutil.copytree(item, mount / item.name)
        elif name == "hdiutil detach":  # 卸载后挂载点只剩空目录
            for item in Path(command[2]).iterdir():
                item.unlink() if item.is_symlink() else shutil.rmtree(item)
        elif command[0] == "diskutil":
            stdout = plistlib.dumps({"VolumeName": self.dmg.PRODUCT_NAME})
        return SimpleNamespace(stdout=stdout, returncode=0)

    def names(self):
        return [c[0] + (" " + c[1] if c[0] == "hdiutil" else "") for c, _ in self.calls]

    def args(self, name):
        return next(c for c, _ in self.calls if (c[0] + (" " + c[1] if c[0] == "hdiutil" else "")) == name)


@pytest.fixture
def tools(dmg, monkeypatch):
    fake = FakeTools(dmg)
    monkeypatch.setattr(dmg.subprocess, "run", fake)
    monkeypatch.setattr(dmg, "verify_signature", lambda app: None)
    monkeypatch.setattr(dmg, "audit_native_code", lambda app: [])
    monkeypatch.setattr(dmg.os, "statvfs", readonly_statvfs)
    return fake


@pytest.fixture
def layout(dmg, tmp_path):
    tmp_path = tmp_path.resolve()
    project = tmp_path / "project"
    for name in ("outputs", "work", "source"):
        (project / name).mkdir(parents=True, exist_ok=True)
    external = tmp_path / "Volumes/LumeSiftStage"
    external.mkdir(parents=True)  # 代表已挂载的外部暂存卷
    return SimpleNamespace(project=project, app=make_app(dmg, project / "work/build"), output=project / "outputs/release",
                           work=project / "work/dmg", external=external)


def test_explicit_staging_keeps_mount_in_work_and_scratch_on_external(dmg, tools, layout):
    report = dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    run = Path(report["staging_dir"])
    assert run.parent == layout.external and run.name.startswith("lumesift-dmg-")
    assert Path(report["mount_point"]) == layout.work / "mounted"
    attach = tools.args("hdiutil attach")
    assert attach[attach.index("-mountpoint") + 1] == str(layout.work / "mounted")
    assert not (layout.work / "mounted").resolve().is_relative_to(layout.external)
    create = tools.args("hdiutil create")
    assert create[create.index("-srcfolder") + 1] == str(run / "staging")
    pending = Path(create[-1])  # G5：生成与校验只用未校验名，提交后才出现正式名
    assert pending.parent == layout.output and pending.name.startswith("LumeSift-2.4.0-macOS-arm64.unverified-")
    assert not pending.exists() and (layout.output / "LumeSift-2.4.0-macOS-arm64.dmg").read_bytes() == b"fake dmg"
    assert all(env["TMPDIR"] == str(run / "tmp") for _, env in tools.calls)
    # G6：两次 ditto 的目标都是相对本次暂存句柄的路径，不再出现指向暂存卷的绝对路径
    assert tools.args("ditto")[2] == "staging/" + dmg.APP_BUNDLE_NAME
    assert [c for c, _ in tools.calls if c[0] == "ditto"][1][2] == "copied/" + dmg.APP_BUNDLE_NAME
    assert (run / "copied" / dmg.APP_BUNDLE_NAME).is_dir() and (run / "staging" / "Applications").is_symlink()
    assert tools.names()[-1] == "hdiutil detach"
    assert not (layout.work / "staging").exists() and not (layout.work / "copied").exists()
    assert (layout.output / "SHA256SUMS").read_text().endswith("LumeSift-2.4.0-macOS-arm64.dmg\n")
    assert report["space_checks"]


def test_default_staging_is_unchanged_without_option(dmg, tools, layout):
    report = dmg.build_dmg(layout.app, layout.output, layout.work)
    assert Path(report["staging_dir"]) == layout.work
    create = tools.args("hdiutil create")
    assert create[create.index("-srcfolder") + 1] == str(layout.work / "staging")
    assert all(env["TMPDIR"] == str(layout.work / "tmp") for _, env in tools.calls)


@pytest.mark.parametrize("case,reason", [
    ("relative", "绝对路径"),
    ("missing", "不存在或不是目录"),
    ("symlink", "符号链接"),
    ("project_source", "只能位于 work/"),
    ("work_dir_itself", "互相包含"),
    ("inside_output", "互相包含"),
    ("output_in_source_tree", "只能位于 work/"),
    ("contains_app", "互相包含"),
])
def test_explicit_staging_boundaries(dmg, tools, layout, tmp_path, case, reason):
    tmp_path = tmp_path.resolve()
    layout.output.mkdir(parents=True)
    layout.work.mkdir(parents=True)
    targets = {
        "relative": Path("Volumes/LumeSiftStage"),
        "missing": tmp_path / "Volumes/absent",
        "symlink": tmp_path / "linked-stage",
        "project_source": layout.project / "source",
        "work_dir_itself": layout.work,
        "inside_output": layout.project / "work/out",
        "output_in_source_tree": layout.output,
        "contains_app": layout.project / "work",
    }
    (tmp_path / "linked-stage").symlink_to(layout.external)
    output = layout.project / "work/out" if case == "inside_output" else layout.output
    output.mkdir(parents=True, exist_ok=True)
    before = sorted(p for p in tmp_path.rglob("*"))
    with pytest.raises(SystemExit, match=reason):
        dmg.build_dmg(layout.app, output, layout.work, targets[case])
    assert sorted(p for p in tmp_path.rglob("*")) == before
    assert tools.calls == []


def test_space_is_checked_per_filesystem(dmg, tools, layout, monkeypatch):
    """复现本机条件：项目所在本地卷约 6 GiB，外部暂存卷充足，App 约 3.3 GiB。"""
    size = int(3.3 * GIB)
    monkeypatch.setattr(dmg, "payload_bytes", lambda app: size)
    def usage(path):
        external = Path(path).resolve().is_relative_to(layout.external)
        return SimpleNamespace(free=(200 if external else 6) * GIB)

    monkeypatch.setattr(dmg, "device", lambda path: 2 if path.resolve().is_relative_to(layout.external) else 1)
    monkeypatch.setattr(dmg.shutil, "disk_usage", usage)
    with pytest.raises(SystemExit, match="空间不足") as error:
        dmg.build_dmg(layout.app, layout.output, layout.work)
    assert "14.2 GiB" in str(error.value) and "可用 6.0 GiB" in str(error.value)
    assert tools.calls == []
    report = dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    checks = {len(c["paths"]): c for c in report["space_checks"]}
    assert checks[3]["required_bytes"] == 3 * size + GIB and checks[3]["free_bytes"] == 200 * GIB
    assert checks[2]["required_bytes"] == size + GIB and checks[2]["free_bytes"] == 6 * GIB


def test_external_space_shortage_is_reported_for_staging_paths(dmg, tools, layout, monkeypatch):
    monkeypatch.setattr(dmg, "payload_bytes", lambda app: 2 * GIB)
    monkeypatch.setattr(dmg.shutil, "disk_usage", lambda path: SimpleNamespace(
        free=GIB if Path(path).resolve().is_relative_to(layout.external) else 500 * GIB))
    monkeypatch.setattr(dmg, "device", lambda path: 2 if path.resolve().is_relative_to(layout.external) else 1)
    with pytest.raises(SystemExit, match="空间不足.*LumeSiftStage"):
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    assert tools.calls == []


@pytest.mark.parametrize("step", ["ditto", "hdiutil create", "hdiutil attach", "diskutil"])
def test_disconnect_keeps_evidence_detaches_and_allows_new_run(dmg, layout, monkeypatch, step):
    monkeypatch.setattr(dmg, "verify_signature", lambda app: None)
    monkeypatch.setattr(dmg, "audit_native_code", lambda app: [])
    monkeypatch.setattr(dmg.os, "statvfs", readonly_statvfs)
    broken = FakeTools(dmg, fail_on=step)
    monkeypatch.setattr(dmg.subprocess, "run", broken)
    with pytest.raises(subprocess.CalledProcessError):
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    first = list(layout.external.iterdir())
    assert len(first) == 1
    attached = "hdiutil attach" in broken.names() and step != "hdiutil attach"
    assert ("hdiutil detach" in broken.names()) == attached
    assert not (layout.output / "SHA256SUMS").exists()
    # G5：失败后正式名从不出现；已写出的镜像留在未校验名下供定位，不挡重跑，无需人工移走
    assert not (layout.output / "LumeSift-2.4.0-macOS-arm64.dmg").exists()
    kept = sorted(layout.output.glob("*.unverified-*.dmg"))
    assert len(kept) == (0 if step in ("ditto", "hdiutil create") else 1)  # 假 create 失败时不写出镜像
    if (layout.work / "mounted").exists():
        (layout.work / "mounted").rmdir()
    good = FakeTools(dmg)
    monkeypatch.setattr(dmg.subprocess, "run", good)
    report = dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    assert first[0].exists() and Path(report["staging_dir"]) != first[0]
    assert (layout.output / "SHA256SUMS").exists()
    assert sorted(layout.output.glob("*.unverified-*.dmg")) == kept  # 旧的未校验镜像保留，新运行不碰它


# ---- G3：交付文件不可覆盖（含悬空符号链接） ----

def snapshot(root):
    return sorted((str(p), p.is_symlink(), os.readlink(p) if p.is_symlink() else None,
                   p.read_bytes() if p.is_file() and not p.is_symlink() else None) for p in root.rglob("*"))


def plant(path, kind, tmp_path):
    path.parent.mkdir(parents=True, exist_ok=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    if kind == "file":
        path.write_text("旧的验证记录", encoding="utf-8")
    elif kind == "directory":
        path.mkdir()
    elif kind == "dangling_symlink":
        path.symlink_to(elsewhere / ("target-of-" + path.name))
    elif kind == "symlink_to_file":
        (elsewhere / "kept.txt").write_text("不应被改写", encoding="utf-8")
        path.symlink_to(elsewhere / "kept.txt")
    return elsewhere


@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("kind", ["file", "directory", "dangling_symlink", "symlink_to_file"])
def test_existing_verification_json_is_never_overwritten(dmg, tools, layout, tmp_path, kind, staged):
    tmp_path = tmp_path.resolve()
    elsewhere = plant(layout.work / "verification.json", kind, tmp_path)
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit, match="拒绝覆盖.*verification.json"):
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external if staged else None)
    assert snapshot(tmp_path) == before  # 没有新子目录、没写任何文件、链接目标未被创建
    assert not (elsewhere / "target-of-verification.json").exists()
    assert tools.calls == []


@pytest.mark.parametrize("name", ["SHA256SUMS", "安装与验证.md", "LumeSift-2.4.0-macOS-arm64.dmg"])
def test_dangling_symlink_output_is_refused(dmg, tools, layout, tmp_path, name):
    tmp_path = tmp_path.resolve()
    elsewhere = plant(layout.output / name, "dangling_symlink", tmp_path)
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit, match="拒绝覆盖"):
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    assert snapshot(tmp_path) == before and not (elsewhere / ("target-of-" + name)).exists()
    assert tools.calls == []


@pytest.mark.parametrize("name", ["verification.json", "SHA256SUMS", "安装与验证.md"])
def test_link_planted_during_run_blocks_every_final_write(dmg, layout, monkeypatch, tmp_path, name):
    """运行中途（镜像已生成后）有人在目标位置放了悬空链接：一个交付文件都不写，也不写穿链接。"""
    tmp_path = tmp_path.resolve()
    monkeypatch.setattr(dmg, "verify_signature", lambda app: None)
    monkeypatch.setattr(dmg, "audit_native_code", lambda app: [])
    monkeypatch.setattr(dmg.os, "statvfs", readonly_statvfs)
    target = (layout.work if name == "verification.json" else layout.output) / name

    def intrude(step, command, count):
        if step == "hdiutil verify":
            plant(target, "dangling_symlink", tmp_path)

    monkeypatch.setattr(dmg.subprocess, "run", FakeTools(dmg, before=intrude))
    with pytest.raises(SystemExit, match="拒绝覆盖"):
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    assert target.is_symlink() and not (tmp_path / "elsewhere" / ("target-of-" + name)).exists()
    for final in (layout.work / "verification.json", layout.output / "SHA256SUMS", layout.output / "安装与验证.md"):
        assert final == target or not (final.exists() or final.is_symlink())


@pytest.mark.parametrize("sub", ["tmp", "copied"])
def test_default_mode_refuses_symlinked_scratch_subdirs(dmg, tools, layout, tmp_path, sub):
    tmp_path = tmp_path.resolve()
    plant(layout.work / sub, "dangling_symlink", tmp_path)
    with pytest.raises(SystemExit, match="符号链接"):
        dmg.build_dmg(layout.app, layout.output, layout.work)
    assert tools.calls == []


# ---- G3：明确要求外部卷 ----

class Mounts:
    """模拟挂载表：mounted 里的卷 ismount 为真、设备号为 2；卸载后同路径只剩本机目录（设备号 1）。"""

    def __init__(self, dmg, monkeypatch, *volumes):
        self.mounted = set(volumes)
        monkeypatch.setattr(dmg.os.path, "ismount", lambda path: Path(path) in self.mounted)
        monkeypatch.setattr(dmg, "device", self.device)

    def device(self, path):
        path = Path(path).resolve()
        return 2 if any(path.is_relative_to(v) for v in self.mounted) else 1


@pytest.fixture
def volume(dmg, layout, monkeypatch):
    (layout.external / "a7rm5").mkdir()
    return Mounts(dmg, monkeypatch, layout.external)


def test_required_volume_success_records_guard(dmg, tools, layout, volume):
    report = dmg.build_dmg(layout.app, layout.output, layout.work, layout.external / "a7rm5", layout.external)
    assert Path(report["staging_dir"]).parent == layout.external / "a7rm5"
    assert report["staging_volume"]["path"] == str(layout.external)
    assert report["staging_volume"]["device"] == 2 and report["staging_volume"]["mount_checks"] >= 15
    assert (layout.work / "verification.json").exists() and (layout.output / "SHA256SUMS").exists()


@pytest.mark.parametrize("case,reason", [
    ("absent", "未挂载.*不存在"),
    ("leftover_local_dir", "未挂载.*本机目录"),
    ("same_filesystem", "同一文件系统"),
    ("outside_volume", "不在要求的外部卷内"),
    ("nested_other_fs", "其他文件系统"),
])
def test_required_volume_refuses_without_writing(dmg, tools, layout, volume, tmp_path, monkeypatch, case, reason):
    tmp_path = tmp_path.resolve()
    staging = layout.external / "a7rm5"
    if case == "absent":
        shutil.rmtree(layout.external)
        volume.mounted.clear()
    elif case == "leftover_local_dir":  # 同路径还有本机目录（含子目录），但卷没挂
        volume.mounted.clear()
    elif case == "same_filesystem":
        monkeypatch.setattr(dmg, "device", lambda path: 1)
    elif case == "outside_volume":
        staging = tmp_path / "elsewhere-stage"
        staging.mkdir()
    elif case == "nested_other_fs":
        monkeypatch.setattr(dmg, "device", lambda path: 3 if Path(path).resolve().is_relative_to(staging) else
                            volume.device(path))
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit, match=reason):
        dmg.build_dmg(layout.app, layout.output, layout.work, staging, layout.external)
    assert snapshot(tmp_path) == before
    assert tools.calls == []


@pytest.mark.parametrize("mounted", [False, True])
def test_volumes_path_requires_mount_without_flag(dmg, tools, layout, volume, monkeypatch, tmp_path, mounted):
    """只给 --staging-dir /Volumes/<卷>/… 也视为明确要求外部卷。"""
    monkeypatch.setattr(dmg, "VOLUMES", tmp_path.resolve() / "Volumes")
    if not mounted:
        volume.mounted.clear()
        before = snapshot(tmp_path.resolve())
        with pytest.raises(SystemExit, match="未挂载.*本机目录"):
            dmg.build_dmg(layout.app, layout.output, layout.work, layout.external / "a7rm5")
        assert snapshot(tmp_path.resolve()) == before and tools.calls == []
    else:
        report = dmg.build_dmg(layout.app, layout.output, layout.work, layout.external / "a7rm5")
        assert report["staging_volume"]["path"] == str(layout.external)


def test_staging_volume_requires_staging_dir(dmg, tools, layout):
    with pytest.raises(SystemExit, match="--staging-volume"):
        dmg.build_dmg(layout.app, layout.output, layout.work, None, layout.external)
    assert tools.calls == []


@pytest.mark.parametrize("behaviour", ["tool_succeeds_silently", "tool_fails", "tool_raises_oserror"])
@pytest.mark.parametrize("step,nth", [("ditto", 1), ("hdiutil create", 1), ("hdiutil verify", 1),
                                      ("hdiutil attach", 1), ("diskutil", 1), ("ditto", 2)])
def test_volume_drop_mid_run_never_finishes_locally(dmg, layout, volume, monkeypatch, step, nth, behaviour):
    """执行途中掉盘：最坏情况是工具在同路径重建目录、写到本机并返回成功。各种情况都必须停下并报掉盘，
    不写 verification.json／SHA256SUMS／安装说明；已挂载的镜像要卸载。"""
    monkeypatch.setattr(dmg, "verify_signature", lambda app: None)
    monkeypatch.setattr(dmg, "audit_native_code", lambda app: [])
    monkeypatch.setattr(dmg.os, "statvfs", readonly_statvfs)

    def hit(name, command, count):
        return name == step and (command[0] != "ditto" or count == nth)

    def drop(name, command, count):
        if hit(name, command, count):
            volume.mounted.clear()
            if behaviour == "tool_succeeds_silently" and command[0] == "ditto":
                Path(command[2]).parent.mkdir(parents=True, exist_ok=True)  # 模拟工具在本机重建路径
            elif behaviour == "tool_fails":
                raise subprocess.CalledProcessError(1, command)
            elif behaviour == "tool_raises_oserror":
                raise FileNotFoundError(2, "No such file or directory", command[-1])

    fake = FakeTools(dmg, before=drop)
    monkeypatch.setattr(dmg.subprocess, "run", fake)
    label = {("ditto", 1): "复制暂存副本", ("hdiutil create", 1): "生成镜像", ("hdiutil verify", 1): "校验镜像",
             ("hdiutil attach", 1): "只读挂载", ("diskutil", 1): "读取卷信息", ("ditto", 2): "复制挂载副本"}[(step, nth)]
    with pytest.raises(RuntimeError, match=f"外部暂存卷在「{label}(后|失败后)」时断开"):  # 报出掉盘发生在哪一步
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external / "a7rm5", layout.external)
    for final in (layout.work / "verification.json", layout.output / "SHA256SUMS", layout.output / "安装与验证.md",
                  layout.output / "LumeSift-2.4.0-macOS-arm64.dmg"):
        assert not final.exists()  # G5：含正式名 DMG
    attached = "hdiutil attach" in fake.names() and not (step == "hdiutil attach" and behaviour != "tool_succeeds_silently")
    assert ("hdiutil detach" in fake.names()) == attached


# ---- G5：失败或掉盘后不以正式名留下未校验镜像；提交不覆盖；可安全重跑 ----

OFFICIAL = "LumeSift-2.4.0-macOS-arm64.dmg"


def base_patches(dmg, monkeypatch):
    monkeypatch.setattr(dmg, "verify_signature", lambda app: None)
    monkeypatch.setattr(dmg, "audit_native_code", lambda app: [])
    monkeypatch.setattr(dmg.os, "statvfs", readonly_statvfs)


def test_drop_right_after_hdiutil_create_leaves_no_official_image_and_rerun_works(dmg, layout, volume, monkeypatch, capsys):
    """本机复现：hdiutil create 成功返回后、脚本下一次检查前卸载暂存卷。"""
    base_patches(dmg, monkeypatch)

    class DropAfterCreate(FakeTools):
        def __call__(self, command, env=None, check=False, capture_output=False):
            result = FakeTools.__call__(self, command, env, check, capture_output)
            if command[:2] == ["hdiutil", "create"]:
                volume.mounted.clear()  # 镜像已写出、工具已成功返回
            return result

    monkeypatch.setattr(dmg.subprocess, "run", DropAfterCreate(dmg))
    with pytest.raises(RuntimeError, match="外部暂存卷在「生成镜像后」时断开") as error:
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external / "a7rm5", layout.external)
    kept = sorted(layout.output.glob("*.unverified-*.dmg"))
    assert len(kept) == 1 and kept[0].read_bytes() == b"fake dmg"
    assert not (layout.output / OFFICIAL).exists() and not (layout.output / "SHA256SUMS").exists()
    assert not (layout.work / "verification.json").exists() and not (layout.output / "安装与验证.md").exists()
    assert str(kept[0]) in "".join(getattr(error.value, "__notes__", []))
    assert str(kept[0]) in capsys.readouterr().err
    volume.mounted.add(layout.external)  # 卷恢复后直接重跑，不需要人工移走任何文件
    if (layout.work / "mounted").exists():
        (layout.work / "mounted").rmdir()
    monkeypatch.setattr(dmg.subprocess, "run", FakeTools(dmg))
    report = dmg.build_dmg(layout.app, layout.output, layout.work, layout.external / "a7rm5", layout.external)
    assert (layout.output / OFFICIAL).exists() and report["sha256"]
    assert sorted(layout.output.glob("*.unverified-*.dmg")) == kept  # 故障现场仍保留


def test_existing_official_image_is_refused_and_untouched(dmg, tools, layout):
    layout.output.mkdir(parents=True)
    (layout.output / OFFICIAL).write_bytes(b"released")
    with pytest.raises(SystemExit, match="拒绝覆盖.*" + OFFICIAL):
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    assert (layout.output / OFFICIAL).read_bytes() == b"released" and tools.calls == []
    assert not list(layout.output.glob("*.unverified-*"))


@pytest.mark.parametrize("link_supported", [True, False])
def test_official_name_taken_during_run_is_not_overwritten(dmg, layout, monkeypatch, link_supported):
    base_patches(dmg, monkeypatch)
    if not link_supported:  # 如部分 SMB：硬链接不可用，改走不覆盖改名
        monkeypatch.setattr(dmg.os, "link", lambda a, b: (_ for _ in ()).throw(PermissionError(1, "no hardlinks")))
    tools_seen = []

    def intrude(step, command, count):
        tools_seen.append(step)
        if step == "hdiutil detach":
            (layout.output / OFFICIAL).write_bytes(b"someone else")

    monkeypatch.setattr(dmg.subprocess, "run", FakeTools(dmg, before=intrude))
    with pytest.raises(SystemExit, match="拒绝覆盖"):
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    assert (layout.output / OFFICIAL).read_bytes() == b"someone else"
    assert len(list(layout.output.glob("*.unverified-*.dmg"))) == 1


@pytest.mark.parametrize("link_supported", [True, False])
def test_commit_image_never_clobbers(dmg, tmp_path, monkeypatch, link_supported):
    if not link_supported:
        monkeypatch.setattr(dmg.os, "link", lambda a, b: (_ for _ in ()).throw(OSError(45, "Operation not supported")))
    pending, final = tmp_path / "x.unverified-1.dmg", tmp_path / "x.dmg"
    pending.write_bytes(b"new")
    final.write_bytes(b"old")
    with pytest.raises(SystemExit, match="拒绝覆盖"):
        dmg.commit_image(pending, final)
    assert final.read_bytes() == b"old" and pending.read_bytes() == b"new"
    final.unlink()
    rollback = dmg.commit_image(pending, final)
    assert final.read_bytes() == b"new" and pending.exists() == link_supported
    rollback()
    assert not final.exists() and pending.read_bytes() == b"new"


@pytest.mark.parametrize("link_supported", [True, False])
@pytest.mark.parametrize("failing", ["SHA256SUMS", "安装与验证.md"])
def test_report_failure_after_commit_rolls_back_to_unverified_name(dmg, layout, monkeypatch, link_supported, failing):
    base_patches(dmg, monkeypatch)
    monkeypatch.setattr(dmg.subprocess, "run", FakeTools(dmg))
    if not link_supported:
        monkeypatch.setattr(dmg.os, "link", lambda a, b: (_ for _ in ()).throw(PermissionError(1, "no hardlinks")))
    real = dmg.write_new

    def write(path, text):
        if path.name == failing:
            raise OSError(5, "Input/output error", str(path))
        real(path, text)

    monkeypatch.setattr(dmg, "write_new", write)
    with pytest.raises(OSError, match="Input/output error"):
        dmg.build_dmg(layout.app, layout.output, layout.work, layout.external)
    assert not (layout.output / OFFICIAL).exists()
    assert not (layout.work / "verification.json").exists() and not (layout.output / "SHA256SUMS").exists()
    assert [p.read_bytes() for p in layout.output.glob("*.unverified-*.dmg")] == [b"fake dmg"]


# ---- G6：真实子进程。G5-NATIVE-0701：第二次 ditto 运行中 APFS 被强制推出，恢复后的 ditto 在本机同路径重建整包 ----
# 这里的子进程是真实的（/bin/sh 脚本冒充 ditto），掉盘仍由 Mounts 模拟；真实卸载见 handoff/cp21-g6 的 tmpfs 探针。

FAKE_DITTO = """#!/bin/sh
mkdir -p "$2" && cp -R "$1"/. "$2"/ || exit 1
case "$2" in copied/*)
  if [ -n "$FAKE_DITTO_HOLD" ]; then touch "$2/.started"; sleep 4; touch "$2/.resumed"; fi;;
esac
"""


def install_fake_ditto(tmp_path, monkeypatch):
    folder = tmp_path / "fake-bin"
    folder.mkdir()
    (folder / "ditto").write_text(FAKE_DITTO)
    (folder / "ditto").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")


def hybrid_spawn(dmg):
    backed = run_backed_spawn(dmg)
    return lambda command, env, handle, capture: (REAL_SPAWN["spawn"] if command[0] == "ditto" else backed)(
        command, env, handle, capture)


def test_spawn_resolves_relative_target_through_handle_not_path(dmg, tmp_path):
    """句柄层：打开句柄后原路径被换成另一个目录（相当于卷掉后同路径落到本机空挂载点），真实子进程仍写进原目录。"""
    run = tmp_path / "run"
    run.mkdir()
    handle = os.open(run, os.O_RDONLY)
    try:
        run.rename(tmp_path / "run-original")
        run.mkdir()  # 同路径上的「本机」目录
        process = REAL_SPAWN["spawn"](["/bin/sh", "-c", "mkdir -p copied/LumeSift.app && echo x > copied/LumeSift.app/f"],
                                      dict(os.environ), handle, False)
        assert process.wait(timeout=10) == 0
    finally:
        os.close(handle)
    assert (tmp_path / "run-original/copied/LumeSift.app/f").read_text() == "x\n"
    assert list(run.iterdir()) == []


def test_real_child_second_ditto_succeeds_through_handle(dmg, tools, layout, volume, tmp_path, monkeypatch):
    install_fake_ditto(tmp_path, monkeypatch)
    monkeypatch.setattr(dmg, "_spawn", hybrid_spawn(dmg))
    report = dmg.build_dmg(layout.app, layout.output, layout.work, layout.external / "a7rm5", layout.external)
    run = Path(report["staging_dir"])
    assert (run / "copied" / dmg.APP_BUNDLE_NAME / "Contents/Info.plist").exists()
    assert (layout.output / OFFICIAL).exists()


def test_drop_while_second_ditto_runs_kills_child_and_writes_nothing(dmg, tools, layout, volume, tmp_path, monkeypatch):
    """运行中掉盘：监视在子进程结束前发现断开，立即终止它；不等它「恢复」后继续写。"""
    import threading
    import time
    install_fake_ditto(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_DITTO_HOLD", "1")
    monkeypatch.setattr(dmg, "_spawn", hybrid_spawn(dmg))
    staging = layout.external / "a7rm5"

    def drop_when_target_exists():
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if list(staging.glob("lumesift-dmg-*/copied/*/.started")):
                volume.mounted.clear()
                return
            time.sleep(0.02)

    watcher = threading.Thread(target=drop_when_target_exists)
    watcher.start()
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="外部暂存卷在「复制挂载副本进行中」时断开"):
        dmg.build_dmg(layout.app, layout.output, layout.work, staging, layout.external)
    watcher.join()
    assert time.monotonic() - started < 3.5  # 没等到假 ditto 的 4 秒结束
    time.sleep(0.2)
    assert not list(staging.glob("lumesift-dmg-*/copied/*/.resumed"))  # 子进程已被终止，没有继续写
    assert "hdiutil detach" in tools.names()
    for final in (layout.work / "verification.json", layout.output / "SHA256SUMS", layout.output / "安装与验证.md",
                  layout.output / OFFICIAL):
        assert not final.exists()
    assert len(list(layout.output.glob("*.unverified-*.dmg"))) == 1


def test_real_child_failure_is_reported_as_called_process_error(dmg, tools, layout, tmp_path, monkeypatch):
    folder = tmp_path / "fake-bin"
    folder.mkdir()
    (folder / "ditto").write_text("#!/bin/sh\nexit 3\n")
    (folder / "ditto").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")
    monkeypatch.setattr(dmg, "_spawn", hybrid_spawn(dmg))
    with pytest.raises(subprocess.CalledProcessError) as error:
        dmg.build_dmg(layout.app, layout.output, layout.work)
    assert error.value.returncode == 3
    assert not (layout.output / "SHA256SUMS").exists() and not (layout.output / OFFICIAL).exists()
