"""Durable archive receipts; polling never enters the archive task lock."""
import copy
import hashlib
import json
import threading
import time
from pathlib import Path

from .llm_config import _write


class Operations:
    def __init__(self, limit=128, ttl=3600, *, root=None):
        self.limit, self.ttl = limit, ttl
        self.root = Path(root) if root is not None else None
        self.records = {}
        self.lock = threading.Lock()

    def _path(self, operation_id):
        return self.root / (hashlib.sha256(operation_id.encode()).hexdigest() + ".json")

    def _persist(self, record):
        if self.root is not None:
            saved = copy.deepcopy(record)
            saved["elapsed_ms"] = self.payload(record)["elapsed_ms"]
            _write(self._path(record["operation_id"]), saved, 0o600)

    def get(self, operation_id):
        """Caller holds lock. A restarted worker must never silently replay work."""
        record = self.records.get(operation_id)
        if record is not None or self.root is None:
            return record
        try:
            record = json.loads(self._path(operation_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if (not isinstance(record, dict) or record.get("operation_id") != operation_id
                or record.get("status") not in {"running", "completed", "failed"}
                or not isinstance(record.get("job_id"), str)):
            raise ValueError("归档回执不完整，请保留记录并核对文件")
        elapsed_ms = record.pop("elapsed_ms", 0)
        if (not isinstance(elapsed_ms, (int, float)) or not 0 <= elapsed_ms < float("inf")
                or not {"total", "completed", "failed_count", "skipped", "outcomes", "result", "http_status"} <= record.keys()):
            raise ValueError("归档回执字段不完整，请保留记录并核对文件")
        elapsed = elapsed_ms / 1000
        record["started"] = time.monotonic() - elapsed
        record["ended"] = None if record["status"] == "running" else record["started"] + elapsed
        if record["status"] == "running":
            record.update(status="failed", stage="failed", ended=time.monotonic(), http_status=409,
                          recovery_required=True, code="ARCHIVE_INTERRUPTED",
                          error="后台已重启，请先核对原归档文件，不会自动重新提交")
        self.prune()
        self.records[operation_id] = record
        return record

    def prune(self):
        # Called under lock; running operations must never lose their receipt.
        now = time.monotonic()
        for key, record in list(self.records.items()):
            if record["ended"] is not None and now - record["ended"] > self.ttl:
                del self.records[key]
        while len(self.records) >= self.limit:
            ended = [r for r in self.records.values() if r["ended"] is not None]
            if not ended:
                break
            del self.records[min(ended, key=lambda r: r["ended"])["operation_id"]]

    def begin(self, job_id, operation_id):
        with self.lock:
            previous = self.get(operation_id)
            if previous is not None:
                return previous, False
            self.prune()
            if len(self.records) >= self.limit:
                raise ValueError("归档进度台账已满，请等待正在执行的归档完成")
            record = dict(job_id=job_id, operation_id=operation_id, status="running",
                          stage="validating", total=0, completed=0, failed_count=0,
                          check_done=0, check_total=0, current_file="",
                          skipped=0, result=None, error=None, code=None,
                          started=time.monotonic(), ended=None, http_status=200,
                          outcomes={})
            self._persist(record)  # Persist intent before any photo can be changed.
            self.records[operation_id] = record
            return record, True

    def for_jobs(self, job_ids):
        """Include restart receipts when guarding a policy change."""
        with self.lock:
            if self.root is not None and self.root.exists():
                for path in self.root.glob("*.json"):
                    saved = json.loads(path.read_text(encoding="utf-8"))
                    if saved.get("job_id") in job_ids:
                        self.get(saved["operation_id"])
            return [copy.deepcopy(r) for r in self.records.values() if r["job_id"] in job_ids]

    def payload(self, record):
        # Caller holds lock so counters and final result are a consistent snapshot.
        public = {k: copy.deepcopy(v) for k, v in record.items()
                  if k not in {"started", "ended", "http_status", "outcomes"}}
        public["elapsed_ms"] = round(((record["ended"] or time.monotonic()) - record["started"]) * 1000)
        return public

    def cancel(self, job_ids, operation_id=None):
        with self.lock:
            if operation_id is not None:
                record = self.get(operation_id)
                if record is None:
                    raise KeyError(operation_id)
                if record["job_id"] not in job_ids or record["status"] != "running":
                    raise ValueError("归档操作不属于该任务或已结束，请刷新归档进度")
                running = [record]
            else:
                running = [r for r in self.records.values() if r["job_id"] in job_ids and r["status"] == "running"]
            for record in running:
                record["cancel_requested"] = True
                self._persist(record)
            return bool(running)

    def cancelled(self, record):
        with self.lock:
            return bool(record.get("cancel_requested"))

    def check(self, record, *, total=None, done=None, path=None):
        with self.lock:
            record["stage"] = "preparing"
            if total is not None:
                record["check_total"] = total
            if done is not None:
                record["check_done"] = done
            if path is not None:
                record["current_file"] = path

    def prepare(self, record, paths, *, stage="transferring"):
        with self.lock:
            record["outcomes"] = dict.fromkeys(paths)
            record["total"] = len(record["outcomes"])
            record.update(completed=0, failed_count=0, skipped=0, stage=stage)
            record["current_file"] = ""
            self._persist(record)

    def report(self, record, path, outcome):
        with self.lock:
            if outcome == "processing":
                if path in record["outcomes"]:
                    record["current_file"] = path
                return
            if path not in record["outcomes"] or record["outcomes"][path] is not None:
                return
            record["outcomes"][path] = outcome
            record[{"completed": "completed", "failed": "failed_count", "skipped": "skipped"}[outcome]] += 1
            self._persist(record)

    def finish(self, record, result, http_status):
        with self.lock:
            cancelled = bool(record.get("cancel_requested"))
            if cancelled:
                result = dict(result, ok=False, cancelled=True, error="已停止安排新照片；已完成的归档和撤销记录已保留")
            failed = cancelled or http_status >= 400 or not result.get("ok", True) or record["failed_count"] > 0
            # Photos not reached/committed after an abort are skipped, not invented failures.
            for path, outcome in record["outcomes"].items():
                if outcome is None:
                    record["outcomes"][path] = "skipped"
                    record["skipped"] += 1
            status = "failed" if failed else "completed"
            record.update(status=status, stage=status, ended=time.monotonic(),
                          current_file="",
                          result=copy.deepcopy(result), http_status=http_status,
                          error=result.get("error"), code="ARCHIVE_CANCELLED" if cancelled else "ARCHIVE_FAILED" if failed else None,
                          recovery_required=bool(result.get("recovery_required")))
            self._persist(record)
