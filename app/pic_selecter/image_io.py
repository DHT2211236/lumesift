"""Shared, bounded image decoding. Original files are always opened read-only."""
from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from functools import lru_cache

from PIL import Image, ImageCms, ImageOps

from . import platform as platform_compat
from .image_work import bounded

JPEG_EXTS = {'.jpg', '.jpeg', '.jpe', '.jfif'}
RAW_EXTS = {'.cr2', '.cr3', '.crw', '.nef', '.nrw', '.arw', '.srf', '.sr2',
            '.dng', '.raf', '.orf', '.rw2', '.pef', '.rwl', '.srw', '.x3f',
            '.3fr', '.fff', '.iiq', '.mos', '.mrw', '.erf', '.mef', '.dcr',
            '.kdc', '.raw', '.bay', '.cap', '.mdc', '.obm'}
IMAGE_EXTS = JPEG_EXTS | {'.png', '.heic', '.heif', '.hif', '.avif', '.webp',
            '.bmp', '.tif', '.tiff', '.jxl', '.jp2', '.j2k', '.jpf', '.jpx',
            '.gif', '.tga', '.ppm', '.pgm', '.pbm', '.pnm', '.mpo', '.psd'}
DECODER_VERSION = 2
_slots = threading.BoundedSemaphore(2)
_context = threading.local()


class ImageDecodeError(ValueError):
    """A readable source that no available decoder can interpret."""


HEADER_CORRUPT = 'header_corrupt'
# G6：这项检查只能证明「开头认不出」，证明不了「损坏」；原因按实际写，接口类别键不变。
HEADER_CORRUPT_REASON = '文件开头不符合任何已知图像格式，无法解码'
# 已知图像容器开头的签名；只有一个都对不上、且该扩展名的格式本来就有固定开头签名时，才归入此类。
_SIGNATURES = (b'\xff\xd8\xff', b'II*\x00', b'MM\x00*', b'II+\x00', b'MM\x00+', b'IIRO', b'IIRS', b'MMOR',
               b'IIU\x00', b'FUJIFILMCCD-RAW', b'II\x1a\x00\x00\x00HEAPCCDR', b'\x89PNG\r\n\x1a\n', b'GIF87a',
               b'GIF89a', b'BM', b'FOVb', b'\x00MRM', b'8BPS', b'\xff\x0a', b'\x00\x00\x00\x0cJXL \r\n\x87\n',
               b'\x00\x00\x00\x0cjP  ', b'\xff\x4f\xff\x51')  # 末项：JPEG 2000 裸码流（.j2k/.j2c）
# 有固定开头签名、且上表已覆盖的扩展名。TGA 没有开头签名；.raw/.bay/.iiq/.kdc/.mos 等各家格式不一，
# 表里未逐一覆盖。扩展名只用来收回判断（不认得就不说开头有问题），从不用来把文件判成有问题。
_SIGNED_EXTS = (JPEG_EXTS | {'.mpo', '.png', '.gif', '.bmp', '.tif', '.tiff', '.webp', '.heic', '.heif', '.hif', '.avif',
                             '.jxl', '.jp2', '.j2k', '.jpf', '.jpx', '.psd', '.ppm', '.pgm', '.pbm', '.pnm',
                             '.cr2', '.cr3', '.crw', '.nef', '.nrw', '.arw', '.srf', '.sr2', '.dng', '.raf', '.orf',
                             '.rw2', '.rwl', '.pef', '.srw', '.x3f', '.mrw', '.3fr', '.fff', '.erf', '.mef', '.dcr'})


def header_recognised(head):
    if any(head.startswith(sig) for sig in _SIGNATURES):
        return True
    if head[4:8] == b'ftyp':  # ISO BMFF：HEIF/HIF/HEIC/AVIF/CR3
        return True
    if head[:1] == b'P' and head[1:2] in b'1234567' and head[2:3] in b' \t\r\n':  # PBM/PGM/PPM/PNM/PAM
        return True
    return head[:4] == b'RIFF' and head[8:12] == b'WEBP'


def decode_failure_kind(path):
    """解码失败后再读文件头：读不到时抛 OSError（按源盘访问问题暂停任务）。
    签名都不对、且扩展名属于有固定签名的格式时返回 HEADER_CORRUPT；其余（含 TGA 等无签名格式）返回 'undecodable'。"""
    with open(path, 'rb') as stream:
        head = stream.read(32)
    if header_recognised(head) or Path(path).suffix.lower() not in _SIGNED_EXTS:
        return 'undecodable'
    return HEADER_CORRUPT


def _plugins():
    try:
        import pillow_heif
        pillow_heif.options.DECODE_THREADS = 1
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    try:
        import pillow_jxl  # noqa: F401
    except ImportError:
        pass


