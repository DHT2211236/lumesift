"""Install the reviewed CPU resolution into a new, dedicated Windows venv."""

import argparse
from pathlib import Path
import platform
import re
import struct
import subprocess
import sys
import venv


HERE = Path(__file__).resolve().parent
# These three projects install into the same cv2 namespace. The contrib wheel
# supplies both transitive aliases; installing their wheels too can break saliency.
OPENCV_ALIASES = re.compile(r'^opencv-python(?:-headless)?==', re.IGNORECASE)


def cpu_install_lines(text):
    return [line for line in text.splitlines() if not OPENCV_ALIASES.match(line)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--venv', type=Path, required=True, help='new local directory')
    args = parser.parse_args()
    if (sys.platform != 'win32' or platform.machine().lower() not in {'amd64', 'x86_64'}
            or struct.calcsize('P') != 8 or sys.version_info[:2] != (3, 11)):
        parser.error('请使用 Windows x64 Python 3.11。')
    target = args.venv.resolve()
    if target.exists() or target.drive.startswith('\\\\'):
        parser.error('请选择尚不存在的本地目录，不使用或覆盖原环境。')
    locked = (HERE / 'requirements-cpu.lock.txt').read_text(encoding='utf-8')
    venv.create(target, with_pip=True)
    exact = target / 'requirements-resolved.txt'
    exact.write_text('\n'.join(cpu_install_lines(locked)) + '\n', encoding='utf-8')
    python = target / 'Scripts/python.exe'
    subprocess.run([python, '-m', 'pip', '--isolated', 'install', '--no-deps', '-r', exact], check=True)
    subprocess.run([python, '-c', 'import cv2, torch, onnxruntime, rawpy, pillow_heif, PIL, webview, pyvips; '
                    'assert hasattr(cv2, "saliency"); assert torch.version.cuda is None; '
                    'assert "CPUExecutionProvider" in onnxruntime.get_available_providers(); '
                    'print("Windows CPU imports OK")'], check=True)
    print(f'Windows CPU 环境：{python}')


if __name__ == '__main__':
    main()
