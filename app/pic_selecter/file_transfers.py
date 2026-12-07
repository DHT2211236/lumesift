"""Durable, exclusive file commits; journal files are task data, never caches."""
import ctypes
import errno
import hashlib
import json
import logging
import os
import shutil
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

from .edition import DATA
from .llm_config import _write as _write_json
from . import file_checks, platform as platform_compat, source_relocation

ROOT = DATA / "file_transfers"
LOCK = threading.RLock()
MAX_TRANSFERS = 4
BUFFER_BYTES = 1024 * 1024
_SLOTS = threading.BoundedSemaphore(MAX_TRANSFERS)
_PATH_LOCKS = tuple(threading.RLock() for _ in range(256))
_HELD = threading.local()
_METRIC = ContextVar("transfer_metric", default=None)
_METRICS_LOCK = threading.Lock()
_RECENT = deque(maxlen=64)
_TOTALS = dict(attempts=0, completed=0, failed=0, copied_bytes=0,
               elapsed_seconds=0.0, wait_seconds=0.0, active=0, peak_active=0)
_OWNER = ContextVar("transfer_owner", default=None)
_UNSUPPORTED = {errno.ENOTSUP, errno.ENOSYS, errno.EINVAL}


class OwnershipError(ValueError):
    pass


@contextmanager
def operation_lock(*paths):
    """Hold both paths through a transfer or undo, including its receipt checks.

    Fixed stripes bound lock files and memory. Shared legacy locking also excludes
    older processes using the original global exclusive lock. Windows keeps the
    exclusive compatibility path until shared locking is available there.
    Nested guards must be subsets; worker threads acquire their own guards.
    """
    indexes = sorted({hashlib.sha256(file_checks.normalized(p).casefold().encode()).digest()[0]
                      for p in paths})
    held = getattr(_HELD, "indexes", set())
    remaining = [index for index in indexes if index not in held]
    if held and remaining:
        raise ValueError("嵌套文件锁必须包含在外层已锁定的源和目标中")
    with ExitStack() as stack:
        if not held:
            if platform_compat.is_windows():
                stack.enter_context(LOCK)
                stack.enter_context(platform_compat.file_lock(ROOT / ".lock"))
            else:
                import fcntl
                ROOT.mkdir(parents=True, exist_ok=True)
                stream = stack.enter_context((ROOT / ".lock").open("a+b"))
                fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
        for index in remaining:
            stack.enter_context(_PATH_LOCKS[index])
            stack.enter_context(platform_compat.file_lock(ROOT / "locks" / f"{index:03}.lock"))
        _HELD.indexes = held | set(indexes)
        try:
            yield
        finally:
            _HELD.indexes = held


def metrics_snapshot():
    """Bounded, path-free process metrics; copied bytes count actual stream writes."""
    with _METRICS_LOCK:
        return dict(_TOTALS, limit=MAX_TRANSFERS, buffer_bytes=BUFFER_BYTES,
                    recent=[dict(item) for item in _RECENT])


def reset_metrics():
    with _METRICS_LOCK:
        if _TOTALS["active"]:
            raise ValueError("文件转移仍在进行，不能重置统计")
        for key in _TOTALS:
            _TOTALS[key] = 0
        _RECENT.clear()


def _copy_to_stream(source, stream):
    start = stream.tell()
    try:
        with source.open("rb") as original:
            shutil.copyfileobj(original, stream, BUFFER_BYTES)
    finally:
        metric = _METRIC.get()
        if metric is not None:
            metric["copied_bytes"] += max(0, stream.tell() - start)


