"""Immutable input partitions and conservative admission for local/API pipelines."""
import threading
import time
import logging
import uuid
import os


class PlanScans:
    """Keep slow RAW companion checks off the HTTP request and share repeat starts."""
    def __init__(self):
        self.lock = threading.RLock()
        self.lane = threading.Lock()
        self.items = {}

    def start(self, key, build, request_id=None):
        with self.lock:
            now = time.monotonic()
            for token, item in list(self.items.items()):
                # A lost HTTP reply must not start the same scan twice, even after completion.
                if request_id == token:
                    if item['key'] != key:
                        raise ValueError('清单请求标识与照片范围不一致，请重新开始')
                    item['seen'] = now
                    return self._public(token, item)
                if not request_id and item['status'] == 'running' and not item['cancelled'] and item['key'] == key and now-item['seen'] < 120:
                    item['seen'] = now
                    return self._public(token, item)
                if item['status'] != 'running' and now-item['seen'] > 300:
                    del self.items[token]
            if len(self.items) >= 16:
                raise ValueError('清单检查较多，请稍后重试')
            # Only the latest folder needs a scan; abandoned requests must stop decoding.
            for item in self.items.values():
                if item['status'] == 'running':
                    item['cancelled'] = True
            token = request_id or uuid.uuid4().hex
            item = dict(key=key, status='running', done=0, total=0, seen=now, cancelled=False)
            self.items[token] = item

        def cancelled():
            with self.lock:
                return item['cancelled'] or time.monotonic()-item['seen'] > 120

        def progress(done, total):
            with self.lock:
                item.update(done=done, total=total)

        def run():
            acquired = False
            try:
                while not acquired:
                    if cancelled():
                        raise ValueError('照片清单检查已取消，请重新开始')
                    acquired = self.lane.acquire(timeout=.25)
                result = build(cancelled, progress)
                with self.lock:
                    if cancelled():
                        raise ValueError('照片清单检查已取消，请重新开始')
                    item.update(status='done', result=result)
            except Exception as error:
                logging.getLogger(__name__).warning('照片清单未完成：%s', type(error).__name__)
                with self.lock:
                    item.update(status='error', error='照片清单检查已中断，请检查目录和磁盘连接后重试')
            finally:
                if acquired:
                    self.lane.release()

        threading.Thread(target=run, name='photo-plan', daemon=True).start()
        return self.get(token)

    def _public(self, token, item):
        return {key: item[key] for key in ('status', 'done', 'total', 'result', 'error') if key in item} | {'scan_id': token}

    def get(self, token):
        with self.lock:
            item = self.items.get(token)
            if item is None:
                return None
            item['seen'] = time.monotonic()
            return self._public(token, item)


def partition(records, size):
    if type(size) is not int or size not in {0, 100, 150}:
        raise ValueError("请选择100张、150张或不分割")
    if not records:
        raise ValueError("没有可处理的照片")
    if not size:
        return [records[:]]
    return [records[start:start + size] for start in range(0, len(records), size)]


def resources():
    try:
        import psutil
        mem = psutil.virtual_memory()
        return dict(available=mem.available/2**30, memory=mem.percent,
                    cpu=psutil.cpu_percent(), cores=psutil.cpu_count() or 1)
    except (ImportError, OSError, RuntimeError):
        return dict(valid=False, available=0, memory=0, cpu=0, cores=1)


