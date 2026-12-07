"""Generated payloads only: bounded parallelism must retain durable exclusivity."""
import errno
import hashlib
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace

import pytest

from pic_selecter import file_checks, file_transfers as transfers, storage


@pytest.fixture(autouse=True)
def metrics():
    transfers.reset_metrics()
    yield
    assert transfers.metrics_snapshot()["active"] == 0


def files(tmp_path, count=2, size=4096):
    pairs = []
    used = set()
    for index in range(count):
        attempt = 0
        while True:
            source = tmp_path / f"source-{index}-{attempt}.ARW"
            target = tmp_path / "archive" / source.name
            stripes = {hashlib.sha256(file_checks.normalized(p).casefold().encode()).digest()[0]
                       for p in (source, target)}
            if not stripes & used:
                used |= stripes
                break
            attempt += 1
        source.write_bytes(bytes([index % 256]) * size)
        pairs.append((source, target))
    return pairs


def submit(pool, source, target, mode="copy"):
    return pool.submit(copy_context().run, transfers.transfer, source, target, mode)


@pytest.mark.parametrize("policy", ["filename", "content"])
def test_independent_files_overlap_and_keep_context(tmp_path, monkeypatch, policy):
    pairs = files(tmp_path)
    barrier = threading.Barrier(2)
    copying = transfers.shutil.copyfileobj

    def synchronized(source, target, size):
        assert file_checks.current() == policy
        assert size == transfers.BUFFER_BYTES
        barrier.wait(timeout=5)
        return copying(source, target, size)

    monkeypatch.setattr(transfers.shutil, "copyfileobj", synchronized)
    if policy == "filename":
        monkeypatch.setattr(transfers, "digest", lambda *args: pytest.fail("filename must not hash content"))
    token = file_checks.bind(policy)
    owner = transfers._OWNER.set(("generated-owner", set()))
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [submit(pool, *pair) for pair in pairs]
            for future in futures:
                future.result(timeout=10)
    finally:
        transfers._OWNER.reset(owner)
        file_checks._MODE.reset(token)
    assert transfers.metrics_snapshot()["peak_active"] == 2
    for source, target in pairs:
        assert target.read_bytes() == source.read_bytes()
        _, record = transfers._read(source, target.parent, "copy")
        assert record["owner"] == "generated-owner"
        assert record["file_check_mode"] == policy
        assert record["stage"] == "done"


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_duplicate_operation_is_idempotent(tmp_path, mode):
    source, target = files(tmp_path, 1)[0]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [submit(pool, source, target, mode) for _ in range(12)]
        for future in futures:
            future.result(timeout=10)
    assert target.read_bytes() == bytes(4096)
    assert source.exists() == (mode == "copy")
    assert transfers.metrics_snapshot()["peak_active"] == 1
    assert len(list(transfers.ROOT.glob("*.json"))) == 1


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_conflicting_target_never_overwrites(tmp_path, mode):
    pairs = files(tmp_path)
    target = pairs[0][1]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [submit(pool, source, target, mode) for source, _ in pairs]
        errors = [future.exception(timeout=10) for future in futures]
    assert sum(error is None for error in errors) == 1
    assert sum(isinstance(error, FileExistsError) for error in errors) == 1
    winner = next(i for i, error in enumerate(errors) if error is None)
    assert target.read_bytes() == bytes([winner]) * 4096
    assert pairs[1 - winner][0].is_file()


def test_same_source_different_target_remains_one_receipt(tmp_path):
    source, target = files(tmp_path, 1)[0]
    second = target.with_name("other.ARW")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [submit(pool, source, destination) for destination in (target, second)]
        errors = [future.exception(timeout=10) for future in futures]
    assert sum(error is None for error in errors) == 1
    assert sum(isinstance(error, ValueError) for error in errors) == 1
    assert source.is_file() and sum(p.exists() for p in (target, second)) == 1


