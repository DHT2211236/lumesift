"""Conservative admission on the actual destination volume; writes still handle ENOSPC."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import shutil
import threading

LOCK = threading.RLock()
RESERVED = {}
HEADROOM = 64 * 1024 * 1024


def volume(path):
    path = Path(path).absolute()
    while not path.exists():
        path = path.parent
    return path, path.stat().st_dev


def check_space(path, size=0):
    root, device = volume(path)
    with LOCK:
        if shutil.disk_usage(root).free < max(0, size) + RESERVED.get(device, 0) + HEADROOM:
            raise OSError(errno.ENOSPC, "磁盘空间不足，请释放空间后继续", str(root))
    return device


@contextmanager
def reserve(path, size):
    size = max(0, size)
    with LOCK:
        device = check_space(path, size)
        RESERVED[device] = RESERVED.get(device, 0) + size
    try:
        yield
    finally:
        with LOCK:
            RESERVED[device] -= size
            if not RESERVED[device]:
                del RESERVED[device]