class PartQueue:
    """One local-heavy lane, with limited API work overlapping that lane."""
    def __init__(self, jobs, launch, save, sample=resources, prepare=None):
        self.jobs, self.launch, self.save, self.sample = jobs, launch, save, sample
        self.prepare = prepare
        self.preparing = {}
        self.lock = threading.RLock()
        self.pending, self.running = [], set()
        self.heavy = None
        self.thread = None
        self.stagger_until = 0
        self.external_busy = lambda: False

    def enqueue(self, job):
        with self.lock:
            if job.job_id in self.pending or job.job_id in self.running:
                return
            job.status, job.worker_active = "queued", False
            job.label = "等待电脑资源 · 自动错峰处理"
            self.pending.append(job.job_id)
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._loop, name="task-parts", daemon=True)
                self.thread.start()

    def prioritize(self, job_id):
        if not self.lock.acquire(blocking=False):
            return False
        try:
            if job_id in self.pending:
                self.pending.remove(job_id)
                self.pending.insert(0, job_id)
            return True
        finally:
            self.lock.release()

    def local_finished(self, job_id):
        with self.lock:
            if self.heavy == job_id:
                self.heavy = None
                self.stagger_until = time.monotonic()+2

    def finished(self, job_id):
        with self.lock:
            self.running.discard(job_id)
            self.preparing.pop(job_id, None)
            if self.heavy == job_id:
                self.heavy = None
            self.stagger_until = time.monotonic()+1

    def prepared(self, job_id):
        with self.lock:
            self.running.discard(job_id)
            self.preparing.pop(job_id, None)
            job = self.jobs.get(job_id)
            if job is not None and not job.cancel_requested:
                job.status, job.worker_active = "queued", False
                job.label = "照片准备完成 · 等待本地分析"
                self.pending.insert(0, job_id)

    @staticmethod
    def _device(job):
        try:
            return os.stat(job.folder).st_dev
        except OSError:
            return "unavailable"

    def step(self):
        with self.lock:
            self.pending[:] = [jid for jid in self.pending if jid in self.jobs and self.jobs[jid].status == "queued"]
            if not self.pending or self.external_busy():
                return
            try:
                sample = self.sample()
            except Exception:
                logging.getLogger(__name__).warning("资源监测不可用，采用单任务调度", exc_info=True)
                sample = dict(valid=False)
            valid = sample.get("valid", True)
            limit = (3 if sample["available"] >= 12 and sample["cpu"] < 60 else 2) if valid else 1
            if len(self.running) >= limit:
                return
            if valid and (sample["available"] < 1.5 or sample["memory"] > 90 or sample["cpu"] > 90):
                for jid in self.pending:
                    self.jobs[jid].label = "等待电脑空闲 · 自动错峰处理"
                return
            jid, preparing = None, False
            ready_waiting = any(getattr(self.jobs[p], "pairing_complete", True) for p in self.pending)
            for candidate in self.pending:
                job = self.jobs[candidate]
                needs_prepare = self.prepare is not None and not getattr(job, "pairing_complete", True)
                if needs_prepare:
                    if self.heavy and ready_waiting:
                        continue  # Leave admission room for the next local stage, rather than prefetching.
                    # At most two disks, and one preparation reader per disk.
                    if len(self.preparing) >= 2 or self._device(job) in self.preparing.values():
                        continue
                elif self.heavy or time.monotonic() < self.stagger_until:
                    continue
                jid, preparing = candidate, needs_prepare
                break
            if jid is None:
                return
            self.pending.remove(jid)
            job = self.jobs[jid]
            if not valid:
                job.label = "资源监测不可用 · 单任务处理"
            self.running.add(jid)
            if preparing:
                self.preparing[jid] = self._device(job)
            else:
                self.heavy = jid
            job.status, job.worker_active = "pending", True
            try:
                if self.save() is False:
                    job.status, job.worker_active = "queued", False
                    job.label = "任务尚未保存，等待磁盘恢复"
                    self.finished(jid)
                    self.pending.insert(0, jid)
                    return
                (self.prepare if preparing else self.launch)(job)
            except Exception as exc:
                job.status, job.worker_active, job.error = "error", False, str(exc)
                self.finished(jid)
            self.save()

    def _loop(self):
        while True:
            try:
                self.step()
            except Exception as exc:
                logging.getLogger(__name__).exception("任务队列暂时无法推进")
                with self.lock:
                    for jid in self.pending:
                        if jid in self.jobs:
                            self.jobs[jid].label = "调度暂时不可用，正在重试"
                            self.jobs[jid].error = str(exc)
            with self.lock:
                if not self.pending and not self.running:
                    self.thread = None
                    return
            time.sleep(.75)
