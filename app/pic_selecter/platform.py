"""Small platform boundaries used by durable backend operations."""
from __future__ import annotations

import contextlib
import errno
import os
import shutil
import signal
import subprocess
from pathlib import Path

import psutil


def is_windows() -> bool:
    return os.name == "nt"


def exiftool_command(executable: Path, *arguments) -> list[str]:
    """Use the Windows standalone binary, or Perl for the existing Unix script."""
    executable = Path(executable)
    arguments = [str(argument) for argument in arguments]
    if not is_windows():
        perl = "/usr/bin/perl" if Path("/usr/bin/perl").is_file() else shutil.which("perl")
        if not perl:
            raise FileNotFoundError("ExifTool requires Perl")
        return [perl, str(executable), *arguments]
    candidates = [executable] if executable.suffix.lower() == ".exe" else [
        executable.with_suffix(".exe"),
        executable.parent / "windows_exiftool.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return [str(candidate), *arguments]
    perl = shutil.which("perl")
    if perl and executable.is_file():
        return [perl, str(executable), *arguments]
    raise FileNotFoundError("ExifTool requires exiftool.exe or Perl on PATH")


def process_group_kwargs() -> dict:
    if is_windows():
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return {"creationflags": flags} if flags else {}
    return {"start_new_session": True}


def _kill_windows_tree(process) -> None:
    failures = []
    try:
        root = psutil.Process(process.pid)
        children = root.children(recursive=True)
    except psutil.NoSuchProcess:
        children = []
    except psutil.AccessDenied as exc:
        children = []
        failures.append(exc)
    for child in reversed(children):
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied as exc:
            failures.append(exc)
    try:
        process.kill()
    except ProcessLookupError:
        pass
    _, alive = psutil.wait_procs(children, timeout=2)
    if failures:
        raise failures[0]
    if alive:
        raise TimeoutError("Decoder descendants did not exit")


def terminate_process_tree(process) -> None:
    if is_windows():
        _kill_windows_tree(process)
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


_UNSUPPORTED_DIRECTORY_SYNC = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}


def sync_directory(path: Path) -> bool:
    """Sync directory metadata on Unix; Windows has no portable directory fsync."""
    if is_windows():
        return False
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        if exc.errno in _UNSUPPORTED_DIRECTORY_SYNC:
            return False
        raise
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno in _UNSUPPORTED_DIRECTORY_SYNC:
                return False
            raise
    finally:
        os.close(fd)
    return True


@contextlib.contextmanager
def file_lock(path: Path):
    """Cross-process lock using the platform primitive; caller keeps thread locking."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if is_windows():
            import msvcrt
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if is_windows():
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
