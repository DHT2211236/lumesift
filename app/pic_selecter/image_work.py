"""Shared source-read/decode budget and bounded process-local performance counters."""
from contextlib import contextmanager
from functools import wraps
import sys
import threading
import time

CAPACITY = 2
_slots = threading.BoundedSemaphore(CAPACITY)
_local = threading.local()
_lock = threading.Lock()
_active = _peak = _waiting = _peak_waiting = 0
_stages = {}


def check_cancelled(check=None):
    from . import image_io
    check = check or getattr(image_io._context, 'cancel_check', None)
    if check and check():
        raise InterruptedError("图片读取已取消")


@contextmanager
def budget(stage, cancel_check=None):
    """Nested reads keep one slot; cancellation also interrupts a waiting reader."""
    global _active, _peak, _waiting, _peak_waiting
    from . import image_io
    check = cancel_check or getattr(image_io._context, 'cancel_check', None)
    check_cancelled(check)
    nested = getattr(_local, 'depth', 0)
    started = time.monotonic()
    if not nested:
        with _lock:
            _waiting += 1
            _peak_waiting = max(_peak_waiting, _waiting)
        acquired = False
        try:
            while not acquired:
                check_cancelled(check)
                acquired = _slots.acquire(timeout=.1)
        finally:
            with _lock:
                _waiting -= 1
        with _lock:
            _active += 1
            _peak = max(_peak, _active)
    _local.depth = nested + 1
    admitted = time.monotonic()
    failed = False
    try:
        check_cancelled(check)
        yield
    except BaseException:
        failed = True
        raise
    finally:
        elapsed = time.monotonic() - admitted
        _local.depth = nested
        if not nested:
            with _lock:
                _active -= 1
            _slots.release()
        with _lock:
            # Stage names are fixed by callers, never photo paths or task IDs.
            key = stage if stage in _stages or len(_stages) < 16 else 'other'
            row = _stages.setdefault(key, dict(count=0, errors=0, seconds=0., wait_seconds=0.))
            row['count'] += 1
            row['errors'] += int(failed)
            row['seconds'] += elapsed
            row['wait_seconds'] += admitted - started


def bounded(stage):
    def decorate(function):
        @wraps(function)
        def call(*args, **kwargs):
            with budget(stage, kwargs.get('cancel_check')):
                return function(*args, **kwargs)
        return call
    return decorate


def snapshot():
    """Counters are process-lifetime totals; stage durations overlap when nested."""
    with _lock:
        result = dict(scope='process', capacity=CAPACITY, active=_active, peak_active=_peak,
                      waiting=_waiting, peak_waiting=_peak_waiting,
                      stages={name: dict(row) for name, row in _stages.items()})
    if sys.platform == 'darwin' or sys.platform.startswith('linux'):
        from resource import getrusage, RUSAGE_SELF
        peak_rss = getrusage(RUSAGE_SELF).ru_maxrss
        result['peak_rss_bytes'] = peak_rss if sys.platform == 'darwin' else peak_rss * 1024
    try:
        import psutil
    except ImportError:
        return result
    try:
        process = psutil.Process()
        memory = process.memory_info()
        result['rss_bytes'] = memory.rss
        if getattr(memory, 'peak_wset', None) is not None:
            result['peak_rss_bytes'] = memory.peak_wset
        result['threads'] = process.num_threads()
        children = process.children(recursive=True)
        result['child_rss_bytes'] = sum(child.memory_info().rss for child in children if child.is_running())
    except (OSError, psutil.Error):
        pass
    return result
