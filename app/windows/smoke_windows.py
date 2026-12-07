"""Validate a Windows frozen backend and decoder without contacting an API."""

import argparse
import json
from pathlib import Path
import socket
import subprocess
import sys
from unittest.mock import patch

from PIL import Image

from service import Backend, child_environment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', type=Path, required=True, help='built folder containing both EXEs')
    parser.add_argument('--work', type=Path, required=True, help='new local verification directory')
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('此测试必须实际运行于 Windows。')
    root, work = args.app.resolve(), args.work.resolve()
    if work.exists() or work.drive.startswith('\\\\') or work.is_relative_to(root):
        parser.error('请选择应用目录以外、尚不存在的本地目录。')
    if not (root / 'Shiguang.exe').is_file():
        parser.error('缺少 Shiguang.exe。')
    work.mkdir(parents=True)
    data = work / '隔离任务 数据'
    data.mkdir()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    backend = Backend(root / '_internal', data, port)
    try:
        with patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', str(root / 'Shiguang.exe')):
            backend.start()
        backend.prepare_close()
    finally:
        backend.stop()

    fixture = work / '中文 样片.jpg'
    with Image.new('RGB', (120, 60), '#a75a31') as image:
        exif = image.getexif()
        exif[271] = 'Shiguang QA Camera'
        image.save(fixture, exif=exif)
    target = work / '解码 输出'
    target.mkdir()
    env = child_environment(data)
    subprocess.run([root / 'ShiguangBackend.exe', '--worker', fixture, '64', target],
                   env=env, check=True, timeout=60)
    info = json.loads((target / 'result.json').read_text(encoding='utf-8'))
    if 'error' in info or info.get('source_size') != [120, 60]:
        raise RuntimeError(f'冻结解码失败：{info}')
    with Image.open(target / 'image.png') as image:
        if image.size != (64, 32):
            raise RuntimeError('冻结解码返回了错误尺寸。')
    tool = root / '_internal/tools/exiftool/exiftool.exe'
    def run_exiftool(*arguments):
        return subprocess.run([tool, *arguments, '-charset', 'filename=UTF8', '-@', '-'],
                              input=(str(fixture) + '\n').encode('utf-8'), env=env,
                              capture_output=True, check=True, timeout=20).stdout

    run_exiftool('-overwrite_original', '-XMP-xmp:Rating=3')
    metadata = json.loads(run_exiftool('-j', '-Make', '-XMP-xmp:Rating'))[0]
    if metadata.get('Make') != 'Shiguang QA Camera' or metadata.get('Rating') != 3:
        raise RuntimeError('Windows ExifTool 未正确读取中文路径的拍摄参数和写入后的星级。')
    (work / 'PASS.json').write_text(json.dumps({'backend': 'passed', 'shutdown_handshake': 'passed',
        'isolated_jpeg_worker': 'passed', 'exiftool_chinese_filename_rating': 'passed',
        'checkpoint_resume': 'not tested', 'gui': 'not tested'},
        ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'Windows 自动冒烟通过：{work / "PASS.json"}')


if __name__ == '__main__':
    main()
