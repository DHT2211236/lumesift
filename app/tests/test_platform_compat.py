"""Platform branches are simulated on the host; these are not Windows certification."""
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace as NS

import psutil
import pytest

import app
from pic_selecter import data_directory, edition, file_transfers, image_io, llm_config
from pic_selecter import platform as compat


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(compat, "is_windows", lambda: True)
    calls = []
    monkeypatch.setitem(sys.modules, "msvcrt", NS(LK_LOCK=1, LK_UNLCK=0,
        locking=lambda fd, mode, length: calls.append((mode, length, os.lseek(fd, 0, os.SEEK_CUR)))))
    return calls


def test_unix_exiftool_uses_existing_perl_and_mock_tool(tmp_path, monkeypatch):
    monkeypatch.setattr(compat, "is_windows", lambda: False)
    tool = tmp_path / "exiftool"
    tool.write_text('print qq([{"Make":"mock-camera"}]);', encoding="utf-8")
    monkeypatch.setattr(image_io, "exiftool_path", lambda: tool)
    image_io._metadata.cache_clear()
    assert compat.exiftool_command(tool, "-j")[:2] == ["/usr/bin/perl", str(tool)]
    assert image_io._metadata(str(tmp_path / "照片.jpg"), 0, 0)["Make"] == "mock-camera"


@pytest.mark.parametrize("name", ["exiftool.exe", "windows_exiftool.exe"])
def test_windows_exiftool_prefers_standalone_without_perl(tmp_path, monkeypatch, windows, name):
    binary = tmp_path / name
    binary.write_bytes(b"mock executable; never executed on this host")
    monkeypatch.setattr(compat.shutil, "which", lambda _: pytest.fail("standalone needs no Perl"))
    assert compat.exiftool_command(tmp_path / "exiftool", "-j") == [str(binary), "-j"]


def test_windows_exiftool_falls_back_to_resolved_perl_and_missing_tool(tmp_path, monkeypatch, windows):
    script = tmp_path / "exiftool"
    script.write_text("mock Perl script", encoding="utf-8")
    monkeypatch.setattr(compat.shutil, "which", lambda name: r"C:\Perl\bin\perl.exe")
    assert compat.exiftool_command(script, "-j") == [r"C:\Perl\bin\perl.exe", str(script), "-j"]
    monkeypatch.setattr(compat.shutil, "which", lambda _: None)
    with pytest.raises(FileNotFoundError):
        compat.exiftool_command(script)
    monkeypatch.setattr(image_io, "exiftool_path", lambda: script)
    image_io._metadata.cache_clear()
    assert image_io._metadata(str(tmp_path / "照片.jpg"), 0, 0) == {}


def test_windows_metadata_sends_chinese_long_filename_as_utf8_stdin(tmp_path, monkeypatch, windows):
    binary = tmp_path / "exiftool.exe"
    binary.write_bytes(b"mock executable")
    monkeypatch.setattr(image_io, "exiftool_path", lambda: tmp_path / "exiftool")
    filename = tmp_path.joinpath(*(["中文目录 空格"] * 22), "照片.jpg")
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return NS(stdout=json.dumps([{"Make": "中文相机"}], ensure_ascii=False).encode("utf-8"))
    monkeypatch.setattr(image_io.subprocess, "run", run)
    image_io._metadata.cache_clear()
    assert image_io._metadata(str(filename), 0, 0)["Make"] == "中文相机"
    command, options = calls[0]
    assert command[0] == str(binary) and command[-4:] == ["-charset", "filename=UTF8", "-@", "-"]
    assert str(filename) not in command and options["input"] == (str(filename) + "\n").encode("utf-8")


def test_frozen_decoder_uses_backend_bootloader(monkeypatch, tmp_path):
    executable = tmp_path / "ShiguangBackend.exe"
    monkeypatch.setattr(image_io.sys, "frozen", True, raising=False)
    monkeypatch.setattr(image_io.sys, "executable", str(executable))
    command = image_io._decoder_command(tmp_path / "照片.jpg", 512, str(tmp_path / "tmp"))
    assert command == [str(executable), "--worker", str((tmp_path / "照片.jpg").absolute()), "512", str(tmp_path / "tmp")]


