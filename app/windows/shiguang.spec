# One onedir payload for two bootloaders: share DLLs/models instead of duplicating them.
import os
from importlib.metadata import distribution
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

root = Path(SPECPATH).parent
runtime = Path(os.environ['SHIGUANG_WIN_BUILD_RESOURCES'])
datas = [(str(root / 'static'), 'static'), (str(root / 'assets'), 'assets'),
         (str(runtime / 'exiftool'), 'tools/exiftool'), (str(runtime / 'release.json'), '.')]
binaries, hidden = [], ['app', 'desktop', 'service', '_backend', '_job', '_libvips', 'webview.platforms.winforms',
                         'transformers.models.dinov2.modeling_dinov2']
# The locked Windows pyvips-binary wheel installs its DLL at the site-packages
# root, not under the pyvips package discovered by collect_all().
vips_dist = distribution('pyvips-binary')
vips_dlls = [vips_dist.locate_file(file) for file in (vips_dist.files or [])
             if file.name.lower().startswith('libvips-') and file.suffix.lower() == '.dll']
if not vips_dlls or not all(dll.is_file() for dll in vips_dlls):
    raise SystemExit('Windows libvips DLL missing; run prepare_cpu.py in a clean x64 venv.')
binaries += [(str(dll), '.') for dll in vips_dlls]
for module in ('webview', 'pillow_heif', 'pillow_jxl', 'pyvips', 'rawpy', 'onnxruntime', 'pyiqa', 'insightface'):
    more_data, more_binary, more_hidden = collect_all(module)
    datas += more_data
    binaries += more_binary
    hidden += more_hidden
hidden += collect_submodules('pic_selecter', filter=lambda name: not name.startswith('pic_selecter.vendor.fgaesq'))
datas += copy_metadata('pywebview')
a = Analysis([str(root / 'windows/release_entry.py')], pathex=[str(root), str(root / 'windows')],
             binaries=binaries, datas=datas, hiddenimports=hidden, excludes=['pic_selecter.vendor.fgaesq'])
pyz = PYZ(a.pure)
desktop = EXE(pyz, a.scripts, [], exclude_binaries=True, name='Shiguang', console=False,
              upx=False, contents_directory='_internal')
backend = EXE(pyz, a.scripts, [], exclude_binaries=True, name='ShiguangBackend', console=True,
              upx=False, contents_directory='_internal')
coll = COLLECT(desktop, backend, a.binaries, a.datas, upx=False, name='Shiguang')