def test_global_slot_bound_and_bounded_path_free_metrics(tmp_path, monkeypatch):
    pairs = files(tmp_path, 16)
    gate, occupied = threading.Event(), threading.Event()
    copying = transfers.shutil.copyfileobj
    count, peak = 0, 0
    lock = threading.Lock()

    def blocked(source, target, size):
        nonlocal count, peak
        with lock:
            count += 1
            peak = max(peak, count)
            if count == transfers.MAX_TRANSFERS:
                occupied.set()
        try:
            assert gate.wait(timeout=10)
            return copying(source, target, size)
        finally:
            with lock:
                count -= 1

    monkeypatch.setattr(transfers.shutil, "copyfileobj", blocked)
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [submit(pool, *pair) for pair in pairs]
        try:
            assert occupied.wait(timeout=5)
            assert transfers.metrics_snapshot()["active"] == transfers.MAX_TRANSFERS
            with pytest.raises(ValueError):
                transfers.reset_metrics()
        finally:
            gate.set()
        for future in futures:
            future.result(timeout=10)
    snapshot = transfers.metrics_snapshot()
    assert peak == transfers.MAX_TRANSFERS == snapshot["peak_active"]
    assert snapshot["copied_bytes"] == 16 * 4096
    assert snapshot["wait_seconds"] > 0
    assert str(tmp_path) not in json.dumps(snapshot)
    for _ in range(70):
        transfers.transfer(*pairs[0], "copy")
    assert len(transfers.metrics_snapshot()["recent"]) == 64


