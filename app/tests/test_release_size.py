import importlib.util
import os
from importlib.metadata import PackagePath
from pathlib import Path
from types import SimpleNamespace

import pytest

from pic_selecter import edition


@pytest.fixture
def builder():
    path = Path(__file__).resolve().parents[1] / "scripts/build_release.py"
    spec = importlib.util.spec_from_file_location("size_release", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_model_pack_keeps_references_and_deduplicates_only_identical_content(builder, tmp_path):
    source, target = tmp_path / "models", tmp_path / "packaged"
    (source / "snapshots").mkdir(parents=True)
    content = b"a" * 1_000_001
    (source / "weight.bin").write_bytes(content)
    (source / "duplicate.bin").write_bytes(content)
    (source / "different.bin").write_bytes(b"b" * len(content))
    (source / "snapshots/current.bin").symlink_to("../weight.bin")
    report = builder.copy_models(source, target)
    assert report["deduplicated_bytes"] == len(content)
    assert report["preserved_link_bytes"] == len(content)
    assert (target / "snapshots/current.bin").is_symlink()
    assert (target / "weight.bin").read_bytes() == content
    assert (target / "duplicate.bin").read_bytes() == content
    assert (target / "different.bin").read_bytes() != content
    assert sum(p.stat().st_size for p in target.rglob("*") if p.is_file() and not p.is_symlink()) == 2 * len(content)
    source.rename(tmp_path / "source-moved")
    target.rename(tmp_path / "app-moved")
    assert (tmp_path / "app-moved/snapshots/current.bin").read_bytes() == content


def test_model_pack_rejects_links_to_external_files(builder, tmp_path):
    source = tmp_path / "models"
    source.mkdir()
    outside = tmp_path / "private.bin"
    outside.write_bytes(b"private")
    (source / "weight.bin").symlink_to(outside)
    with pytest.raises(RuntimeError, match="目录之外"):
        builder.copy_models(source, tmp_path / "package")


def test_runtime_dependency_closure_keeps_extras_and_replaces_opencv(builder, tmp_path, monkeypatch):
    def distribution(name, requires=()):
        return SimpleNamespace(metadata={"Name": name}, version="1.0", requires=requires)
    installed = [distribution("pyiqa", ["pytest", "pre-commit", "ruff", "yapf", "fsspec[http]", "opencv-python"]),
                 distribution("fsspec", ["aiohttp; extra == 'http'", "not-installed; extra == 'dev'"]),
                 distribution("aiohttp"), distribution("opencv-contrib-python")]
    monkeypatch.setattr(builder.importlib.metadata, "distributions", lambda **kwargs: installed)
    result = builder.runtime_distributions(tmp_path, ["pyiqa"])
    assert set(result) == {"pyiqa", "fsspec", "aiohttp", "opencv-contrib-python"}
    installed[1].requires = ["missing>=2"]
    with pytest.raises(RuntimeError, match="依赖缺失"):
        builder.runtime_distributions(tmp_path, ["pyiqa"])


def test_runtime_dependency_closure_rejects_incompatible_versions(builder, tmp_path, monkeypatch):
    item = SimpleNamespace(metadata={"Name": "package"}, version="1.0", requires=[])
    monkeypatch.setattr(builder.importlib.metadata, "distributions", lambda **kwargs: [item])
    with pytest.raises(RuntimeError, match="版本不兼容"):
        builder.runtime_distributions(tmp_path, ["package>=2"])


def test_runtime_package_copy_uses_owned_files_including_native_libraries(builder, tmp_path, monkeypatch):
    source, target = tmp_path / "site-packages", tmp_path / "runtime"
    paths = ["product/__init__.py", "product.libs/native.dylib", "product-1.dist-info/METADATA",
             "pip/__init__.py", "_pytest/__init__.py", "product/direct_url.json"]
    for name in paths:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("test")
    item = SimpleNamespace(files=[PackagePath(name) for name in paths[:3]], metadata={"Name": "product"})
    monkeypatch.setattr(builder, "runtime_distributions", lambda sites: {"product": item})
    builder.copy_runtime_packages(source, target)
    assert (target / "product.libs/native.dylib").is_file()
    assert (target / "product-1.dist-info/METADATA").is_file()
    assert not (target / "pip").exists() and not (target / "_pytest").exists()
    assert not (target / "product/direct_url.json").exists()


def test_first_run_model_seeding_preserves_links_and_replaces_partial_copies(tmp_path, monkeypatch):
    root, data = tmp_path / "backend", tmp_path / "data"
    (root / "models/snapshots").mkdir(parents=True)
    (root / "models/weight.bin").write_bytes(b"weights")
    (root / "models/snapshots/current.bin").symlink_to("../weight.bin")
    (data / "models/snapshots").mkdir(parents=True)
    (data / "models/snapshots/current.bin").write_bytes(b"weights")
    monkeypatch.setattr(edition, "PACKAGED", True)
    monkeypatch.setattr(edition, "ROOT", root)
    monkeypatch.setattr(edition, "DATA", data)
    assert edition.model_directory() == data / "models"
    snapshot = data / "models/snapshots/current.bin"
    assert snapshot.is_symlink() and os.readlink(snapshot) == "../weight.bin"
    assert snapshot.read_bytes() == b"weights"
    assert (data / "models/.bundled-models-ready").is_file()
    assert not list((data / "models").rglob("*.tmp"))