def _cancelled(check):
    if check and check():
        raise InterruptedError('图片读取已取消')


def _normalise(image, max_side):
    exif = image.getexif()
    original_size = image.size
    ImageOps.exif_transpose(image, in_place=True)
    if max_side:
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    profile = image.info.get('icc_profile')
    if profile:
        try:
            image = ImageCms.profileToProfile(image, ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                        ImageCms.createProfile('sRGB'), outputMode='RGBA' if 'A' in image.getbands() else 'RGB')
        except (ValueError, OSError, ImageCms.PyCMSError):
            # Invalid profiles cannot be trusted; preserve pixels and record this explicitly.
            image.info['profile_warning'] = 'invalid ICC profile'
    if image.mode in {'I', 'I;16', 'I;16B', 'I;16L', 'F'}:
        # Fixed range conversion, never per-image contrast stretching.
        import numpy as np
        pixels = np.asarray(image, dtype='float32')
        scale = 255 / 65535 if image.mode != 'F' else 255
        image = Image.fromarray(np.clip(pixels * scale, 0, 255).astype('uint8'))
    if 'A' in image.getbands() or 'transparency' in image.info:
        rgba = image.convert('RGBA')
        canvas = Image.new('RGBA', image.size, 'white')
        image = Image.alpha_composite(canvas, rgba).convert('RGB')
    else:
        image = image.convert('RGB')
    exif.pop(274, None)  # Pixels have already been oriented.
    image.info.pop('icc_profile', None)
    image.info['exif'] = exif.tobytes()
    image.info['source_size'] = original_size
    return image


def exiftool_path():
    return Path(__file__).resolve().parents[1] / 'tools/exiftool/exiftool'


@lru_cache(maxsize=1024)
def _metadata(path, size, mtime):
    executable = exiftool_path()
    tags = ['ImageWidth', 'ImageHeight', 'ExifImageWidth', 'ExifImageHeight',
            'DateTimeOriginal', 'SubSecTimeOriginal', 'Make', 'Model', 'LensModel',
            'FNumber', 'ExposureTime', 'ISO', 'FocalLength', 'XMP:Rating', 'Orientation']
    try:
        arguments = ['-j', '-n', *['-' + tag for tag in tags]]
        filename = str(Path(path).absolute())
        options = {}
        if platform_compat.is_windows():
            # ExifTool's UTF-8 argument file avoids the Windows code-page boundary.
            if '\n' in filename or '\r' in filename:
                return {}
            arguments += ['-charset', 'filename=UTF8', '-@', '-']
            options['input'] = (filename + '\n').encode('utf-8')
        else:
            arguments.append(filename)
        result = subprocess.run(platform_compat.exiftool_command(executable, *arguments),
                     capture_output=True, timeout=8, check=True, **options)
        if len(result.stdout) > 128 * 1024:
            return {}
        return json.loads(result.stdout)[0]
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {}


def metadata(path):
    try:
        st = Path(path).stat()
        return dict(_metadata(str(path), st.st_size, st.st_mtime_ns))
    except OSError:
        return {}


def _attach_metadata(image, path):
    values = metadata(path)
    exif = image.getexif()
    for tag, key in {271:'Make', 272:'Model', 42036:'LensModel', 33437:'FNumber',
                    33434:'ExposureTime', 34855:'ISO', 37386:'FocalLength',
                    36867:'DateTimeOriginal', 37521:'SubSecTimeOriginal'}.items():
        if key in values and values[key] is not None:
            exif[tag] = values[key]
    image.info['exif'] = exif.tobytes()
    width = values.get('ExifImageWidth') or values.get('ImageWidth')
    height = values.get('ExifImageHeight') or values.get('ImageHeight')
    if width and height:
        image.info['source_size'] = (int(width), int(height))
    return image


def _decode_raw(path, max_side):
    import rawpy
    with rawpy.imread(str(path)) as raw:
        source_size = (raw.sizes.width, raw.sizes.height)
        try:
            thumb = raw.extract_thumb()
            image = (Image.open(io.BytesIO(thumb.data)) if thumb.format == rawpy.ThumbFormat.JPEG
                     else Image.fromarray(thumb.data))
            image.load()
            if max_side and max(image.size) >= min(max_side, max(source_size)):
                result = _normalise(image, max_side)
                result.info.update(source_size=source_size, decoder='rawpy-preview')
                return result
        except (rawpy.LibRawNoThumbnailError, rawpy.LibRawUnsupportedThumbnailError, OSError):
            pass
        pixels = raw.postprocess(use_camera_wb=True, no_auto_bright=True,
                       output_bps=8, half_size=bool(max_side and max(source_size) > max_side * 2))
        result = _normalise(Image.fromarray(pixels), max_side)
        result.info.update(source_size=source_size, decoder='rawpy-demosaic')
        return result