def test_cancelled_queued_file_never_starts(tmp_path, monkeypatch):
    pairs = files(tmp_path)
    entered, release = threading.Event(), threading.Event()
    copying = transfers.shutil.copyfileobj

    def blocked(source, target, size):
        entered.set()
        assert release.wait(timeout=5)
        return copying(source, target, size)

    monkeypatch.setattr(transfers.shutil, "copyfileobj", blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = submit(pool, *pairs[0])
        try:
            assert entered.wait(timeout=5)
            second = submit(pool, *pairs[1])
            assert second.cancel()
        finally:
            release.set()
        first.result(timeout=10)
    assert pairs[1][0].is_file() and not pairs[1][1].exists()
    assert not transfers._journal(pairs[1][0], pairs[1][1].parent, "copy").exists()


@pytest.mark.parametrize("fallback", [False, True])
def test_interrupted_move_preserves_source_and_resumes(tmp_path, monkeypatch, fallback):
    source, target = files(tmp_path, 1)[0]
    monkeypatch.setattr(transfers, "_same_volume", lambda *args: False)
    if fallback:
        monkeypatch.setattr(transfers, "_exclusive_commit", lambda *args: (_ for _ in ()).throw(
            OSError(errno.ENOTSUP, "generated SMB fallback")))
    copying = transfers.shutil.copyfileobj

    def interrupted(src, dst, size):
        if fallback and not dst.name.endswith(".ARW"):
            return copying(src, dst, size)
        dst.write(b"partial")
        raise SystemExit("generated power loss")

    with monkeypatch.context() as patch:
        patch.setattr(transfers.shutil, "copyfileobj", interrupted)
        with pytest.raises(SystemExit):
            transfers.transfer(source, target, "move")
    assert source.read_bytes() == bytes(4096)
    transfers.transfer(source, target, "move")
    transfers.transfer(source, target, "move")
    assert not source.exists() and target.read_bytes() == bytes(4096)
    assert transfers.metrics_snapshot()["failed"] == 1
    assert not list(target.parent.glob("*.part"))


def test_concurrent_reservations_refuse_full_volume_then_recover(tmp_path, monkeypatch):
    pairs = files(tmp_path, 2, size=65536)
    entered, release = threading.Event(), threading.Event()
    copying = transfers.shutil.copyfileobj
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: SimpleNamespace(free=storage.HEADROOM + 65536))

    def blocked(source, target, size):
        entered.set()
        assert release.wait(timeout=5)
        return copying(source, target, size)

    monkeypatch.setattr(transfers.shutil, "copyfileobj", blocked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = submit(pool, *pairs[0])
        try:
            assert entered.wait(timeout=5)
            second = submit(pool, *pairs[1])
            error = second.exception(timeout=5)
            assert isinstance(error, OSError) and error.errno == errno.ENOSPC
            assert pairs[1][0].is_file() and not pairs[1][1].exists()
        finally:
            release.set()
        first.result(timeout=10)
    transfers.transfer(*pairs[1], "copy")
    assert not storage.RESERVED
    assert all(src.read_bytes() == dst.read_bytes() for src, dst in pairs)


def test_undo_guard_serializes_reverse_move_and_forward_copy(tmp_path):
    source, target = files(tmp_path, 1)[0]
    transfers.transfer(source, target, "move")
    entered = threading.Event()

    def reverse():
        entered.set()
        transfers.transfer(target, source, "move")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transfers.operation_lock(source, target):
            future = pool.submit(reverse)
            assert entered.wait(timeout=5)
            assert not future.done()
            assert target.is_file() and not source.exists()
            assert transfers.inspect(source, target.parent, "move")["status"] == "committed"
        future.result(timeout=10)
    assert source.read_bytes() == bytes(4096) and not target.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX cross-process locks")
def test_other_process_cannot_overwrite_same_target(tmp_path):
    pairs = files(tmp_path)
    target = pairs[0][1]
    script = """
import sys
from pathlib import Path
from pic_selecter import file_transfers as t
t.ROOT = Path(sys.argv[1])
try:
    t.transfer(sys.argv[2], sys.argv[3], 'copy')
except FileExistsError:
    print('conflict')
else:
    print('completed')
"""
    children = [subprocess.Popen([sys.executable, "-c", script, str(transfers.ROOT), str(src), str(target)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for src, _ in pairs]
    results = [child.communicate(timeout=15) for child in children]
    assert sorted(out.strip() for out, _ in results) == ["completed", "conflict"], results
    assert all(child.returncode == 0 for child in children)
    assert target.read_bytes() in [bytes(4096), bytes([1]) * 4096]


def test_same_volume_rename_keeps_zero_stream_copy_metric(tmp_path, monkeypatch):
    source, target = files(tmp_path, 1)[0]
    monkeypatch.setattr(transfers.shutil, "copyfileobj", lambda *args: pytest.fail("must rename"))
    transfers.transfer(source, target, "move")
    metric = transfers.metrics_snapshot()["recent"][-1]
    assert metric["route"] == "rename" and metric["copied_bytes"] == 0
    assert metric["file_bytes"] == 4096 and metric["bytes_per_second"] == 0


def test_partial_enospc_keeps_source_and_owned_partial_for_retry(tmp_path, monkeypatch):
    source, target = files(tmp_path, 1)[0]
    monkeypatch.setattr(transfers, "_same_volume", lambda *args: False)

    def full(src, dst, size):
        dst.write(src.read(1024))
        raise OSError(errno.ENOSPC, "generated full destination")

    with monkeypatch.context() as patch:
        patch.setattr(transfers.shutil, "copyfileobj", full)
        with pytest.raises(OSError) as error:
            transfers.transfer(source, target, "move")
        # Same-volume rename is deliberately disabled for this copy failure.
    assert error.value.errno == errno.ENOSPC
    assert source.is_file() and not target.exists()
    _, record = transfers._read(source, target.parent, "move")
    assert Path(record["temp"]).read_bytes() == bytes(1024)
    assert record["last_error"]["errno"] == errno.ENOSPC
    transfers.transfer(source, target, "move")
    assert not source.exists() and target.read_bytes() == bytes(4096)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shared compatibility lock")
def test_legacy_global_lock_excludes_new_transfer(tmp_path):
    source, target = files(tmp_path, 1)[0]
    script = """
import sys
from pathlib import Path
from pic_selecter import file_transfers as t
t.ROOT = Path(sys.argv[1])
print('ready', flush=True)
t.transfer(sys.argv[2], sys.argv[3], 'copy')
print('completed', flush=True)
"""
    with transfers.platform_compat.file_lock(transfers.ROOT / ".lock"):
        child = subprocess.Popen([sys.executable, "-c", script, str(transfers.ROOT), str(source), str(target)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert child.stdout.readline().strip() == "ready"
        with pytest.raises(subprocess.TimeoutExpired):
            child.communicate(timeout=0.1)
        assert not target.exists()
    out, error = child.communicate(timeout=10)
    assert child.returncode == 0 and out.strip() == "completed", error
    assert target.read_bytes() == source.read_bytes()


def test_nested_guard_rejects_lock_order_extension(tmp_path):
    pairs = files(tmp_path)
    with transfers.operation_lock(*pairs[0]):
        with pytest.raises(ValueError, match="嵌套文件锁"):
            with transfers.operation_lock(*pairs[1]):
                pytest.fail("must reject lock-order inversion")
