"""Generated images: shared rating writes/undo serialize physical-file contenders."""
import copy
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from pathlib import Path

import pytest

import app as server
from pic_selecter import archive_undo, file_transfers as transfers, rater
from pic_selecter import rating_decisions_v2 as ratings
from test_archive_destination import env
from test_file_check_modes import checks_isolated, state_fixture, versions


@pytest.mark.parametrize("policy", ["filename", "content"])
@pytest.mark.parametrize("resource", ["main", "sidecar"])
def test_rating_write_holds_sources_and_fallback_sidecars_until_receipt_saved(env, monkeypatch, policy, resource):
    state, group, path, _ = state_fixture(env, policy, pair=True)
    source = Path(path) if resource == "main" else rater.sidecar_path(state.companions[path][0])
    destination = Path(state.folder).parent / "other" / source.name
    entered, release = threading.Event(), threading.Event()
    original = ratings.write_rating

    def paused(target, stars):
        if target == path:
            entered.set()
            assert release.wait(timeout=5)
        return original(target, stars)

    monkeypatch.setattr(ratings, "write_rating", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(ratings.write, state, lambda _: None, versions(group))
        try:
            assert entered.wait(timeout=5)
            competing = pool.submit(transfers.transfer, source, destination, "copy")
            with pytest.raises(FutureTimeoutError):
                competing.result(timeout=0.05)
            assert not destination.exists()
        finally:
            release.set()
        result = writing.result(timeout=10)
        competing.result(timeout=10)
    assert result["written"] and not result["failed"], result
    assert destination.read_bytes() == source.read_bytes()
    assert group.rating_writes[path]["status"] == "written"


@pytest.mark.parametrize("policy", ["filename", "content"])
@pytest.mark.parametrize("resource", ["main", "sidecar"])
def test_rating_undo_holds_restore_and_generated_sidecar_unlink_against_transfer(env, monkeypatch, policy, resource):
    state, group, path, _ = state_fixture(env, policy, pair=True)
    assert ratings.write(state, lambda _: None, versions(group))["written"]
    source = Path(path) if resource == "main" else rater.sidecar_path(state.companions[path][0])
    destination = Path(state.folder).parent / "other" / source.name
    entered, release = threading.Event(), threading.Event()
    original = ratings._undo_rating_fields

    def paused(record, owner, save):
        entered.set()
        assert release.wait(timeout=5)
        return original(record, owner, save)

    monkeypatch.setattr(ratings, "_undo_rating_fields", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        undoing = pool.submit(ratings.undo, state, lambda _: None)
        try:
            assert entered.wait(timeout=5)
            competing = pool.submit(transfers.transfer, source, destination, "copy")
            with pytest.raises(FutureTimeoutError):
                competing.result(timeout=0.05)
            assert not destination.exists()
        finally:
            release.set()
        result = undoing.result(timeout=10)
        if resource == "sidecar":
            with pytest.raises(FileNotFoundError):
                competing.result(timeout=10)
            assert not source.exists() and not destination.exists()
        else:
            competing.result(timeout=10)
            assert source.read_bytes() == destination.read_bytes()
    assert result["restored"] and not result["failed"], result
    assert ratings.read_rating(path) is None


def test_cross_job_write_waits_then_rejects_stale_accepted_identity(env, monkeypatch):
    state, group, path, _ = state_fixture(env, "content")
    other = copy.deepcopy(state)
    other.job_id = "other-job-same-physical-photo"
    entered, release = threading.Event(), threading.Event()
    original = ratings.write_rating

    def paused(target, stars):
        if target == path:
            entered.set()
            assert release.wait(timeout=5)
        return original(target, stars)

    monkeypatch.setattr(ratings, "write_rating", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ratings.write, state, lambda _: None, versions(group))
        try:
            assert entered.wait(timeout=5)
            second = pool.submit(ratings.write, other, lambda _: None, versions(other.groups[0]))
            with pytest.raises(FutureTimeoutError):
                second.result(timeout=0.05)
        finally:
            release.set()
        assert first.result(timeout=10)["written"]
        result = second.result(timeout=10)
    assert result["failed"] and not result["written"], result
    assert ratings.read_rating(path) == group.rating_decisions[path]["effective_stars"]


def test_legacy_backup_undo_holds_both_restoration_and_backup_paths(env, monkeypatch):
    state, group, path, _ = state_fixture(env, "content")
    source = Path(path)
    before = source.read_bytes()
    backup = source.with_name("old-rating-backup.bin")
    backup.write_bytes(before)
    assert ratings.write_rating(path, 5)[0] is None
    record = dict(status="written", photo_id=ratings.photo_id(path), at=ratings.stamp(), operation_id="legacy",
                  backups=[dict(path=path, backup=str(backup), exists=True,
                                before_hash=ratings.identity(backup), after_hash=ratings.identity(path))])
    group.rating_writes[path] = record
    original = ratings.shutil.copy2
    entered, release = threading.Event(), threading.Event()

    def paused(src, target, *args, **kwargs):
        if src == str(backup):
            entered.set()
            assert release.wait(timeout=5)
        return original(src, target, *args, **kwargs)

    monkeypatch.setattr(ratings.shutil, "copy2", paused)
    destination = source.parent.parent / "other/photo.jpg"
    backup_destination = source.parent.parent / "other/backup.bin"
    with ThreadPoolExecutor(max_workers=3) as pool:
        undoing = pool.submit(ratings.undo, state, lambda _: None)
        try:
            assert entered.wait(timeout=5)
            contenders = [pool.submit(transfers.transfer, src, dst, "copy")
                          for src, dst in ((source, destination), (backup, backup_destination))]
            for contender in contenders:
                with pytest.raises(FutureTimeoutError):
                    contender.result(timeout=0.05)
        finally:
            release.set()
        result = undoing.result(timeout=10)
        for contender in contenders:
            contender.result(timeout=10)
    assert result["restored"] and source.read_bytes() == destination.read_bytes() == before
    assert backup.read_bytes() == backup_destination.read_bytes() == before


@pytest.mark.parametrize("policy", ["filename", "content"])
def test_archive_move_undo_nested_rating_guard_uses_prelocked_subset(env, monkeypatch, policy):
    state, group, path, _ = state_fixture(env, policy, pair=True)
    state.mode = "move"
    state.archive_root = str(Path(state.archive_root) / "archive")
    Path(state.archive_root).mkdir()
    state._rating_operation_id = "nested-guard"
    assert ratings.write(state, lambda _: None, versions(group))["written"]
    companions = list(state.companions[path])
    companions += [str(rater.sidecar_path(p)) for p in [path, *companions] if rater.sidecar_path(p).is_file()]
    destination = Path(state.archive_root)
    for index, original in enumerate(dict.fromkeys([path, *companions])):
        target = destination / Path(original).name
        transfers.transfer(original, target, "move")
        group.move_log.append(dict(src=original, dst=str(target), kind="score" if index == 0 else "score_companion",
                                   operation_id="nested-guard", after_hash=ratings.operation_identity(target),
                                   target_identity=[target.stat().st_dev, target.stat().st_ino]))
    state.companions = {group.move_log[0]["dst"]: [item["dst"] for item in group.move_log[1:]]}
    result = archive_undo.undo(state, save=lambda _: None, transfer=server._do_transfer, operation_id="nested-guard")
    assert result["ok"] and not result["failed"], result
    assert Path(path).is_file() and not group.move_log