def _decode(path, max_side):
    _plugins()
    failures = []
    if Path(path).suffix.lower() in RAW_EXTS:
        try:
            return _attach_metadata(_decode_raw(path, max_side), path)
        except MemoryError:
            raise
        except Exception as exc:
            failures.append(type(exc).__name__)
    else:
        try:
            with Image.open(path) as source:
                # Still photos: only the first frame/page/composite is evaluated.
                source.seek(0)
                original_size = source.size
                if max_side:
                    source.thumbnail((max_side, max_side), Image.Resampling.LANCZOS, reducing_gap=1.0)
                else:
                    source.load()
                result = _normalise(source, max_side)
                result.info['source_size'] = original_size
                result.info['decoder'] = 'pillow'
            return _attach_metadata(result, path)
        except MemoryError:
            raise
        except Exception as exc:
            failures.append(type(exc).__name__)
    if Path(path).suffix.lower() in {'.hif', '.heif', '.heic'}:
        try:
            from .heif_jpeg import decode
            result = decode(path, max_side)
            dimensions = result.info['source_size']
            result = _attach_metadata(result, path)
            result.info['source_size'] = dimensions
            return result
        except MemoryError:
            raise
        except Exception as exc:
            failures.append(type(exc).__name__)
    try:
        import pyvips
        pyvips.cache_set_max_mem(64 * 1024 * 1024)
        image = pyvips.Image.thumbnail(str(path), max_side or 16000, height=max_side or 16000,
                                      size='down', auto_rotate=True)
        if image.interpretation not in ('srgb', 'b-w'):
            image = image.colourspace('srgb')
        if image.hasalpha():
            image = image.flatten(background=[255, 255, 255])
        if image.format == 'ushort':
            image = (image / 257).cast('uchar')
        image = image.cast('uchar')
        result = Image.frombytes('RGB' if image.bands >= 3 else 'L',
                    (image.width, image.height), image.extract_band(0, n=3).write_to_memory()
                    if image.bands >= 3 else image.write_to_memory()).convert('RGB')
        result.info['decoder'] = 'libvips'
        return _attach_metadata(result, path)
    except MemoryError:
        raise
    except Exception as exc:
        failures.append(type(exc).__name__)
    if sys.platform == 'darwin':
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as temporary:
            # System decoder is a final fallback; output never replaces the source.
            target = Path(temporary) / 'preview.png'
            command = ['/usr/bin/sips', '-s', 'format', 'png']
            if max_side:
                command += ['-Z', str(max_side)]
            result = subprocess.run([*command, str(path), '--out', str(target)],
                                    capture_output=True, timeout=30)
            if result.returncode == 0 and target.is_file():
                with Image.open(target) as source:
                    image = _normalise(source, max_side)
                image.info['decoder'] = 'macOS'
                return _attach_metadata(image, path)
    # Source access errors must pause the task, rather than be recorded as bad photos.
    with open(path, 'rb') as stream:
        stream.read(32)
    raise ImageDecodeError('当前解码器无法读取此照片：' + ', '.join(failures))


def _decoder_command(path, max_side, temporary):
    # Frozen builds route the worker through the backend bootloader; source builds
    # keep the existing module invocation so the development shell stays unchanged.
    launch = [sys.executable] if getattr(sys, 'frozen', False) else [sys.executable, '-m', 'pic_selecter.image_io']
    return [*launch, '--worker', str(Path(path).absolute()), str(max_side or 0), temporary]