def test_process_group_options_for_both_platforms(monkeypatch):
    monkeypatch.setattr(compat, "is_windows", lambda: False)
    assert compat.process_group_kwargs() == {"start_new_session": True}
    monkeypatch.setattr(compat, "is_windows", lambda: True)
    monkeypatch.setattr(compat.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
    assert compat.process_group_kwargs() == {"creationflags": 512}


@pytest.mark.parametrize("failure", [None, "access", "alive", "gone"])
def test_windows_tree_cleanup_visits_descendants_and_reports_failures(monkeypatch, windows, failure):
    events = []
    def kill_child():
        events.append("child")
        if failure == "access":
            raise psutil.AccessDenied(101)
        if failure == "gone":
            raise psutil.NoSuchProcess(101)
    child = NS(kill=kill_child)
    root = NS(children=lambda recursive: [child])
    fake = NS(Process=lambda pid: root, NoSuchProcess=psutil.NoSuchProcess,
              AccessDenied=psutil.AccessDenied,
              wait_procs=lambda children, timeout: ([], children if failure == "alive" else []))
    monkeypatch.setattr(compat, "psutil", fake)
    parent = NS(pid=100, kill=lambda: events.append("parent"))
    expected = psutil.AccessDenied if failure == "access" else TimeoutError if failure == "alive" else None
    if expected:
        with pytest.raises(expected):
            compat.terminate_process_tree(parent)
    else:
        compat.terminate_process_tree(parent)
    assert events == ["child", "parent"]


@pytest.mark.parametrize("reason", ["timeout", "cancel", "memory"])
def test_windows_decoder_cleanup_on_failure(tmp_path, monkeypatch, windows, reason):
    monkeypatch.setattr(edition, "DATA", tmp_path)
    real_popen = subprocess.Popen
    workers = []
    def worker(command, **kwargs):
        process = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        workers.append(process)
        return process
    monkeypatch.setattr(image_io.subprocess, "Popen", worker)
    if reason == "memory":
        monkeypatch.setattr(psutil.Process, "memory_info", lambda self: NS(rss=2 * 1024 ** 3))
    start = time.monotonic()
    cancel = (lambda: time.monotonic() - start > .1) if reason == "cancel" else None
    expected = {"timeout": TimeoutError, "cancel": InterruptedError, "memory": MemoryError}[reason]
    with pytest.raises(expected):
        image_io._isolated("mock.raw", 512, cancel, .25 if reason == "timeout" else 3)
    assert workers[0].poll() is not None
    assert not list((tmp_path / "tmp").iterdir())


def test_windows_tree_cleanup_with_real_descendant_on_host(tmp_path, monkeypatch, windows):
    ready = tmp_path / "child.pid"
    script = ("import subprocess,sys,time; from pathlib import Path; "
              "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
              "Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(30)")
    process = subprocess.Popen([sys.executable, "-c", script, str(ready)])
    child = None
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert ready.exists()
        child = psutil.Process(int(ready.read_text()))
        compat.terminate_process_tree(process)
        process.wait(timeout=3)
        assert not child.is_running()
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
        if child and child.is_running():
            child.kill()


@pytest.mark.parametrize("windows_branch", [False, True])
def test_cleanup_failure_is_logged_without_masking_decoder_timeout(tmp_path, monkeypatch, caplog, windows_branch):
    monkeypatch.setattr(edition, "DATA", tmp_path)
    monkeypatch.setattr(compat, "is_windows", lambda: windows_branch)
    real_popen = subprocess.Popen
    workers = []
    def worker(command, **kwargs):
        process = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        workers.append(process)
        return process
    def fail_tree_cleanup(process):
        raise PermissionError("mock descendant access denied")
    monkeypatch.setattr(image_io.subprocess, "Popen", worker)
    monkeypatch.setattr(compat, "terminate_process_tree", fail_tree_cleanup)
    with pytest.raises(TimeoutError, match="图片解码超时"):
        image_io._isolated("mock.raw", 512, None, .1)
    assert workers[0].poll() is not None
    assert "无法完整结束图片解码进程树" in caplog.text
    assert not list((tmp_path / "tmp").iterdir())


def test_directory_sync_skips_windows_handles_but_syncs_unix(tmp_path, monkeypatch):
    monkeypatch.setattr(compat, "is_windows", lambda: False)
    assert compat.sync_directory(tmp_path) is True
    monkeypatch.setattr(compat, "is_windows", lambda: True)
    monkeypatch.setattr(compat.os, "open", lambda *a: pytest.fail("Windows must not open a directory fd"))
    assert compat.sync_directory(tmp_path) is False


@pytest.mark.parametrize("error,expected", [(errno.EINVAL, False), (errno.EIO, None)])
def test_directory_sync_only_suppresses_unsupported_errors(tmp_path, monkeypatch, error, expected):
    monkeypatch.setattr(compat, "is_windows", lambda: False)
    closed = []
    monkeypatch.setattr(compat.os, "open", lambda *a: 123)
    monkeypatch.setattr(compat.os, "close", lambda fd: closed.append(fd))
    monkeypatch.setattr(compat.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(error, "mock")))
    if expected is None:
        with pytest.raises(OSError) as raised:
            compat.sync_directory(tmp_path)
        assert raised.value.errno == error
    else:
        assert compat.sync_directory(tmp_path) is expected
    assert closed == [123]


