import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from pic_selecter import image_io, grouper, photo_cache, rater


def jpeg_heif(path, primary, *, rotation=0, mirror=None):
    """Minimal ISO-BMFF fixture: a blue thumbnail precedes the actual primary JPEG."""
    import io
    import struct
    def box(kind, data):
        return struct.pack('>I4s', len(data) + 8, kind) + data
    def jpeg(image):
        stream = io.BytesIO(); image.save(stream, 'JPEG', quality=98)
        return stream.getvalue()
    images = [jpeg(Image.new('RGB', (16, 16), 'blue')), jpeg(primary)]
    ftyp = box(b'ftyp', b'jpeg' + bytes(4) + b'mif1jpegmiaf')
    pitm = box(b'pitm', bytes(4) + struct.pack('>H', 2))
    hdlr = box(b'hdlr', bytes(8) + b'pict' + bytes(13))
    entries = b''.join(box(b'infe', b'\x02\0\0\0' + struct.pack('>HH', i, 0) + b'jpeg\0')
                       for i in (1, 2))
    iinf = box(b'iinf', bytes(4) + struct.pack('>H', 2) + entries)
    props = [box(b'ispe', bytes(4) + struct.pack('>II', *primary.size)),
             box(b'jpgC', b''), box(b'pixi', bytes(4) + b'\x03\x08\x08\x08')]
    if rotation:
        props.append(box(b'irot', bytes([rotation // 90])))
    if mirror is not None:
        props.append(box(b'imir', bytes([mirror])))
    ipma = box(b'ipma', bytes(4) + struct.pack('>IHB', 1, 2, len(props))
               + bytes(128 + i for i in range(1, len(props) + 1)))
    iprp = box(b'iprp', box(b'ipco', b''.join(props)) + ipma)
    def meta(offset):
        locations = b''.join(struct.pack('>HHHII', i, 0, 1, offset + sum(map(len, images[:i-1])), len(data))
                             for i, data in enumerate(images, 1))
        iloc = box(b'iloc', bytes(4) + b'\x44\0' + struct.pack('>H', 2) + locations)
        return box(b'meta', bytes(4) + hdlr + pitm + iinf + iloc + iprp)
    metadata = meta(0)
    path.write_bytes(ftyp + meta(len(ftyp) + len(metadata) + 8) + box(b'mdat', b''.join(images)))


@pytest.mark.parametrize('rotation,mirror', [(0,None), (90,None), (270,None), (0,0), (0,1), (90,1)])
def test_jpeg_in_heif_uses_primary_and_container_transforms(tmp_path, rotation, mirror):
    from pic_selecter import heif_jpeg
    primary = Image.new('RGB', (120, 80), 'red')
    primary.paste('green', (0, 0, 60, 80))
    path = tmp_path / 'jpeg-primary.HIF'
    jpeg_heif(path, primary, rotation=rotation, mirror=mirror)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with heif_jpeg.decode(path, 512) as result:
        expected = primary.rotate(rotation, expand=True)
        # libheif's public mirror enum: 0 flips vertically, 1 horizontally.
        if mirror is not None:
            expected = expected.transpose(Image.Transpose.FLIP_TOP_BOTTOM if mirror == 0
                                          else Image.Transpose.FLIP_LEFT_RIGHT)
        assert result.size == expected.size
        assert np.abs(np.asarray(result).astype(float) - np.asarray(expected)).mean() < 4
        assert result.info['source_size'] == expected.size
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_jpeg_in_heif_isolated_route_and_error_classification(tmp_path):
    path = tmp_path / 'primary.HIF'
    jpeg_heif(path, Image.new('RGB', (120, 80), 'red'), rotation=90)
    with image_io.open_image(path, max_side=60) as result:
        assert result.size == (40, 60)
        assert result.info['source_size'] == (80, 120)
        assert result.info['decoder'] == 'libheif-jpeg-pillow'
    path.write_bytes(b'not an image')
    with pytest.raises(image_io.ImageDecodeError):
        image_io.open_image(path)


@pytest.mark.parametrize('extension,format', [('.jpg','JPEG'), ('.jpe','JPEG'),
    ('.jfif','JPEG'), ('.png','PNG'), ('.webp','WEBP'), ('.bmp','BMP'),
    ('.tiff','TIFF'), ('.gif','GIF'), ('.ppm','PPM'), ('.tga','TGA'),
    ('.jp2','JPEG2000'), ('.jxl','JXL'), ('.avif','AVIF'), ('.heic','HEIF')])
def test_actual_formats(tmp_path, extension, format):
    image_io._plugins()
    path = tmp_path / ('照片 空格' + extension)
    Image.new('RGB', (320, 180), (190, 80, 30)).save(path, format)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with image_io.open_image(path, max_side=160) as result:
        assert result.mode == 'RGB'
        assert result.size == (160, 90)
        assert result.info['decoder']
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_transparency_orientation_original_dimensions(tmp_path):
    transparent = tmp_path / 'transparent.png'
    Image.new('RGBA', (100, 70), (255, 0, 0, 0)).save(transparent)
    with image_io.open_image(transparent) as result:
        assert result.getpixel((0, 0)) == (255, 255, 255)
    path = tmp_path / 'rotated.jpg'
    exif = Image.Exif()
    exif[274] = 6
    exif[306] = '2026:09:26 12:00:00'
    Image.new('RGB', (2400, 1200), 'red').save(path, exif=exif)
    with image_io.open_image(path, max_side=600) as result:
        assert result.size == (300, 600)
        assert result.getexif().get(274, 1) == 1
        assert grouper.extract_exif_summary(result, path.stat().st_size)['width'] == 2400
        assert grouper._read_exif_datetime(result).year == 2026


def test_high_bit_depth_and_first_frame(tmp_path):
    path = tmp_path / 'high.tif'
    Image.fromarray(np.full((100, 120), 32768, dtype=np.uint16)).save(path)
    with image_io.open_image(path) as image:
        assert 126 <= image.getpixel((0, 0))[0] <= 129
    path = tmp_path / 'pages.tiff'
    Image.new('RGB', (100, 100), 'red').save(path, save_all=True,
                   append_images=[Image.new('RGB', (100, 100), 'blue')])
    with image_io.open_image(path) as image:
        assert image.getpixel((10, 10)) == (255, 0, 0)


def test_raw_without_thumbnail_uses_real_postprocess_contract(monkeypatch):
    import rawpy
    calls = []
    class Raw:
        sizes = SimpleNamespace(width=6000, height=4000)
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def extract_thumb(self): raise rawpy.LibRawNoThumbnailError()
        def postprocess(self, **parameters):
            calls.append(parameters)
            return np.full((80, 120, 3), 90, dtype='uint8')
    monkeypatch.setattr(rawpy, 'imread', lambda p: Raw())
    with image_io._decode_raw('no-preview.raw', 512) as image:
        assert image.info['decoder'] == 'rawpy-demosaic'
        assert image.info['source_size'] == (6000, 4000)
    assert calls[0]['use_camera_wb'] and calls[0]['no_auto_bright']


def test_decode_timeout_cancellation_and_process_cleanup(tmp_path, monkeypatch):
    from pic_selecter import edition
    monkeypatch.setattr(edition, 'DATA', tmp_path)
    real_popen = subprocess.Popen
    children = []
    def sleeping_worker(command, **kwargs):
        process = real_popen([sys.executable, '-c', 'import time; time.sleep(20)'], **kwargs)
        children.append(process)
        return process
    monkeypatch.setattr(image_io.subprocess, 'Popen', sleeping_worker)
    with pytest.raises(TimeoutError):
        image_io._isolated('fake.arw', 512, None, .15)
    started = time.monotonic()
    with pytest.raises(InterruptedError):
        image_io._isolated('fake.arw', 512, lambda: time.monotonic() - started > .1, 2)
    assert all(p.poll() is not None for p in children)
    assert not list((tmp_path / 'tmp').iterdir())


def test_corrupt_file_does_not_hide_valid_same_stem(tmp_path):
    (tmp_path / 'same.arw').write_bytes(b'corrupt RAW')
    Image.new('RGB', (100, 100), 'red').save(tmp_path / 'same.jpg')
    pairs = grouper.scan_folder(str(tmp_path), prefer_preview=True)
    assert len(pairs) == 2
    assert all(not companions for _, companions in pairs)
    with pytest.raises(ValueError):
        image_io.open_image(tmp_path / 'same.arw', timeout=15)


def test_system_decoder_timeout_keeps_timeout_type(tmp_path, monkeypatch):
    from pic_selecter import edition
    monkeypatch.setattr(edition, 'DATA', tmp_path)
    real_popen = subprocess.Popen
    def timed_out_worker(command, **kwargs):
        result = Path(command[-1]) / 'result.json'
        result.write_text(json.dumps({'error_type':'TimeoutExpired', 'error':'system decoder timed out'}))
        return real_popen([sys.executable, '-c', 'pass'], **kwargs)
    monkeypatch.setattr(image_io.subprocess, 'Popen', timed_out_worker)
    with pytest.raises(TimeoutError, match='system decoder'):
        image_io._isolated('slow.HIF', 512, None, 2)


def test_different_rasters_same_name_are_independent(tmp_path):
    Image.new('RGB', (100, 100), 'red').save(tmp_path / 'same.jpg')
    Image.new('RGB', (100, 100), 'blue').save(tmp_path / 'same.png')
    assert len(grouper.scan_folder(str(tmp_path))) == 2


def test_sidecar_collision_preserves_both_ratings(tmp_path, monkeypatch):
    monkeypatch.setattr(grouper, '_same_photo_preview', lambda *args: False)
    paths = [tmp_path / 'same.hif', tmp_path / 'same.raw']
    for p in paths: p.write_bytes(b'only metadata operations')
    for p, stars in zip(paths, (2, 4)):
        assert rater.write_rating(p, stars)[0] is None
    assert [rater.read_rating(p) for p in paths] == [2, 4]
    assert [rater.sidecar_path(p).name for p in paths] == ['same.hif.xmp', 'same.xmp']
    assert rater.companion_suffix('same.raw.xmp') == '.raw.xmp'
    assert [p.read_bytes() for p in paths] == [b'only metadata operations'] * 2


def test_new_cache_retains_source_dimensions_and_renderer(tmp_path, monkeypatch):
    monkeypatch.setattr(photo_cache, 'ROOT', tmp_path / 'cache')
    path = tmp_path / 'large.jpg'
    Image.new('RGB', (3200, 2400), 'red').save(path)
    record = photo_cache.ensure(str(path))
    assert (record['width'], record['height']) == (3200, 2400)
    assert record['renderer']['decoder'] == 'pillow'
    assert record['source_metadata']['exif_summary']['width'] == 3200
    with photo_cache.image(str(path)) as preview:
        assert max(preview.size) == 2048


def test_missing_source_and_unsupported_extension(tmp_path):
    with pytest.raises(FileNotFoundError): image_io.open_image(tmp_path / 'missing.arw')
    path = tmp_path / 'video.r3d'
    path.write_bytes(b'not a still photo')
    with pytest.raises(ValueError): image_io.open_image(path)


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_independent_sidecar_archive_and_undo(tmp_path, monkeypatch, mode):
    import app
    from pic_selecter import rating_decisions_v2 as ratings
    from test_rating_preferences import score
    folder = tmp_path / 'photos'
    folder.mkdir()
    hif, raw = folder / 'same.HIF', folder / 'same.ARW'
    Image.new('RGB', (80, 60), 'red').save(hif, 'JPEG')
    raw.write_bytes(b'not the same photo')
    monkeypatch.setattr(grouper, '_same_photo_preview', lambda *args: False)
    monkeypatch.setattr(app, 'save_state', lambda state: None)
    monkeypatch.setattr(app, '_work_dir_for', lambda *args: tmp_path / 'output')
    monkeypatch.setattr(ratings, 'DATA', tmp_path / 'data')
    group = app.GroupState(images=[str(hif), str(raw)],
                ai_scores={str(hif):score(0), str(raw):score(2)})
    state = app.SessionState(folder=str(folder), groups=[group], mode=mode,
                dry_run=False, tycoon_ai=True, companions={})
    ratings.accept(state, 'use_ai', [])
    versions = {ratings.photo_id(p):d['version'] for p,d in group.rating_decisions.items()}
    assert not ratings.write(state, lambda _: None, versions)['failed']
    result = app._apply_scored_group(group, state)
    assert not result['failed'] and len(result['archived']) == 2
    destinations = {Path(item['from']).suffix:Path(item['to']) for item in result['archived']}
    assert rater.read_rating(destinations['.HIF']) == 3
    assert rater.read_rating(destinations['.ARW']) == 5
    assert not app.reopen_group(group, str(folder), mode, state)['failed']
    assert hif.is_file() and raw.is_file()


def test_memory_limit_terminates_decoder(tmp_path, monkeypatch):
    import psutil
    from pic_selecter import edition
    monkeypatch.setattr(edition, 'DATA', tmp_path)
    real_popen = subprocess.Popen
    children = []
    def worker(command, **kwargs):
        process = real_popen([sys.executable, '-c', 'import time; time.sleep(20)'], **kwargs)
        children.append(process)
        return process
    monkeypatch.setattr(image_io.subprocess, 'Popen', worker)
    monkeypatch.setattr(psutil, 'Process', lambda pid: SimpleNamespace(
        children=lambda recursive: [], memory_info=lambda:SimpleNamespace(rss=2*1024**3)))
    with pytest.raises(MemoryError):
        image_io._isolated('fake.raw', 512, None, 2)
    assert children[0].poll() is not None
    assert not list((tmp_path / 'tmp').iterdir())
