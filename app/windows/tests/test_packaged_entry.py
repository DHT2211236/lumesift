import hashlib
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

WINDOWS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WINDOWS))
import build_windows
import prepare_cpu
import release_entry


class PackagedEntry(unittest.TestCase):
    def test_opencv_wheels_never_overlap(self):
        self.assertEqual(prepare_cpu.cpu_install_lines('\n'.join([
            'opencv-python==5.0', 'opencv-python-headless==5.0', 'opencv-contrib-python==4.14',
            'torch==2.15+cpu'])), ['opencv-contrib-python==4.14', 'torch==2.15+cpu'])

    def dispatch(self, executable, args):
        with patch.object(sys, 'executable', executable), patch.object(sys, 'argv', [executable, *args]), \
                patch.object(release_entry.multiprocessing, 'freeze_support') as support:
            result = release_entry.main()
            support.assert_called_once()
            return result

    def test_desktop_calls_packaged_window_entry(self):
        desktop = Mock(return_value=0)
        with patch.dict(sys.modules, {'desktop': SimpleNamespace(main=desktop)}):
            self.assertEqual(self.dispatch('Shiguang.exe', []), 0)
        desktop.assert_called_once_with(packaged=True)

    def test_backend_accepts_loopback_and_strips_dispatch_flag(self):
        def serve():
            self.assertEqual(sys.argv[1:], ['--host', '127.0.0.1', '--port', '5073', '--no-browser'])
        with patch.dict(sys.modules, {'_backend': SimpleNamespace(main=serve)}):
            self.assertEqual(self.dispatch('ShiguangBackend.exe', ['--shiguang-backend', '--host', '127.0.0.1',
                                                                 '--port', '5073', '--no-browser']), 0)
            self.assertEqual(self.dispatch('ShiguangBackend.exe', ['--shiguang-backend', '--host', '0.0.0.0']), 2)

    def test_worker_does_not_enter_window_or_server(self):
        worker = Mock()
        args = ['--worker', '照片.jpg', '256', 'test work']
        with patch.dict(sys.modules, {'pic_selecter.image_io': SimpleNamespace(_worker=worker)}):
            self.assertEqual(self.dispatch('ShiguangBackend.exe', args), 0)
        worker.assert_called_once_with(args)

    def test_installer_removal_only_lists_manifest_files(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / '_internal').mkdir()
            (root / '_internal/文件.dll').write_bytes(b'dll')
            rows = build_windows.manifest(root)
            self.assertEqual(rows, [{'path': '_internal/文件.dll', 'bytes': 3,
                                     'sha256': hashlib.sha256(b'dll').hexdigest()}])
            target = root / 'remove.nsh'
            build_windows.write_nsis_uninstall(rows, target)
            self.assertEqual(target.read_text(encoding='utf-8-sig').splitlines(),
                             ['Delete "$INSTDIR\\_internal\\文件.dll"', 'RMDir "$INSTDIR\\_internal"'])
            with self.assertRaises(ValueError):
                build_windows.write_nsis_uninstall([{'path': '../outside'}], target)
