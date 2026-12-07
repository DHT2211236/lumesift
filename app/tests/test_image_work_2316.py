"""Isolated budget, cache reuse and cancellation checks; no models or paid requests."""
from concurrent.futures import ThreadPoolExecutor
import sys
import threading
import time

import pytest
from PIL import Image

from pic_selecter import file_checks, image_io, image_work, photo_cache, selection, grouper


@pytest.fixture(autouse=True)
def restore_check_mode():
    token = file_checks.bind(file_checks.mode())
    try:
        yield
    finally:
        file_checks._MODE.reset(token)


def test_shared_budget_bounds_mixed_work_and_nested_calls():
    lock = threading.Lock()
    active = peak = 0

    def work(number):
        nonlocal active, peak
        with image_work.budget('test_mixed'):
            with image_work.budget('test_nested'):
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(.01)
                with lock:
                    active -= 1

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(work, range(36)))
    assert peak == image_work.CAPACITY
    snapshot = image_work.snapshot()
    assert snapshot['active'] == snapshot['waiting'] == 0
    assert snapshot['stages']['test_nested']['count'] == 36
    assert snapshot['stages']['test_mixed']['count'] == 36


@pytest.mark.skipif(sys.platform != 'darwin' and not sys.platform.startswith('linux'), reason='POSIX RSS units')
def test_peak_memory_is_measured_in_bytes(monkeypatch):
    from types import SimpleNamespace
    import resource

    monkeypatch.setattr(resource, 'getrusage', lambda _who: SimpleNamespace(ru_maxrss=4096))
    assert image_work.snapshot()['peak_rss_bytes'] == (4096 if sys.platform == 'darwin' else 4194304)


def test_waiting_budget_cancels_before_reading():
    release = threading.Event()
    occupied = threading.Barrier(image_work.CAPACITY + 1)
    cancelled = threading.Event()

    def hold():
        with image_work.budget('test_hold'):
            occupied.wait(timeout=3)
            release.wait(timeout=3)

    def wait():
        with image_work.budget('test_cancel', cancelled.is_set):
            pytest.fail('cancelled reader entered the source-read budget')

    with ThreadPoolExecutor(max_workers=3) as pool:
        holders = [pool.submit(hold) for _ in range(image_work.CAPACITY)]
        occupied.wait(timeout=3)
        future = pool.submit(wait)
        cancelled.set()
        try:
            with pytest.raises(InterruptedError):
                future.result(timeout=1)
        finally:
            release.set()
        for future in holders:
            future.result(timeout=1)
    assert image_work.snapshot()['waiting'] == 0


def test_cached_preview_and_local_features_never_reopen_original(tmp_path, monkeypatch):
    monkeypatch.setattr(photo_cache, 'ROOT', tmp_path / 'previews')
    source = tmp_path / 'photo.jpg'
    Image.new('RGB', (140, 100), 'grey').save(source)
    info = grouper.ImageInfo(path=str(source), phash=None, companions=[], file_check_mode='filename')
    config = selection.normalize({'file_check_mode':'filename', 'preset':'light'})
    first = photo_cache.ensure(str(source), folder=str(tmp_path), file_check_mode='filename')
    assert first
    selection.enrich(info, config, expert=False)
    saved_measurement = dict(info.quality['local_measurement'])

    def forbidden(*args, **kwargs):
        raise AssertionError('cache hit reopened the original or repeated local analysis')

    monkeypatch.setattr(image_io, 'open_image', forbidden)
    monkeypatch.setattr(photo_cache, '_source_hashes', forbidden)
    monkeypatch.setattr(selection, '_enrich_local', forbidden)
    assert photo_cache.ensure(str(source), folder=str(tmp_path), file_check_mode='filename')
    with photo_cache.image(str(source), file_check_mode='filename') as image:
        assert image.size == (140, 100)
    fresh = grouper.ImageInfo(path=str(source), phash=None, companions=[], file_check_mode='filename')
    selection.enrich(fresh, config, expert=False)
    assert fresh.quality['local_measurement'] == saved_measurement


def test_source_hash_inherits_cancellation_between_chunks(tmp_path):
    source = tmp_path / 'source.jpg'
    source.write_bytes(b'x' * (5 * 1024 * 1024))
    calls = 0

    def cancelled():
        nonlocal calls
        calls += 1
        return calls > 3

    with pytest.raises(InterruptedError):
        image_io.with_cancellation(cancelled, photo_cache._source_hashes, str(source), [])
    assert calls == 4
    assert image_work.snapshot()['active'] == 0
