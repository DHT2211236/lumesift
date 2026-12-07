"""Offline checks for deployment metadata, sealing order and DMG verification."""
import importlib
import os
from pathlib import Path
import plistlib
import struct
from types import SimpleNamespace

import pytest


@pytest.fixture
def packaging(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return importlib.import_module("build_release"), importlib.import_module("build_dmg")


def native(minimum=14, cpu=0x100000c, binding=None):
    commands = [struct.pack("<IIIIII", 0x32, 24, 1, minimum << 16, 27 << 16, 0)]
    if binding:
        name = binding.encode() + b"\0"
        commands.append(struct.pack("<IIIIII", 0xc, 24 + len(name), 24, 0, 0, 0) + name)
    return struct.pack("<IIIIIIII", 0xfeedfacf, cpu, 0, 2, len(commands),
                       sum(map(len, commands)), 0, 0) + b"".join(commands)


@pytest.fixture
def bundle(tmp_path):
    app = tmp_path / "拾光.app"
    main = app / "Contents/MacOS/Shiguang"
    main.parent.mkdir(parents=True)
    main.write_bytes(native())
    with (app / "Contents/Info.plist").open("wb") as stream:
        plistlib.dump({"LSMinimumSystemVersion": "14.0"}, stream)
    (app / "Contents/Resources").mkdir()
    return app


def test_macho_uses_minos_not_sdk_and_reads_universal_slices(packaging, tmp_path):
    builder, _ = packaging
    arm, intel = native(), native(13, cpu=0x1000007)
    fat = struct.pack(">II", 0xcafebabe, 2)
    fat += struct.pack(">IIIII", 0x100000c, 0, 48, len(arm), 0)
    fat += struct.pack(">IIIII", 0x1000007, 0, 48 + len(arm), len(intel), 0)
    path = tmp_path / "universal"
    path.write_bytes(fat + arm + intel)
    assert [(item["architecture"], item["minimum"]) for item in builder.macho_slices(path)] == [
        ("arm64", "14.0.0"), ("x86_64", "13.0.0")]


def test_native_audit_accepts_older_arm_dependency(packaging, bundle):
    builder, _ = packaging
    dependency = bundle / "Contents/Resources/library.dylib"
    dependency.write_bytes(native(11))
    records = builder.audit_native_code(bundle)
    assert len(records) == 2 and records[1]["minimum"] == "11.0.0"


@pytest.mark.parametrize("contents,reason", [
    (native(15), "高于最低系统"),
    (native(14, cpu=0x1000007), "缺少 macOS arm64"),
    (native(binding="/opt/homebrew/lib/libprivate.dylib"), "绑定本机目录"),
])
def test_native_audit_rejects_incompatible_dependencies(packaging, bundle, contents, reason):
    builder, _ = packaging
    (bundle / "Contents/Resources/library.dylib").write_bytes(contents)
    with pytest.raises(RuntimeError, match=reason):
        builder.audit_native_code(bundle)


def test_native_audit_rejects_external_symlink(packaging, bundle, tmp_path):
    builder, _ = packaging
    (bundle / "Contents/Resources/outside").symlink_to(tmp_path)
    with pytest.raises(RuntimeError, match="外部依赖链接"):
        builder.audit_native_code(bundle)


def test_native_audit_rejects_plist_mismatch(packaging, bundle):
    builder, _ = packaging
    with (bundle / "Contents/Info.plist").open("wb") as stream:
        plistlib.dump({"LSMinimumSystemVersion": "12.0"}, stream)
    with pytest.raises(RuntimeError, match="Info.plist"):
        builder.audit_native_code(bundle)


def test_finalize_cleans_bytecode_then_signs_children_then_seals(packaging, bundle, monkeypatch):
    builder, _ = packaging
    cache = bundle / "Contents/Resources/__pycache__"
    cache.mkdir()
    (cache / "module.pyc").write_bytes(b"not for release")
    calls = []
    manifest = bundle / "Contents/Resources/release-manifest.json"
    main = bundle / "Contents/MacOS/Shiguang"
    main.chmod(0o444)

    def run(command, **kwargs):
        assert not cache.exists()
        assert main.stat().st_mode & 0o200
        if command[0] == "codesign" and command[-1] == str(bundle) and "--force" in command:
            assert manifest.exists()
        elif command[0] == "codesign" and "--force" in command:
            assert not manifest.exists()
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(builder.subprocess, "run", run)
    builder.finalize(bundle, {"notarized": False})
    assert calls[-2][-1] == str(bundle)
    assert calls[-1] == ["codesign", "--verify", "--deep", "--strict", str(bundle)]
    assert all("--deep" not in call for call in calls[:-1])


@pytest.mark.parametrize("readonly,shortcut,valid", [(False, True, False), (True, False, False), (True, True, True)])
def test_dmg_requires_readonly_mount_and_applications_link(packaging, tmp_path, monkeypatch, readonly, shortcut, valid):
    _, dmg = packaging
    mount = tmp_path / "mounted"
    mount.mkdir()
    (mount / "拾光.app").mkdir()
    (mount / "Applications").symlink_to("/Applications" if shortcut else "/tmp")
    monkeypatch.setattr(dmg.os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY if readonly else 0))
    verified = []
    monkeypatch.setattr(dmg, "verify_signature", verified.append)
    if valid:
        dmg.verify_payload(mount, "拾光.app")
        assert verified == [mount / "拾光.app"]
    else:
        with pytest.raises(RuntimeError):
            dmg.verify_payload(mount, "拾光.app")
        assert not verified


