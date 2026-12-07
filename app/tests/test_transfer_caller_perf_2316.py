"""App caller tests use generated payloads, never user photographs."""
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import app as server
from pic_selecter import file_checks, file_transfers as transfers
from pic_selecter import rating_decisions_v2 as ratings
from test_archive_progress_2308 import archive, pair, post, query


def payloads(tmp_path):
    main = tmp_path / "photo.jpg"
    companions = [tmp_path / "photo.ARW", tmp_path / "photo.xmp"]
    for index, path in enumerate([main, *companions]):
        path.write_bytes(bytes([index + 1]) * 4096)
    return str(main), list(map(str, companions)), tmp_path / "archive"


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("policy", ["filename", "content"])
def test_companions_overlap_after_main_and_keep_owner_order(tmp_path, monkeypatch, mode, policy):
    main, companions, destination = payloads(tmp_path)
    barrier = threading.Barrier(2)
    original = server._do_transfer
    workers = set()
    caller = threading.get_ident()

    def checked(src, target, operation):
        assert file_checks.current() == policy
        assert transfers._OWNER.get()[0] == "caller-owner"
        if src in companions:
            assert (destination / Path(main).name).is_file()
            assert threading.get_ident() != caller
            workers.add(threading.get_ident())
            barrier.wait(timeout=5)
        return original(src, target, operation)

    monkeypatch.setattr(server, "_do_transfer", checked)
    token = file_checks.bind(policy)
    owner = transfers._OWNER.set(("caller-owner", set()))
    try:
        result = server._transfer_main_with_companions(main, destination, mode, companions)
    finally:
        transfers._OWNER.reset(owner)
        file_checks._MODE.reset(token)
    assert result["ok"] and not result["companion_failed"]
    assert [src for src, _ in result["companion_pairs"]] == companions
    assert len(workers) == 2
    for index, path in enumerate([main, *companions]):
        target = destination / Path(path).name
        assert target.read_bytes() == bytes([index + 1]) * 4096
        assert Path(path).exists() == (mode == "copy")


def test_conflicting_companion_names_keep_serial_order(tmp_path, monkeypatch):
    main, companions, destination = payloads(tmp_path)
    second = tmp_path / "other.ARW"
    second.write_bytes(b"other")
    companions = [companions[0], str(second)]
    original = server._do_transfer
    order, caller = [], threading.get_ident()

    def checked(src, target, mode):
        assert threading.get_ident() == caller
        order.append(src)
        return original(src, target, mode)

    monkeypatch.setattr(server, "_do_transfer", checked)
    result = server._transfer_main_with_companions(main, destination, "copy", companions)
    assert order == [main, *companions]
    assert result["companion_pairs"] == [(companions[0], str(destination / "photo.ARW"))]
    assert result["companion_failed"][0]["path"] == str(second)
    assert second.read_bytes() == b"other"


def test_failed_main_never_schedules_companions(tmp_path, monkeypatch):
    main, companions, destination = payloads(tmp_path)
    calls = []

    def failed(src, target, mode):
        calls.append(src)
        return False, "generated failure"

    monkeypatch.setattr(server, "_do_transfer", failed)
    result = server._transfer_main_with_companions(main, destination, "move", companions)
    assert not result["ok"] and calls == [main]