def digest(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def _proof(path):
    return file_checks.operation_identity(path) if file_checks.current() == "filename" else digest(path)


def _matches(path, record, *, source=False):
    policy = record.get("file_check_mode", "content")
    if policy != file_checks.current() and file_checks.current() != "filename":
        raise ValueError("归档回执检查方式不同，不能自动确认或删除文件")
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        return False
    if source and record.get("source_identity") and not _owned(p, record["source_identity"]):
        return False
    if file_checks.current() == "filename" and (not source or policy != "filename"):
        stat = p.stat()
        expected = record.get("stamp") if source else record.get("destination_stamp", record.get("stamp"))
        return [stat.st_size, stat.st_mtime_ns] == expected
    if file_checks.current() == "filename":
        devices = [v[0] for key in ("publish_identity", "temp_identity", "source_identity")
                   if (v := record.get(key))]
        return file_checks.operation_matches(p, record["hash"], devices=devices)
    return _proof(p) == record["hash"]


def _journal(src, parent, mode):
    identity = json.dumps([source_relocation.logical(os.path.abspath(src)),
                           source_relocation.logical(str(Path(parent).absolute())), mode])
    return ROOT / (hashlib.sha256(identity.encode()).hexdigest() + ".json")


def _write(path, record, permissions):
    _write_json(path, {**record, **{name: source_relocation.logical(record[name])
                                  for name in ("src", "dst", "temp") if name in record}}, permissions)


def for_state(function):
    @wraps(function)
    def run(state, *args, **kwargs):
        owner = next((v for v in (state, *args, *kwargs.values()) if hasattr(v, "selection_config")), None)
        if owner is None:
            return function(state, *args, **kwargs)
        allowed = {(str(Path(e["src"]).absolute()), str(Path(e["dst"]).absolute()))
                   for group in owner.groups for e in group.move_log}
        token = _OWNER.set((owner.archive_owner or owner.job_id or "folder:" + str(Path(owner.folder).absolute()), allowed))
        try:
            return function(state, *args, **kwargs)
        finally:
            _OWNER.reset(token)
    return run


def _read(src, parent, mode):
    path = _journal(src, parent, mode)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return path, None
    record.update({name: source_relocation.physical(record[name]) for name in ("src", "dst", "temp") if name in record})
    scope = _OWNER.get()
    if (scope and record.get("owner") != scope[0]
            and (record.get("owner") or (record.get("src"), record.get("dst")) not in scope[1])):
        if record.get("stage") == "done" and not Path(record["dst"]).exists() and Path(src).is_file():
            return path, None  # A different task already undid its transfer.
        raise OwnershipError("归档回执属于其他任务或缺少任务归属，已保留既有文件")
    return path, record


def resume_target(src, parent, mode):
    with operation_lock(src):
        _, record = _read(src, parent, mode)
        if record and (record["stage"] != "done" or Path(record["dst"]).exists()):
            return Path(record["dst"])
        return None


def committed_target(src, parent, mode):
    """Require the owned inode and the saved policy's proof after source removal."""
    with operation_lock(src):
        _, record = _read(src, parent, mode)
        if record and _committed(record):
            return Path(record["dst"])
        return None


def _owned(path, expected):
    """Exclusive-publication inode plus exact receipt path; device is mount-local."""
    p = Path(path)
    return bool(expected and not p.is_symlink() and p.is_file() and p.stat().st_ino == expected[1])


def legacy_devices(src, parent, mode):
    with operation_lock(src):
        _, record = _read(src, parent, mode)
        if not record or record.get("src") != str(Path(src).absolute()) or record.get("mode") != mode:
            return []
        if Path(record["dst"]).parent != Path(parent).absolute():
            return []
        return [v[0] for key in ("publish_identity", "temp_identity", "source_identity") if (v := record.get(key))]


def _committed(record):
    target = Path(record["dst"])
    expected = record.get("publish_identity") or record.get("temp_identity")
    if target.is_symlink() or not target.is_file() or not expected:
        return False
    return _owned(target, expected) and _matches(target, record)


def inspect(src, parent, mode):
    """Read-only recovery evidence; never finish a move or delete a partial file."""
    with operation_lock(src):
        _, record = _read(src, parent, mode)
        if record is None:
            return None
        if record.get("src") != str(Path(src).absolute()) or record.get("mode") != mode:
            raise ValueError("归档日志归属不符，已保留文件")
        target = Path(record["dst"])
        if target.parent != Path(parent).absolute():
            raise ValueError("归档日志目标目录不符，已保留文件")
        if target.exists() or target.is_symlink():
            if not _committed(record):
                if record.get("stage") == "publishing" and not target.is_symlink() and Path(src).is_file():
                    if (_owned(target, record.get("publish_identity"))
                            and _matches(src, record, source=True)):
                        return dict(status="pending", target=str(target), last_error=record.get("last_error"))
                raise ValueError("目标文件未通过归档日志校验：" + str(target))
            return dict(status="committed", target=str(target), hash=_proof(target),
                        file_check_mode=record.get("file_check_mode", "content"))
        if not Path(src).is_file():
            raise ValueError("原文件和归档目标均无法访问：" + str(src))
        return dict(status="pending", target=str(target), last_error=record.get("last_error"))


def _sync_directory(path):
    return platform_compat.sync_directory(path)


def _exclusive_commit(source, target):
    if platform_compat.is_windows():
        # Windows rename is exclusive and works on filesystems without hard links.
        os.rename(source, target)
    elif sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(os.fsencode(source), os.fsencode(target), 4):  # SDK: RENAME_EXCL
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(target))
    else:
        os.link(source, target)
        source.unlink()


