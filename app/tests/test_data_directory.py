import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from pic_selecter import data_directory as directory


def put(root, name, value):
    directory.atomic_json(root / name, value)


def data(root, count=1):
    put(root, "jobs_registry.json", {"schema": 1, "jobs": [{"job_id": str(i)} for i in range(count)]})
    return root


def providers(*rows):
    return {"schema": 1, "connections": [{"id": ident, "api_key": key} for ident, key in rows]}


@pytest.mark.parametrize("selection", [".", "..", "../.."])
@pytest.mark.parametrize("source_name", ["app", "pianke-2.3"])
def test_select_data_project_or_workspace(tmp_path, selection, source_name):
    target = data(tmp_path / "workspace" / source_name / "var", 16)
    assert directory.locate(target / selection) == target


def test_empty_ambiguous_and_corrupt_locations_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        directory.locate(tmp_path)
    data(tmp_path)
    data(tmp_path / "var")
    with pytest.raises(ValueError, match="多个"):
        directory.locate(tmp_path)
    put(tmp_path / "var", "jobs_registry.json", {"jobs": "invalid"})
    with pytest.raises(ValueError, match="任务"):
        directory.locate(tmp_path / "var")


def test_workspace_with_old_and_new_sources_requires_explicit_data_directory(tmp_path):
    data(tmp_path / "app/var")
    data(tmp_path / "pianke-2.3/var")
    with pytest.raises(ValueError, match="多个"):
        directory.locate(tmp_path)


def test_merge_preserves_both_providers_nested_settings_and_tasks_and_can_rollback(tmp_path):
    current, target = data(tmp_path / "old", 0), data(tmp_path / "new", 16)
    put(current, "config/providers.json", providers(("same", "new-secret"), ("added", "added-secret")))
    put(target, "config/providers.json", providers(("same", "old-secret"), ("saved", "saved-secret")))
    put(current, "config/ui_preferences.json", {"controls": {"new": 1, "shared": 2}})
    put(target, "config/ui_preferences.json", {"controls": {"saved": 3, "shared": 0}})
    put(current, "config/new.json", {"value": 1})
    old_registry = (target / "jobs_registry.json").read_bytes()
    old_providers = directory.configs(target)["providers.json"]
    report = directory.inspect(current, target)
    assert report["tasks"] == 16 and report["providers"] == 3
    assert "secret" not in json.dumps(report)
    result = directory.apply(current, target, report["fingerprint"])
    merged = directory.configs(target)
    assert merged["ui_preferences.json"]["controls"] == {"new": 1, "shared": 2, "saved": 3}
    assert {row["id"]: row["api_key"] for row in merged["providers.json"]["connections"]} == {
        "same": "new-secret", "saved": "saved-secret", "added": "added-secret"}
    assert (target / "jobs_registry.json").read_bytes() == old_registry
    assert directory.configs(current)["providers.json"]["connections"][0]["api_key"] == "new-secret"
    assert (target / "config/providers.json").stat().st_mode & 0o777 == 0o600
    directory.rollback(target, result["backup"])
    assert directory.configs(target)["providers.json"] == old_providers
    assert not (target / "config/new.json").exists()


def test_changed_config_is_not_silently_overwritten(tmp_path):
    current, target = data(tmp_path / "old"), data(tmp_path / "new")
    report = directory.inspect(current, target)
    put(current, "config/ui_preferences.json", {"changed": True})
    with pytest.raises(ValueError, match="已变化"):
        directory.apply(current, target, report["fingerprint"])
    assert not (target / "directory_switch_backups").exists()


def test_same_api_with_regenerated_ids_is_not_enabled_twice(tmp_path):
    current, target = data(tmp_path / "old"), data(tmp_path / "new")
    put(current, "config/providers.json", providers(("new-id", "same-secret")))
    put(target, "config/providers.json", providers(("stable-id", "same-secret")))
    report = directory.inspect(current, target)
    assert report["providers"] == 1
    directory.apply(current, target, report["fingerprint"])
    assert directory.configs(target)["providers.json"]["connections"] == [{"id": "stable-id", "api_key": "same-secret"}]


def test_declining_merge_preserves_selected_settings_and_backs_up_current_sqlite(tmp_path):
    current, target = data(tmp_path / "old"), data(tmp_path / "new")
    put(current, "config/ui_preferences.json", {"current": True})
    put(target, "config/ui_preferences.json", {"selected": True})
    with sqlite3.connect(current / "config/api_budget.sqlite3") as db:
        db.execute("CREATE TABLE sample (value INTEGER)")
        db.execute("INSERT INTO sample VALUES (42)")
    report = directory.inspect(current, target)
    result = directory.apply(current, target, report["fingerprint"], merge=False)
    assert directory.configs(target)["ui_preferences.json"] == {"selected": True}
    backup = target / "directory_switch_backups" / result["backup"]
    with sqlite3.connect(backup / "current/config/api_budget.sqlite3") as db:
        assert db.execute("SELECT value FROM sample").fetchone()[0] == 42


def test_disk_full_during_merge_restores_previous_configs(tmp_path, monkeypatch):
    current, target = data(tmp_path / "old"), data(tmp_path / "new")
    for name in ("a.json", "b.json"):
        put(current, "config/" + name, {"value": "current"})
        put(target, "config/" + name, {"value": "saved"})
    original = directory.atomic_json
    def fail_once(path, value):
        if path == target / "config/b.json" and value["value"] == "current":
            raise OSError("disk full")
        return original(path, value)
    monkeypatch.setattr(directory, "atomic_json", fail_once)
    report = directory.inspect(current, target)
    with pytest.raises(OSError):
        directory.apply(current, target, report["fingerprint"])
    assert all(value == {"value": "saved"} for value in directory.configs(target).values())


def test_symlink_configs_and_path_traversal_rollback_rejected(tmp_path):
    current, target = data(tmp_path / "old"), data(tmp_path / "new")
    (target / "config").mkdir()
    put(current, "secret.json", {"api_key": "hidden"})
    (target / "config/keys.json").symlink_to(current / "secret.json")
    with pytest.raises(ValueError):
        directory.inspect(current, target)
    with pytest.raises(ValueError):
        directory.rollback(target, "../../outside")


def test_cli_runs_without_app_imports_and_does_not_emit_secrets(tmp_path):
    current, target = data(tmp_path / "old"), data(tmp_path / "new")
    put(current, "config/providers.json", providers(("one", "hidden-secret")))
    reply = subprocess.run([sys.executable, "-I", directory.__file__, "--current", str(current), "--target", str(target)],
                           capture_output=True, text=True, check=True)
    assert "hidden-secret" not in reply.stdout
    assert json.loads(reply.stdout)["tasks"] == 1
