"""Acceptance reads metadata; image-byte checks stay at the write boundary."""
import os
from pathlib import Path

import pytest

from pic_selecter import photo_cache, rating_decisions_v2 as ratings
from test_rating_backup_scope import task


@pytest.fixture
def raw(tmp_path, monkeypatch):
    return task(tmp_path, monkeypatch, ["photo.ARW", "photo.HIF"])


def accept_and_versions(state, group):
    result = ratings.accept(state, "use_ai", [])
    assert result["accepted"]
    return {ratings.photo_id(p): d["version"] for p, d in group.rating_decisions.items()}


@pytest.mark.parametrize("cached", [False, True])
def test_accept_never_hashes_originals_and_repeat_is_unchanged(raw, monkeypatch, cached):
    state, group, paths = raw
    expected = ratings.identities(state, paths[0])
    monkeypatch.setattr(photo_cache, "lookup", lambda *a, **kw: {"write_identities": expected} if cached else None)
    identity = ratings.identity
    def no_image_read(path):
        assert str(path) not in paths, "accept must not read whole image files"
        return identity(path)
    monkeypatch.setattr(ratings, "identity", no_image_read)
    first = ratings.accept(state, "use_ai", [])
    assert first["accepted"] == [ratings.photo_id(paths[0])]
    version = group.rating_decisions[paths[0]]["version"]
    assert ratings.accept(state, "use_ai", [])["unchanged"] == first["accepted"]
    assert group.rating_decisions[paths[0]]["version"] == version
    assert not Path(paths[0]).with_suffix(".xmp").exists()


def test_uncached_accept_can_write_then_undo_and_write_again(raw, monkeypatch):
    state, group, paths = raw
    monkeypatch.setattr(photo_cache, "lookup", lambda *a, **kw: None)
    versions = accept_and_versions(state, group)
    assert group.rating_decisions[paths[0]]["file_identities"] is None
    assert not ratings.write(state, lambda _: None, versions)["failed"]
    assert ratings.read_rating(paths[0]) == 4
    assert not ratings.undo(state, lambda _: None)["failed"]
    assert not ratings.write(state, lambda _: None, versions)["failed"]


@pytest.mark.parametrize("which", ["main", "companion", "sidecar"])
@pytest.mark.parametrize("cached", [False, True])
def test_external_change_blocks_write_without_touching_files(raw, monkeypatch, which, cached):
    state, group, paths = raw
    expected = ratings.identities(state, paths[0])
    monkeypatch.setattr(photo_cache, "lookup", lambda *a, **kw: {"write_identities": expected} if cached else None)
    versions = accept_and_versions(state, group)
    changed = Path(paths[0] if which == "main" else paths[1]) if which != "sidecar" else Path(paths[0]).with_suffix(".xmp")
    changed.write_bytes(b"externally-edited")
    result = ratings.write(state, lambda _: None, versions)
    assert result["failed"] and not result["written"]
    assert changed.read_bytes() == b"externally-edited"
    assert not group.rating_writes


def test_same_size_and_mtime_edit_is_still_detected(raw, monkeypatch):
    state, group, paths = raw
    monkeypatch.setattr(photo_cache, "lookup", lambda *a, **kw: None)
    versions = accept_and_versions(state, group)
    path = Path(paths[0])
    original = path.stat()
    path.write_bytes(b"x" * original.st_size)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert ratings.write(state, lambda _: None, versions)["failed"]


def test_change_during_hash_is_detected_before_any_write(raw, monkeypatch):
    state, group, paths = raw
    monkeypatch.setattr(photo_cache, "lookup", lambda *a, **kw: None)
    versions = accept_and_versions(state, group)
    identity = ratings.identity
    def mutate(path):
        digest = identity(path)
        if str(path) == paths[0]:
            Path(path).write_bytes(b"new-content")
        return digest
    monkeypatch.setattr(ratings, "identity", mutate)
    assert ratings.write(state, lambda _: None, versions)["failed"]
    assert not Path(paths[0]).with_suffix(".xmp").exists()


def test_missing_file_and_permission_failure_are_reported_per_photo(raw, monkeypatch):
    state, group, paths = raw
    Path(paths[0]).unlink()
    assert ratings.accept(state, "use_ai", [])["skipped"]
    monkeypatch.setattr(ratings, "file_stamps", lambda *a: (_ for _ in ()).throw(PermissionError("unreadable")))
    result = ratings.accept(state, "use_ai", [])
    assert "unreadable" in result["skipped"][0]["reason"]
    assert not group.rating_decisions


def test_offline_cached_accept_and_reconnected_write(raw, monkeypatch):
    state, group, paths = raw
    saved = ratings.identities(state, paths[0])
    cached = {"write_identities": saved, "original_stars": None}
    monkeypatch.setattr(photo_cache, "lookup", lambda *a, **kw: cached)
    folder = Path(state.folder)
    away = folder.with_name("offline")
    folder.rename(away)
    versions = accept_and_versions(state, group)
    assert group.rating_decisions[paths[0]]["file_stamps"] is None
    assert ratings.write(state, lambda _: None, versions)["skipped"]
    folder.exists() or away.rename(folder)
    assert not ratings.write(state, lambda _: None, versions)["failed"]


def test_legacy_hash_only_decision_remains_writable(raw):
    state, group, paths = raw
    versions = accept_and_versions(state, group)
    decision = group.rating_decisions[paths[0]]
    decision.pop("file_stamps")
    decision["file_identities"] = ratings.identities(state, paths[0])
    decision["file_identity"] = decision["file_identities"][paths[0]]
    assert not ratings.write(state, lambda _: None, versions)["failed"]


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_changed_uncached_photo_cannot_be_archived(raw, monkeypatch, mode):
    import app
    state, group, paths = raw
    state.mode = mode
    state.selection_config = {"archive_layout": "levels_0123"}
    monkeypatch.setattr(photo_cache, "lookup", lambda *a, **kw: None)
    monkeypatch.setattr(app, "save_state", lambda _: None)
    monkeypatch.setattr(app, "_work_dir_for", lambda _: Path(state.folder).parent / "output")
    accept_and_versions(state, group)
    Path(paths[0]).write_bytes(b"new-source")
    result = app._apply_scored_group(group, state)
    assert result["failed"] and not result["archived"]
    assert Path(paths[0]).read_bytes() == b"new-source"
    assert not group.move_log
