"""Shared PyInstaller module graph; the desktop and backend use separate bootloaders."""

import multiprocessing
from pathlib import Path
import sys


def main():
    multiprocessing.freeze_support()
    backend_bootloader = Path(sys.executable).stem.casefold() == "shiguangbackend"
    if backend_bootloader:
        if sys.argv[1:2] == ["--worker"] and len(sys.argv) == 5:
            from pic_selecter.image_io import _worker
            _worker(sys.argv[1:])
            return 0
        if sys.argv[1:4] == ["--shiguang-backend", "--host", "127.0.0.1"]:
            from _backend import main as serve
            del sys.argv[1]
            try:
                serve()
            except KeyboardInterrupt:
                pass
            return 0
        return 2
    from desktop import main as desktop
    return desktop(packaged=True)


if __name__ == "__main__":
    raise SystemExit(main())
