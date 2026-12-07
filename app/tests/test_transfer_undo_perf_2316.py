"""Generated files: all physical archive undo work shares transfer path guards."""
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from pathlib import Path

import pytest

import app as server
from pic_selecter import archive_undo, file_transfers as transfers
from pic_selecter import rating_decisions_v2 as ratings


def archived(tmp_path, mode):
    source, target = tmp_path / "photo.ARW", tmp_path / "archive/photo.ARW"
    source.write_bytes(b"generated original" * 100)
    state = server.SessionState(folder=str(tmp_path), archive_root=str(target.parent), mode=mode,
                                job_id="undo-path-guard", dry_run=False)

    @transfers.for_state
    def archive(owner):
        transfers.transfer(source, target, mode)

    archive(state)
    entry = dict(src=str(source), dst=str(target), kind="score", operation_id="owned-archive",
                 after_hash=ratings.operation_identity(target),
                 target_identity=[target.stat().st_dev, target.stat().st_ino])
    group = server.GroupState(id=0, images=[str(source)], applied=True, move_log=[entry])
    state.groups = [group]
    return state, group, source, target


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("conflict", ["source", "target"])
def test_archive_contender_waits_through_undo_identity_and_physical_mutation(tmp_path, monkeypatch, mode, conflict):
    state, group, source, target = archived(tmp_path, mode)
    original = b"generated original" * 100
    verified, release, contender_entered = threading.Event(), threading.Event(), threading.Event()
    identity = ratings.archive_identity_matches

    def paused(entry, operation):
        result = identity(entry, operation)
        verified.set()
        assert release.wait(timeout=5)
        return result

    monkeypatch.setattr(ratings, "archive_identity_matches", paused)
    if conflict == "source":
        contender_source, contender_target = source, tmp_path / "other/archive.ARW"
        expected = original
    else:
        contender_source, contender_target = tmp_path / "other.ARW", target
        contender_source.write_bytes(b"new independent source")
        expected = contender_source.read_bytes()

    def contender():
        contender_entered.set()
        transfers.transfer(contender_source, contender_target, "copy")

    with ThreadPoolExecutor(max_workers=2) as pool:
        undoing = pool.submit(archive_undo.undo, state, save=lambda _: None,
                              transfer=server._do_transfer, operation_id="owned-archive")
        try:
            assert verified.wait(timeout=5)
            competing = pool.submit(contender)
            assert contender_entered.wait(timeout=5)
            with pytest.raises(FutureTimeoutError):
                competing.result(timeout=0.05)
            assert not contender_target.exists() if conflict == "source" else target.read_bytes() == original
        finally:
            release.set()
        undone = undoing.result(timeout=10)
        competing.result(timeout=10)
    assert undone["ok"] and undone["restored"] == [str(source)], undone
    assert source.read_bytes() == original and contender_target.read_bytes() == expected
    assert not group.move_log
    assert not target.exists() if conflict == "source" else target.read_bytes() == expected
    assert transfers.metrics_snapshot()["active"] == 0


def test_move_undo_holds_additional_rating_field_paths_until_metadata_is_restored(tmp_path, monkeypatch):
    state, group, source, target = archived(tmp_path, "move")
    sidecar = tmp_path / "photo.ARW.xmp"
    sidecar.write_bytes(b"generated rating sidecar")
    group.rating_writes[str(source)] = dict(status="written", rating_fields=[dict(path=str(sidecar))])
    entered, release = threading.Event(), threading.Event()

    def restore(owner, save, selected):
        assert source.is_file() and not target.exists()
        entered.set()
        assert release.wait(timeout=5)
        sidecar.write_bytes(b"restored original rating")
        group.rating_writes[str(source)]["status"] = "undone"
        return dict(restored=[ratings.photo_id(source)], failed=[])

    monkeypatch.setattr(ratings, "undo", restore)
    destination = tmp_path / "other/photo.ARW.xmp"
    with ThreadPoolExecutor(max_workers=2) as pool:
        undoing = pool.submit(archive_undo.undo, state, save=lambda _: None,
                              transfer=server._do_transfer, operation_id="owned-archive")
        try:
            assert entered.wait(timeout=5)
            competing = pool.submit(transfers.transfer, sidecar, destination, "copy")
            with pytest.raises(FutureTimeoutError):
                competing.result(timeout=0.05)
            assert not competing.done() and not destination.exists()
        finally:
            release.set()
        result = undoing.result(timeout=10)
        competing.result(timeout=10)
    assert result["ok"] and destination.read_bytes() == b"restored original rating"


def test_undo_final_receipt_save_still_holds_restored_source(tmp_path, monkeypatch):
    state, group, source, target = archived(tmp_path, "move")
    entered, release = threading.Event(), threading.Event()

    def save(owner):
        if not group.move_log:
            entered.set()
            assert release.wait(timeout=5)

    destination = tmp_path / "other/photo.ARW"
    with ThreadPoolExecutor(max_workers=2) as pool:
        undoing = pool.submit(archive_undo.undo, state, save=save, transfer=server._do_transfer,
                              operation_id="owned-archive")
        try:
            assert entered.wait(timeout=5)
            competing = pool.submit(transfers.transfer, source, destination, "move")
            with pytest.raises(FutureTimeoutError):
                competing.result(timeout=0.05)
            assert not competing.done() and source.is_file() and not destination.exists()
        finally:
            release.set()
        result = undoing.result(timeout=10)
        competing.result(timeout=10)
    assert result["ok"] and destination.read_bytes() == b"generated original" * 100
    assert not source.exists() and not target.exists()
