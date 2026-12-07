"""Create an allowlisted, private Windows development handoff (not a release)."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import zipfile


ROOT = Path(__file__).resolve().parents[1]
TOP_LEVEL = ('app.py', 'main.py', 'README-2.3.md', 'pyproject.toml')
TREES = {'windows': {'.py', '.md', '.cmd', '.spec', '.nsi', '.in', '.txt'},
         'pic_selecter': {'.py', '.md'}, 'static': {'.js', '.css', '.html', '.md', '.png', '.svg'},
         'assets': {'.png', '.svg'}, 'tests': {'.py', '.mjs'}}
PATTERNS = re.compile(rb'\bsk-[A-Za-z0-9_-]{24,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[A-Z0-9]{16}\b|\bghp_[A-Za-z0-9]{30,}')


def source_files(root):
    for prefix, extensions in TREES.items():
        for path in (root / prefix).rglob('*'):
            relative = path.relative_to(root)
            if (path.is_file() and not any(part.startswith('.') or part in {'__pycache__', 'fgaesq'} for part in relative.parts)
                    and (path.suffix.lower() in extensions or (prefix == 'static' and path.name == 'LICENSE'))):
                yield relative
    yield from map(Path, TOP_LEVEL)


def create(root, output):
    members = {}
    for relative in sorted(set(source_files(root))):
        source = root / relative
        if source.resolve() != source or source.is_symlink():
            raise ValueError(f'不允许将符号链接加入交接包：{relative}')
        data = source.read_bytes()
        if relative.suffix.lower() not in {'.png'} and PATTERNS.search(data):
            raise ValueError(f'文件有疑似密钥，停止打包，未输出密钥内容：{relative}')
        members[relative.as_posix()] = data
    manifest = {name: {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()} for name, data in members.items()}
    manifest_path = 'WINDOWS-HANDOFF-MANIFEST.json'
    with zipfile.ZipFile(output, mode='x', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name, data in members.items():
            z.writestr(name, data)
        z.writestr(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
    with zipfile.ZipFile(output) as z:
        if z.testzip() or set(z.namelist()) != set(members) | {manifest_path}:
            raise ValueError('交接包完整性检查失败。')
        for name, entry in manifest.items():
            if hashlib.sha256(z.read(name)).hexdigest() != entry['sha256']:
                raise ValueError(f'交接成员校验失败：{name}')
    return len(members)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print(f'已校验源码交接包：{args.output}（{create(ROOT, args.output)} 个源码和资源文件）')


if __name__ == '__main__':
    main()
