import importlib.util
import json
from pathlib import Path

import pytest

from pic_selecter import edition, llm_config, public_errors, task_statistics, cache_cleanup


@pytest.mark.parametrize("raw,expected", [
    ('未找到 JSON: {"response":"private text"}', "模型返回格式"),
    ("Error code: 402 insufficient_quota", "余额或额度不足"),
    ("Error code: 401 invalid_api_key", "API Key 无效"),
    ("Error code: 429 too many requests", "等待后重试"),
    ("Connection timed out", "暂时无法连接"),
])
def test_public_errors_friendly_without_raw_payload(raw, expected):
    result = public_errors.user_message(raw)
    assert expected in result and "private text" not in result


def test_public_errors_redact_secrets_and_paths_without_changing_reasons():
    secret = "sk-exampleverylongapikey"
    raw = f"失败 /Users/private/source/app.py https://example.invalid/v1 Bearer {secret}"
    cleaned = public_errors.sanitize_errors({"error": raw, "pause_reason": raw, "reason": "左侧人物与背景有层次", "error_kind": "api_configuration"})
    assert secret not in cleaned["error"] and "/Users/" not in cleaned["error"] and "example.invalid" not in cleaned["error"]
    assert cleaned["pause_reason"] == cleaned["error"]
    assert cleaned["reason"] == "左侧人物与背景有层次" and cleaned["error_kind"] == "api_configuration"
    assert "余额" not in public_errors.user_message("insufficient image evidence")


def test_statistics_export_removes_nested_private_data():
    payload = {"settings": {"folder": "/Users/private/photos", "api_key": "secret"},
               "photos": [{"path": "/Users/private/photos/a.jpg", "identity": "/Users/private/photos/a.jpg:123", "data": {"connection_name": "Private Supplier"}}],
               "providers": [{"name": "Private Supplier", "base_url": "https://private.invalid"}],
               "errors": ["失败 /Users/private/source/app.py"]}
    out = task_statistics.export_report(payload)
    text = json.dumps(out)
    assert all(s not in text for s in ("/Users/", "Private Supplier", "private.invalid", "secret"))
    assert out["photos"][0]["path"] == "a.jpg"
    assert out["providers"][0]["name"] == out["photos"][0]["data"]["connection_name"]
    assert payload["settings"]["api_key"] == "secret"


def test_packaged_empty_settings_and_existing_settings_are_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr(edition, "PACKAGED", True)
    monkeypatch.setattr(llm_config, "CONFIG_FILE", tmp_path / "llm_provider.json")
    monkeypatch.delenv("ARK_BASE_URL", raising=False)
    assert llm_config.load_config() == {"provider": "custom", "base_url": "", "model": ""}
    llm_config.CONFIG_FILE.write_text(json.dumps({"provider": "custom", "base_url": "https://example.invalid/v1", "model": "existing"}))
    assert llm_config.load_config()["model"] == "existing"


def test_bundle_model_seeding_replaces_partial_files_and_never_writes_bundle(tmp_path, monkeypatch):
    root, data = tmp_path / "backend", tmp_path / "data"
    (root / "models").mkdir(parents=True)
    (root / "models/weights.bin").write_bytes(b"complete")
    (data / "models").mkdir(parents=True)
    (data / "models/weights.bin").write_bytes(b"bad")
    monkeypatch.setattr(edition, "PACKAGED", True)
    monkeypatch.setattr(edition, "ROOT", root)
    monkeypatch.setattr(edition, "DATA", data)
    assert edition.model_directory() == data / "models"
    assert (data / "models/weights.bin").read_bytes() == b"complete"
    assert (data / "models/.bundled-models-ready").exists()
    assert not (root / "models/.bundled-models-ready").exists()


def test_packaged_cache_cleanup_preserves_bundle_config_tasks(tmp_path):
    root, data = tmp_path / "backend", tmp_path / "data"
    root.mkdir(); data.mkdir()
    (root / "release.json").write_text("{}")
    protected = [root / "models/weights.bin", root / "model_assets/local_models/weights.bin",
                 data / "config/providers.json", data / "jobs_registry.json"]
    for path in protected:
        path.parent.mkdir(parents=True, exist_ok=True); path.write_text("keep")
    disposable = data / "model_runtime/temporary.bin"
    disposable.parent.mkdir(); disposable.write_text("remove")
    plan = cache_cleanup.inventory(data, root, include_models=True)
    assert cache_cleanup.clear(plan)["removed_files"] == 1
    assert not disposable.exists() and all(path.exists() for path in protected)


def test_release_copy_excludes_local_provenance_and_dereferences_assets(tmp_path):
    path = Path(__file__).resolve().parents[1] / "scripts/build_release.py"
    spec = importlib.util.spec_from_file_location("build_release", path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    for name in ("direct_url.json", "token", "trace.log", "module.py", ".agent_harnesses.json"):
        (source / name).write_text("test")
    (source / "link.py").symlink_to("module.py")
    module.copy_tree(source, target)
    assert sorted(p.name for p in target.iterdir()) == ["link.py", "module.py"]
    assert not (target / "link.py").is_symlink()