def test_windows_file_lock_releases_on_interruption(tmp_path, windows):
    lock = tmp_path / "中文.lock"
    with pytest.raises(InterruptedError):
        with compat.file_lock(lock):
            raise InterruptedError("mock interruption")
    with compat.file_lock(lock):
        pass
    assert windows == [(1, 1, 0), (0, 1, 0), (1, 1, 0), (0, 1, 0)]
    assert lock.stat().st_size == 1


def test_native_file_lock_serializes_other_process_and_releases(tmp_path):
    lock, attempting, acquired = (tmp_path / name for name in ("native.lock", "attempting", "acquired"))
    script = ("from pathlib import Path; import sys; from pic_selecter.platform import file_lock; "
              "Path(sys.argv[2]).touch(); "
              "\nwith file_lock(Path(sys.argv[1])): Path(sys.argv[3]).touch()")
    with compat.file_lock(lock):
        process = subprocess.Popen([sys.executable, "-c", script, str(lock), str(attempting), str(acquired)])
        try:
            deadline = time.monotonic() + 5
            while not attempting.exists() and time.monotonic() < deadline:
                time.sleep(.02)
            assert attempting.exists()
            time.sleep(.1)
            assert not acquired.exists()
        except BaseException:
            process.kill()
            process.wait(timeout=3)
            raise
    process.wait(timeout=5)
    assert process.returncode == 0 and acquired.exists()


@pytest.fixture
def windows_rename(monkeypatch, windows):
    rename = os.rename
    def exclusive(source, target):
        if Path(target).exists() or Path(target).is_symlink():
            raise FileExistsError(str(target))
        return rename(source, target)
    monkeypatch.setattr(file_transfers.os, "rename", exclusive)
    monkeypatch.setattr(file_transfers.os, "link", lambda *a: pytest.fail("no Windows hard links"))


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("cross_volume", [False, True])
@pytest.mark.parametrize("interruption", ["copy", "commit", "done"])
def test_windows_transfer_long_chinese_paths_and_recovery(tmp_path, monkeypatch, windows_rename,
                                                        mode, cross_volume, interruption):
    source = tmp_path / "照片 空格.jpg"
    target = tmp_path.joinpath(*(["中文归档目录"] * 14), "照片 空格.jpg")
    source.write_bytes(b"mock image data" * 100)
    original = source.read_bytes()
    monkeypatch.setattr(file_transfers, "_same_volume", lambda *a: not cross_volume)
    commit, write, copy = file_transfers._exclusive_commit, file_transfers._write, file_transfers.shutil.copyfileobj
    def interrupted_commit(src, dst):
        commit(src, dst)
        if interruption == "commit":
            raise SystemExit("power loss after rename")
    def interrupted_write(path, record, mode):
        if interruption == "done" and record["stage"] == "done":
            raise SystemExit("power loss before final journal")
        return write(path, record, mode)
    def interrupted_copy(src, dst, *args):
        if interruption == "copy":
            dst.write(b"partial")
            raise SystemExit("power loss during copy")
        return copy(src, dst, *args)
    # Same-volume moves never copy, so interrupt their rename instead.
    if mode == "move" and not cross_volume and interruption == "copy":
        interruption = "commit"
    with monkeypatch.context() as patch:
        patch.setattr(file_transfers, "_exclusive_commit", interrupted_commit)
        patch.setattr(file_transfers, "_write", interrupted_write)
        patch.setattr(file_transfers.shutil, "copyfileobj", interrupted_copy)
        with pytest.raises(SystemExit):
            file_transfers.transfer(source, target, mode)
    assert source.exists() or target.read_bytes() == original
    assert file_transfers.resume_target(source, target.parent, mode) == target
    file_transfers.transfer(source, target, mode)
    file_transfers.transfer(source, target, mode)
    assert target.read_bytes() == original and source.exists() == (mode == "copy")