def _isolated(path, max_side, cancel_check, timeout):
    from .edition import DATA
    root = DATA / 'tmp'
    root.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    while not _slots.acquire(timeout=.1):
        _cancelled(cancel_check)
        if time.monotonic() - started > timeout:
            raise TimeoutError('等待图片解码超时')
    try:
        with tempfile.TemporaryDirectory(prefix='decode-', dir=root) as temporary:
            command = _decoder_command(path, max_side, temporary)
            environment = {**os.environ, 'VIPS_CONCURRENCY':'1', 'OMP_NUM_THREADS':'1',
                           'TMPDIR':temporary}
            process = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1],
                         env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         **platform_compat.process_group_kwargs())
            try:
                import psutil
                while process.poll() is None:
                    _cancelled(cancel_check)
                    if time.monotonic() - started > timeout:
                        raise TimeoutError('图片解码超时，已结束读取进程')
                    try:
                        children = psutil.Process(process.pid).children(recursive=True)
                        rss = sum(p.memory_info().rss for p in [psutil.Process(process.pid), *children])
                        if rss > 1536 * 1024 ** 2:
                            raise MemoryError('图片解码超过内存限制')
                    except psutil.NoSuchProcess:
                        pass
                    time.sleep(.05)
                result_path = Path(temporary) / 'result.json'
                if not result_path.is_file():
                    raise ValueError('图片解码进程异常退出')
                result = json.loads(result_path.read_text())
                if 'error' in result:
                    if result.get('error_type') == 'ImageDecodeError':
                        raise ImageDecodeError(result['error'])
                    if result.get('error_type') in ('FileNotFoundError', 'PermissionError', 'OSError'):
                        raise OSError(result.get('errno'), result['error'])
                    if result.get('error_type') == 'MemoryError':
                        raise MemoryError(result['error'])
                    if result.get('error_type') in ('TimeoutError', 'TimeoutExpired'):
                        raise TimeoutError(result['error'])
                    raise ValueError(result['error'])
                with Image.open(Path(temporary) / 'image.png') as source:
                    image = source.convert('RGB')
                image.info.update(result)
                image.info['exif'] = bytes.fromhex(result.get('exif', ''))
                if 'source_size' in image.info:
                    image.info['source_size'] = tuple(image.info['source_size'])
                return image
            finally:
                try:
                    if process.poll() is None:
                        try:
                            platform_compat.terminate_process_tree(process)
                        except Exception:
                            # Preserve the original timeout/cancellation error even if
                            # a descendant exits or becomes inaccessible during cleanup.
                            logging.getLogger(__name__).warning('无法完整结束图片解码进程树', exc_info=True)
                            process.kill()
                finally:
                    process.wait(timeout=5)
    finally:
        _slots.release()


@bounded('source_decode')
def open_image(path, *, max_side=2048, companions=(), cancel_check=None, timeout=90, file_check_mode=None):
    from . import file_checks
    policy = file_checks.current(file_check_mode)
    if policy == "filename" and companions and not file_checks.filename_pair([path, *companions]):
        raise ValueError("文件名配对存在歧义")
    path = Path(path)
    cancel_check = cancel_check or getattr(_context, 'cancel_check', None)
    _cancelled(cancel_check)
    if not path.is_file():
        raise FileNotFoundError(str(path))
    if path.suffix.lower() not in IMAGE_EXTS | RAW_EXTS:
        raise ValueError('不支持的图片扩展名：' + path.suffix)
    # Historical checkpoints can predate scanner verification; validate before substitution.
    for companion in companions:
        if Path(companion).suffix.lower() in IMAGE_EXTS:
            try:
                from .grouper import _same_photo_preview
                if policy == "content" and not _same_photo_preview(str(path), str(companion)):
                    continue
                return open_image(companion, max_side=max_side, cancel_check=cancel_check, timeout=timeout, file_check_mode=policy)
            except (OSError, ValueError):
                continue
    if path.suffix.lower() in JPEG_EXTS | {'.png', '.webp', '.bmp'}:
        try:
            with Image.open(path) as source:
                if source.width * source.height <= 40_000_000:
                    if source.format == 'JPEG' and max_side:
                        original_size = source.size
                        source.draft('RGB', (max_side, max_side))
                    else:
                        original_size = source.size
                    source.load()
                    image = _normalise(source, max_side)
                    image.info.update(source_size=original_size, decoder='pillow', decoder_version=DECODER_VERSION)
                    return image
        except Image.DecompressionBombError:
            pass  # A bounded streaming decoder can still provide a safe preview.
        except OSError:
            pass  # Retry in isolation and classify decoding versus source access failure.
    return _isolated(path, max_side, cancel_check, timeout)


def with_cancellation(check, function, *args):
    previous = getattr(_context, 'cancel_check', None)
    _context.cancel_check = check
    try:
        return function(*args)
    finally:
        _context.cancel_check = previous


def _worker(argv=None):
    _, path, maximum, temporary = sys.argv[1:] if argv is None else argv
    try:
        image = _decode(path, int(maximum) or None)
        image.save(Path(temporary) / 'image.png')
        result = {key: image.info[key] for key in ('source_size', 'decoder', 'profile_warning') if key in image.info}
        result.update(exif=image.info.get('exif', b'').hex(), decoder_version=DECODER_VERSION, frame=0)
    except Exception as exc:
        result = {'error': f'{type(exc).__name__}: {exc}', 'error_type': type(exc).__name__,
                  'errno': getattr(exc, 'errno', None)}
    (Path(temporary) / 'result.json').write_text(json.dumps(result))


if __name__ == '__main__':
    _worker()