def _same_volume(source, target):
    return source.stat().st_dev == target.parent.stat().st_dev


def _publish(source, target, journal, record):
    try:
        _exclusive_commit(source, target)
        return
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED:
            raise
    # Some SMB servers reject RENAME_EXCL. O_EXCL still prevents overwrites;
    # the owned destination stays incomplete until its full digest is verified.
    metric = _METRIC.get()
    if metric is not None:
        metric["route"] = "exclusive_copy_fallback"
    from .storage import reserve
    with reserve(target.parent, source.stat().st_size), target.open("xb") as stream:
        stat = os.fstat(stream.fileno())
        record["publish_identity"] = [stat.st_dev, stat.st_ino]
        record["stage"] = "publishing"
        _write(journal, record, 0o600)
        _copy_to_stream(source, stream)
        stream.flush()
        os.fsync(stream.fileno())
    shutil.copystat(source, target)
    if not _committed(record):
        raise ValueError("网络盘目标校验失败，已保留原文件与恢复记录")


def transfer(src, dst, mode):
    queued = time.monotonic()
    metric = dict(mode=mode, copied_bytes=0, file_bytes=0, route="resume", status="failed")
    token = _METRIC.set(metric)
    try:
        with operation_lock(src, dst), _SLOTS:
            started = time.monotonic()
            metric["wait_seconds"] = started - queued
            with _METRICS_LOCK:
                _TOTALS["active"] += 1
                _TOTALS["peak_active"] = max(_TOTALS["peak_active"], _TOTALS["active"])
            try:
                result = _transfer(src, dst, mode)
                metric["status"] = "completed"
                return result
            except (OSError, ValueError) as exc:
                logging.getLogger("pic_selecter").error("归档失败 source=%s target=%s errno=%s reason=%s",
                                                        src, dst, getattr(exc, "errno", None), exc)
                try:
                    journal, record = _read(src, Path(dst).absolute().parent, mode)
                    if record:
                        record["last_error"] = dict(errno=getattr(exc, "errno", None), reason=str(exc), at=time.time())
                        _write(journal, record, 0o600)
                except (OSError, ValueError):
                    logging.getLogger("pic_selecter").exception("无法保存归档失败回执，已保留原错误")
                raise
            finally:
                metric["elapsed_seconds"] = time.monotonic() - started
                metric["bytes_per_second"] = metric["copied_bytes"] / max(metric["elapsed_seconds"], 1e-9)
                with _METRICS_LOCK:
                    _TOTALS["active"] -= 1
                    _TOTALS["attempts"] += 1
                    _TOTALS[metric["status"]] += 1
                    for name in ("copied_bytes", "elapsed_seconds", "wait_seconds"):
                        _TOTALS[name] += metric[name]
                    _RECENT.append(metric)
                logging.getLogger("pic_selecter").info("归档传输统计 %s", metric)
    finally:
        _METRIC.reset(token)
        file_checks.invalidate_inventory(src, dst)