def test_windows_move_exdev_fallback_resumes_interrupted_copy(tmp_path, monkeypatch, windows_rename):
    source, target = tmp_path / "source.jpg", tmp_path / "out/target.jpg"
    source.write_bytes(b"original")
    monkeypatch.setattr(file_transfers, "_same_volume", lambda *a: True)
    commit = file_transfers._exclusive_commit
    def cross_device(src, dst):
        if src == source:
            raise OSError(errno.EXDEV, "mock mount changed")
        commit(src, dst)
    monkeypatch.setattr(file_transfers, "_exclusive_commit", cross_device)
    with monkeypatch.context() as patch:
        def interrupted_copy(src, dst, *args):
            dst.write(b"half")
            raise SystemExit("mock interruption")
        patch.setattr(file_transfers.shutil, "copyfileobj", interrupted_copy)
        with pytest.raises(SystemExit):
            file_transfers.transfer(source, target, "move")
    assert source.read_bytes() == b"original" and not target.exists()
    file_transfers.transfer(source, target, "move")
    assert target.read_bytes() == b"original" and not source.exists()


def test_windows_archive_collision_and_locked_file_preserve_source(tmp_path, monkeypatch, windows_rename):
    source, target = tmp_path / "source.jpg", tmp_path / "out/target.jpg"
    source.write_bytes(b"source")
    commit = file_transfers._exclusive_commit
    def locked(src, dst):
        raise PermissionError(errno.EACCES, "mock Windows sharing violation")
    with monkeypatch.context() as patch:
        patch.setattr(file_transfers, "_exclusive_commit", locked)
        with pytest.raises(PermissionError):
            file_transfers.transfer(source, target, "move")
    assert source.read_bytes() == b"source" and not target.exists()
    def collision(src, dst):
        dst.write_bytes(b"external file")
        commit(src, dst)
    with monkeypatch.context() as patch:
        patch.setattr(file_transfers, "_exclusive_commit", collision)
        with pytest.raises(FileExistsError):
            file_transfers.transfer(source, target, "move")
    assert source.read_bytes() == b"source" and target.read_bytes() == b"external file"


@pytest.mark.parametrize("writer", ["app", "config", "directory"])
@pytest.mark.parametrize("platform", ["native", "windows"])
def test_atomic_json_failure_retains_previous_state_then_recovers(tmp_path, monkeypatch, writer, platform):
    monkeypatch.setattr(compat, "is_windows", lambda: platform == "windows")
    path = tmp_path.joinpath(*(["中文状态目录"] * 12), "任务.json")
    path.parent.mkdir(parents=True)
    path.write_text('{"old":"中文状态"}', encoding="utf-8")
    def save(value):
        if writer == "app": app._atomic_json_write(path, value)
        elif writer == "config": llm_config._write(path, value, 0o600)
        else: data_directory.atomic_json(path, value)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError("mock sharing violation")))
        with pytest.raises(PermissionError):
            save({"new": "中文恢复"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"old": "中文状态"}
    assert list(path.parent.iterdir()) == [path]
    save({"new": "中文恢复"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"new": "中文恢复"}


def test_windows_registry_recovers_interrupted_task(tmp_path, monkeypatch, windows):
    monkeypatch.setattr(app, "DATA", tmp_path)
    monkeypatch.setenv("PIC_SELECTER_NO_REGISTRY", "0")
    job = app.JobState(folder=str(tmp_path / "中文照片"), dry_run=True, job_id="win-resume",
                       status="scanning", worker_active=True)
    monkeypatch.setattr(app, "JOBS", {job.job_id: job})
    monkeypatch.setattr(app, "JOB", None)
    monkeypatch.setattr(app, "SESSION", None)
    monkeypatch.setattr(app, "ACTIVE_JOB", None)
    assert app.save_jobs_registry(force=True, strict=True)
    app.JOBS.clear()
    app.load_jobs_registry()
    recovered = app.JOBS[job.job_id]
    assert recovered.status == "interrupted" and not recovered.worker_active
    assert recovered.folder == job.folder