def test_interrupted_companion_waits_for_other_receipt_and_resumes(tmp_path, monkeypatch):
    main, companions, destination = payloads(tmp_path)
    original = server._do_transfer
    barrier = threading.Barrier(2)

    def interrupted(src, target, mode):
        if src in companions:
            barrier.wait(timeout=5)
        if src == companions[0]:
            raise SystemExit("generated interruption")
        return original(src, target, mode)

    with monkeypatch.context() as patch:
        patch.setattr(server, "_do_transfer", interrupted)
        with pytest.raises(SystemExit):
            server._transfer_main_with_companions(main, destination, "move", companions)
    assert (destination / "photo.jpg").is_file()
    assert (destination / "photo.xmp").is_file() and not Path(companions[1]).exists()
    assert Path(companions[0]).is_file()
    assert transfers.metrics_snapshot()["active"] == 0
    result = server._transfer_main_with_companions(main, destination, "move", companions)
    assert result["ok"] and not result["companion_failed"]
    assert all((destination / Path(p).name).is_file() for p in [main, *companions])


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_reopen_holds_path_guard_from_identity_check_to_mutation(tmp_path, monkeypatch, mode):
    main, companions, destination = payloads(tmp_path)
    result = server._transfer_main_with_companions(main, destination, mode, companions)
    paths = [(main, result["main_target"]), *result["companion_pairs"]]
    entries = [dict(src=src, dst=dst, kind="score" if index == 0 else "score_companion",
                    after_hash=ratings.operation_identity(dst),
                    target_identity=[Path(dst).stat().st_dev, Path(dst).stat().st_ino])
               for index, (src, dst) in enumerate(paths)]
    group = server.GroupState(id=0, images=[main], applied=True, move_log=entries)
    state = server.SessionState(folder=str(tmp_path), mode=mode, dry_run=False, groups=[group])
    checked = threading.Event()
    identity = ratings.archive_identity_matches

    def guarded(entry, operation):
        # A contender tries to take the same paths while identity verification
        # executes; it cannot enter before unlink/reverse transfer completes.
        def contender():
            with transfers.operation_lock(entry["src"], entry["dst"]):
                checked.set()
        if entry is entries[0]:
            future_holder.append(pool.submit(contender))
            assert not checked.wait(timeout=0.05)
        return identity(entry, operation)

    future_holder = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(ratings, "archive_identity_matches", guarded)
        undone = server.reopen_group(group, state.folder, mode, state)
        assert not undone["failed"], undone
        future_holder[0].result(timeout=5)
    assert checked.is_set()
    assert all(Path(src).is_file() and not Path(dst).exists() for src, dst in paths)


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_reopen_changed_archive_keeps_file_and_receipt(tmp_path, monkeypatch, mode):
    main, _, destination = payloads(tmp_path)
    transfers.transfer(main, destination / "photo.jpg", mode)
    target = destination / "photo.jpg"
    entry = dict(src=main, dst=str(target), kind="score", after_hash=ratings.operation_identity(target),
                 target_identity=[target.stat().st_dev, target.stat().st_ino])
    group = server.GroupState(id=0, images=[main], applied=True, move_log=[entry])
    state = server.SessionState(folder=str(tmp_path), mode=mode, dry_run=False, groups=[group],
                                pipeline_version="2.3", tycoon_ai=True)
    monkeypatch.setattr(server, "save_state", lambda state: None)
    target.write_bytes(b"external")
    result = server.reopen_group(group, state.folder, mode, state)
    assert result["failed"] and target.read_bytes() == b"external"
    assert group.move_log == [entry] and entry["verification_error"]


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_cancel_while_parallel_companions_active_finishes_current_photo(archive, monkeypatch, mode):
    state, group, paths, data = archive
    raw = pair(state, group, paths[0])
    state.mode = mode
    entered, release = threading.Event(), threading.Event()
    original = server._do_transfer

    def paused(src, target, operation):
        if src == raw:
            entered.set()
            assert release.wait(timeout=8)
        return original(src, target, operation)

    monkeypatch.setattr(server, "_do_transfer", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(post, data)
        try:
            assert entered.wait(timeout=5)
            cancelled = server.app.test_client().post('/api/cancel_job', json=data,
                headers={'Origin': 'http://localhost'})
            assert cancelled.json['cancel_requested']
            assert query(data).json['status'] == 'running'
        finally:
            release.set()
        result = running.result(timeout=10).json
    assert result['code'] == 'ARCHIVE_CANCELLED'
    assert (result['completed'], result['skipped']) == (1, 2)
    first = next(entry for entry in group.move_log if entry.get('src') == paths[0] and entry['kind'] == 'score')
    assert Path(first['dst']).with_suffix('.ARW').is_file()
    assert Path(first['dst']).with_suffix('.xmp').is_file()
    assert all(Path(path).is_file() for path in paths[1:])
    resumed = post(dict(data, operation_id='parallel-companion-continue')).json
    assert resumed['status'] == 'completed' and group.applied