@pytest.mark.parametrize("number", [0, -1, "2.3", "２３０２"])
def test_build_rejects_invalid_build_number_before_copy(packaging, tmp_path, monkeypatch, number):
    builder, _ = packaging
    monkeypatch.setattr(builder.sys, "platform", "darwin")
    with pytest.raises(SystemExit, match="构建号必须为正整数"):
        builder.build(tmp_path / "new.app", build_number=number)
    assert not (tmp_path / "new.app").exists()


@pytest.mark.parametrize("folder", ["outputs", "work", "outside"])
def test_dmg_candidate_path_boundary(packaging, tmp_path, monkeypatch, folder):
    _, dmg = packaging
    monkeypatch.setattr(dmg, "ROOT", tmp_path / "source")
    app = tmp_path / folder / "LumeSift.app"
    if folder == "outside":
        with pytest.raises(SystemExit, match="仅封装项目"):
            dmg.build_dmg(app, tmp_path / folder, tmp_path / "work/staging")
    else:
        with pytest.raises(FileNotFoundError):
            dmg.build_dmg(app, tmp_path / folder, tmp_path / "work/staging")
        with pytest.raises(SystemExit, match="交付物必须位于项目"):
            dmg.build_dmg(app, tmp_path / "outside")


def test_release_brand_keeps_bundle_identity_and_uses_app_version_for_dmg(packaging):
    builder, dmg = packaging
    info = plistlib.loads((builder.ROOT / "desktop-shell-src/Info.plist").read_bytes())
    assert info["CFBundleIdentifier"] == "app.shiguang.desktop"
    assert info["CFBundleExecutable"] == "Shiguang"
    assert info["CFBundleDisplayName"] == "拾光 · LumeSift"
    version = info["CFBundleShortVersionString"]
    assert dmg.dmg_filename(info) == f"LumeSift-{version}-macOS-arm64.dmg"
    assert dmg.dmg_filename({**info, "CFBundleShortVersionString": "2.3.99"}) == "LumeSift-2.3.99-macOS-arm64.dmg"
    with pytest.raises(RuntimeError, match="身份"):
        dmg.dmg_filename({**info, "CFBundleIdentifier": "some.other.bundle"})
    with pytest.raises(RuntimeError, match="版本"):
        dmg.dmg_filename({**info, "CFBundleShortVersionString": "2.3.0-preview.1"})
    swift, _ = builder.release_shell((builder.ROOT / "desktop-shell-src/main.swift").read_text(), info)
    assert f"PRODUCT_DISPLAY_NAME + \" · 决定性的那一张 · {version} (build {info['CFBundleVersion']})\"" in swift