def _transfer(src, dst, mode):
    source, target = Path(src).absolute(), Path(dst).absolute()
    if mode not in {"copy", "move"} or source == target:
        raise ValueError("无效的文件转移")
    if source.is_symlink():
        raise ValueError("源文件为符号链接，请选择实际照片后归档")
    with operation_lock(source, target):
        journal, record = _read(source, target.parent, mode)
        if record and record["stage"] == "done" and not Path(record["dst"]).exists() and source.exists():
            record = None  # A completed transfer was undone; begin a new operation.
        if record and record["dst"] != str(target):
            raise ValueError("存在尚未完成的归档，请继续原目标")
        target.parent.mkdir(parents=True, exist_ok=True)
        if not record:
            if target.exists() or target.is_symlink():
                raise FileExistsError(str(target))
            stamp = source.stat()
            record = dict(src=str(source), dst=str(target), mode=mode, hash=_proof(source),
                          file_check_mode=file_checks.current(),
                          source_identity=[stamp.st_dev, stamp.st_ino],
                          stamp=[stamp.st_size, stamp.st_mtime_ns], stage="prepared",
                          temp=str(target.parent / (".shiguang-transfer-" + uuid.uuid4().hex + ".part")))
            if _OWNER.get():
                record["owner"] = _OWNER.get()[0]
            _write(journal, record, 0o600)
        if source.exists() and not _matches(source, record, source=True):
            raise ValueError("源文件在归档期间发生变化，已保留文件")
        metric = _METRIC.get()
        if metric is not None:
            metric["file_bytes"] = record["stamp"][0]
        if record.get("publish_identity") and not _committed(record) and target.exists():
            if record.get("stage") != "publishing":
                raise ValueError("已归档目标内容变化，已保留文件与撤销记录")
            if not _owned(target, record["publish_identity"]):
                raise ValueError("网络盘归档目标身份变化，已保留文件")
            if not source.is_file():
                raise ValueError("原文件无法访问，已保留未完成的归档目标")
            target.unlink()  # Only our journal-owned, incomplete exclusive copy.
            record.pop("publish_identity")
            record["stage"] = "prepared"
            _write(journal, record, 0o600)
        if not _committed(record):
            if target.exists() or target.is_symlink():
                raise FileExistsError("目标已被其他文件占用，已保留：" + str(target))
            if mode == "move" and not Path(record["temp"]).exists() and _same_volume(source, target):
                stat = source.stat()
                record["temp_identity"] = [stat.st_dev, stat.st_ino]
                _write(journal, record, 0o600)
                try:
                    _exclusive_commit(source, target)
                except OSError as exc:
                    if exc.errno not in {errno.EXDEV, *_UNSUPPORTED}:
                        raise
                    # A mount can change after the volume check; retain the
                    # existing verified-copy journal path for cross-volume moves.
                else:
                    if metric is not None:
                        metric["route"] = "rename"
                    _sync_directory(source.parent)
                    _sync_directory(target.parent)
                    if not _committed(record):
                        raise ValueError("移动后校验失败，目标文件已保留，请检查外部修改")
                    record["stage"] = "committed"
                    _write(journal, record, 0o600)
                    record["stage"] = "done"
                    _write(journal, record, 0o600)
                    return
            temporary = Path(record["temp"])
            if temporary.exists():
                if not _owned(temporary, record.get("temp_identity")):
                    raise ValueError("归档临时文件身份变化，已保留")
                temporary.unlink()
            from .storage import reserve
            if metric is not None:
                metric["route"] = "copy"
            with reserve(target.parent, source.stat().st_size), temporary.open("xb") as stream:
                stat = os.fstat(stream.fileno())
                record["temp_identity"] = [stat.st_dev, stat.st_ino]
                _write(journal, record, 0o600)
                _copy_to_stream(source, stream)
                stream.flush()
                os.fsync(stream.fileno())
            shutil.copystat(source, temporary)
            stamp = temporary.stat()
            if stamp.st_size != record["stamp"][0]:
                raise ValueError("复制大小不符，原文件已保留")
            # SMB may round copied timestamps; retain exact source and destination stamps separately.
            record["destination_stamp"] = [stamp.st_size, stamp.st_mtime_ns]
            if not _matches(temporary, record) or not _matches(source, record, source=True):
                raise ValueError("复制校验失败，原文件已保留")
            _write(journal, record, 0o600)
            _publish(temporary, target, journal, record)
            _sync_directory(target.parent)
        record["stage"] = "committed"
        _write(journal, record, 0o600)
        if mode == "move" and source.exists():
            if not _matches(source, record, source=True):
                raise ValueError("源文件已变化，未删除原文件")
            if not _committed(record):
                raise ValueError("归档目标在删除原文件前发生变化，已保留原文件")
            source.unlink()
            _sync_directory(source.parent)
        record["stage"] = "done"
        _write(journal, record, 0o600)
        temporary = Path(record["temp"])
        if record.get("publish_identity") and temporary.is_file() and not temporary.is_symlink():
            if _owned(temporary, record.get("temp_identity")) and _matches(temporary, record):
                temporary.unlink()
