"""请求级并发历史、可恢复任务控制与无凭据遥测。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import threading
import time
from contextlib import contextmanager
from . import edition

LOCAL = threading.local()
_LOCK = threading.RLock()
_LIMITERS = {}


SCORE_RUNTIME_CONTEXT_VERSION = 1


def score_request_context(image_side, granularity, batch_size=None):
    context = {
        "image_side": int(image_side),
        "granularity": str(granularity),
        "context_version": SCORE_RUNTIME_CONTEXT_VERSION,
    }
    if context["granularity"] == "single":
        context["batch_size"] = 1
    elif batch_size is not None:
        context["batch_size"] = int(batch_size)
    return context


def identity(model, task_type, context=None):
    try:
        from .llm_judge import active_config
        config = active_config()
        service = (config.get("base_url") or "https://ark.cn-beijing.volces.com/api/v3").rstrip("/")
        key_id = hashlib.sha256((config.get("api_key") or "").encode()).hexdigest()
    except Exception:
        service = os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3").rstrip("/")
        key_id = hashlib.sha256(os.getenv("ARK_API_KEY", "").encode()).hexdigest()
    scope = {"task_type": task_type, "context": context or {}}
    return hashlib.sha256(json.dumps([service, key_id, model, scope], sort_keys=True).encode()).hexdigest()


class NoStableConcurrencyError(RuntimeError):
    pass


def probe_concurrency_decreasing(high, probe, verify_rounds=2, decrement=2):
    """从配置上限开始每次递减固定路数，寻找稳定并发档位。

    probe(limit) 必须对该档执行真实重叠请求并返回 bool。
    """
    high = max(1, int(high))
    verify_rounds = max(1, int(verify_rounds))
    decrement = max(1, int(decrement))
    candidate = high
    while candidate >= 2:
        stable = True
        for _ in range(verify_rounds):
            try:
                if not probe(candidate):
                    stable = False
                    break
            except Exception as exc:
                from .llm_judge import AuthenticationError, BalanceInsufficientError
                if isinstance(exc, (AuthenticationError, BalanceInsufficientError, TaskStopped)):
                    raise
                stable = False
                break
        if stable:
            return candidate
        candidate -= decrement
    raise NoStableConcurrencyError("没有通过验证的可用并发值")


def _available_memory_gb():
    """跨 Windows/macOS/Linux 的轻量内存探测；失败时返回 None。"""
    try:
        if hasattr(os, "sysconf"):
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if pages > 0 and page_size > 0:
                return (pages * page_size) / (1024 ** 3)
    except (AttributeError, OSError, ValueError):
        pass
    if os.name == "nt":
        try:
            import ctypes
            class _MemoryStatus(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("memory_load", ctypes.c_ulong),
                            ("total", ctypes.c_ulonglong), ("available", ctypes.c_ulonglong),
                            ("page_file", ctypes.c_ulonglong), ("available_page_file", ctypes.c_ulonglong),
                            ("virtual_total", ctypes.c_ulonglong), ("virtual_available", ctypes.c_ulonglong),
                            ("extended", ctypes.c_ulonglong)]
            status = _MemoryStatus()
            status.length = ctypes.sizeof(_MemoryStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return status.total / (1024 ** 3)
        except (AttributeError, OSError, TypeError):
            pass
    return None


def performance_profile():
    """返回本机资源档位；任务线程可用 set_task_profile 覆盖。"""
    forced = getattr(LOCAL, "performance_profile", "") or os.getenv("PIC_SELECTER_PROFILE", "")
    forced = str(forced).strip().lower()
    if forced in {"low", "balanced", "high"}:
        return forced
    cpu = os.cpu_count() or 2
    memory = _available_memory_gb()
    if cpu <= 4 or (memory is not None and memory < 8):
        return "low"
    if cpu >= 12 and (memory is None or memory >= 24):
        return "high"
    return "balanced"


def set_task_profile(profile):
    """设置当前工作线程的任务档位，None/auto 恢复自动探测。"""
    LOCAL.performance_profile = "" if profile in (None, "", "auto") else str(profile)


def worker_ceiling():
    forced = os.getenv("ARK_MAX_WORKERS")
    if forced:
        try:
            return max(1, min(32, int(forced)))
        except ValueError:
            pass
    limits = {"low": 3, "balanced": 8, "high": 16}
    return min(limits[performance_profile()], max(1, os.cpu_count() or 2))


def history_path():
    return Path(os.getenv("PIC_SELECTER_CONCURRENCY_HISTORY", str(Path.home() / ".config/pic_selecter/concurrency_v2.json")))


def _read_history_record(ident):
    try:
        record = json.loads(history_path().read_text()).get(ident, {})
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(record, dict) or record.get("version") != 4:
        return {}
    updated_at = record.get("updated_at")
    if not isinstance(updated_at, (int, float)) or not time.time() - 30 * 86400 < updated_at <= time.time():
        return {}
    return record


def _reliable_limit(record):
    return (type(record.get("observed_limit")) is int
            and 1 <= record["observed_limit"] <= 32
            and type(record.get("successes")) is int and record["successes"] >= 3)


def limiter(model, task_type, context=None):
    from .llm_judge import _AdaptiveLimiter
    ident = identity(model, task_type, context)
    ceiling = worker_ceiling()
    with _LOCK:
        if (ident, ceiling) not in _LIMITERS:
            record = _read_history_record(ident)
            reliable = _reliable_limit(record)
            initial = min(ceiling, record["observed_limit"]) if reliable else min(2, ceiling)
            value = _AdaptiveLimiter(initial, ceiling)
            value._history_id = ident
            value._history_successes = 0
            value._history_observed = 0
            value._history_epoch = 0
            value._probe_at = record.get("probe_at", 0) if reliable else 0
            value._probe_limit = record.get("probe_limit", 0) if reliable else 0
            value._probe_ceiling = record.get("probe_ceiling", 0) if reliable else 0
            _LIMITERS[(ident, ceiling)] = value
        return _LIMITERS[(ident, ceiling)]


def probe_is_fresh(value, ceiling=None, max_age=7 * 86400):
    record = _read_history_record(value._history_id)
    probe_at = record.get("probe_at")
    probe_limit = record.get("probe_limit")
    probe_ceiling = record.get("probe_ceiling")
    ceiling = worker_ceiling() if ceiling is None else int(ceiling)
    return (type(probe_limit) is int and 1 <= probe_limit <= 32
            and probe_ceiling == ceiling
            and isinstance(probe_at, (int, float))
            and time.time() - max_age < probe_at <= time.time())


def store_probe_result(value, observed_limit, configured_ceiling=None, safety_ratio=0.8):
    configured_ceiling = worker_ceiling() if configured_ceiling is None else int(configured_ceiling)
    observed_limit = max(1, min(configured_ceiling, int(observed_limit)))
    safe_limit = max(1, min(configured_ceiling, int(observed_limit * float(safety_ratio))))
    path = history_path()
    with _LOCK:
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
            now = time.time()
            data[value._history_id] = {
                "version": 4,
                "limit": safe_limit,
                "observed_limit": safe_limit,
                "successes": 3,
                "updated_at": now,
                "probe_limit": observed_limit,
                "probe_ceiling": configured_ceiling,
                "probe_at": now,
                "safety_ratio": float(safety_ratio),
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(path)
            value._probe_at = now
            value._probe_limit = observed_limit
            value._probe_ceiling = configured_ceiling
            value._history_successes = 3
            value._history_observed = safe_limit
            value._limit = min(value._max, safe_limit)
            with value._cond:
                value._cond.notify_all()
            return safe_limit
        except (OSError, ValueError, TypeError):
            return None


def remember(value, success=False, observed=1, epoch=None):
    with _LOCK:
        if success:
            if epoch != value._history_epoch:
                return
            value._history_successes += 1
            value._history_observed = max(value._history_observed, min(observed, value.current_limit))
        else:
            value._history_epoch += 1
            value._history_successes = 0
            value._history_observed = 0
            value._probe_at = 0
            value._probe_limit = 0
            value._probe_ceiling = 0
            value._limit = 1
        path = history_path()
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
            previous = data.get(value._history_id, {})
            if not isinstance(previous, dict) or previous.get("version") != 4:
                previous = {}
            if not success:
                for key in ("probe_limit", "probe_ceiling", "probe_at", "safety_ratio"):
                    previous.pop(key, None)
                previous["observed_limit"] = 0
                previous["successes"] = 0
            data[value._history_id] = {
                **previous,
                "version": 4,
                "limit": value.current_limit,
                "observed_limit": max(value._history_observed, previous.get("observed_limit", 0)),
                "successes": value._history_successes,
                "updated_at": time.time(),
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(path)
        except (OSError, ValueError, TypeError):
            pass


def telemetry(record):
    path = os.getenv("PIC_SELECTER_REQUEST_LOG")
    if path:
        try:
            with _LOCK:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass


class TaskStopped(RuntimeError):
    pass


class StaleRequest(TaskStopped):
    """CP19：请求在排队拿到发送槽位时，任务已因认证／余额失败进入暂停，或用户已改选模型（generation 变化）——
    不得用旧模型发出；由 TaskControl.invoke 捕获后回到 gate() 等待用户决定。"""


@contextmanager
def worker_scope(control=None, probe=False):
    """调度线程统一处理失败；工作线程只检查闸门并返回错误。"""
    previous = tuple(getattr(LOCAL, name, None) for name in ("control", "defer_failures", "probe"))
    LOCAL.control, LOCAL.defer_failures, LOCAL.probe = control, True, probe
    try:
        if control:
            control.gate()
        yield
    finally:
        LOCAL.control, LOCAL.defer_failures, LOCAL.probe = previous


def check_stopped(control=None):
    control = control or getattr(LOCAL, "control", None)
    if control:
        control.gate()


class TaskControl:
    """同一任务全部工作线程共享的请求闸门；暂停期间不发新请求。"""
    def __init__(self, model, on_pause=None, cancel_check=None):
        self.model = model
        self.on_pause = on_pause
        self.cancel_check = cancel_check
        self.condition = threading.Condition(threading.RLock())
        self.paused = False
        self.hold_new = False  # CP19：认证／余额失败后、正式暂停前，挡住其余请求（避免旧模型抢到刚释放的槽位）
        self.hold_new_until = 0.0  # 保护上限：最多 5 秒，避免未进入 pause 的路径造成死锁
        self.stopped = False
        self.fatal_error = None
        self.error = ""
        self.generation = 0
        # 用户在暂停弹窗选择的限流重试次数；默认保持原有5次。
        self.rate_limit_retries = 5
        self.auth_balance_retries = 2
        self.failure_summary = {}
        self._retry_waits = {}
        self.error_kind = ""
        self.skip_content_rejections = True
        self.on_content_skip = None

    def restore_content_policy(self, checkpoint=None, checkpoint_cb=None):
        self.skip_content_rejections = self.skip_content_rejections or bool((checkpoint or {}).get("content_policy", {}).get("continue_remaining"))
        if checkpoint_cb:
            self.on_content_skip = lambda: checkpoint_cb("content_policy", {"continue_remaining": True})

    def note_retry(self, error, delay, key=None, generation=None):
        from .llm_judge import RateLimitError, request_error_kind
        if request_error_kind(error) != "retry":
            return
        with self.condition:
            if self.paused or self.stopped or (generation is not None and generation != self.generation):
                return
            self._retry_waits[key if key is not None else threading.get_ident()] = {
                "reason": "模型限流" if isinstance(error, RateLimitError) else "请求未完成，后台补试",
                "retry_at": time.time() + max(0, delay),
            }

    def clear_retry(self, key=None):
        with self.condition:
            self._retry_waits.pop(key if key is not None else threading.get_ident(), None)

    def retry_status(self):
        with self.condition:
            if self.paused or self.stopped or not self._retry_waits:
                return {}
            return dict(max(self._retry_waits.values(), key=lambda item: item["retry_at"]))

    def gate(self):
        with self.condition:
            while (self.paused or self.holding_new()) and not self.stopped:
                if self.cancel_check and self.cancel_check():
                    self.stopped = True
                    break
                self.condition.wait(0.25)
            if self.fatal_error is not None:
                raise type(self.fatal_error)(str(self.fatal_error))
            if self.stopped or (self.cancel_check and self.cancel_check()):
                raise TaskStopped("任务已停止")
            return self.model

    def block(self, error, generation):
        from .llm_judge import safe_error, request_error_kind
        kind = request_error_kind(error)
        with self.condition:
            self.hold_new = False  # CP19：暂停与否在此锁内确定；hold_new 不再需要
            self.condition.notify_all()
            if self.stopped or generation != self.generation:
                return
            if kind not in {"api_balance", "api_authentication"}:
                if kind == "api_configuration":
                    self.fail(error)
                return
            if not self.paused:
                self.paused = True
                from . import task_statistics
                task_statistics.activity(getattr(self, "statistics_run", None), False)
                self._retry_waits.clear()
                self.error = safe_error(error)
                self.error_kind = kind
                if self.on_pause:
                    self.on_pause(self.error)

    def pause(self, error, generation):
        from .llm_judge import request_error_kind
        if request_error_kind(error) == "content_rejected":
            raise error
        if self.retries_continuously(error):
            with self.condition:
                self.hold_new = False; self.condition.notify_all()
            from .llm_judge import retry_delay, retry_wait
            retry_wait(retry_delay(4, error), self)
            return self.gate()
        self.block(error, generation)
        self.gate()

    def retries_continuously(self, error):
        from .llm_judge import request_error_kind
        return request_error_kind(error) == "retry"

    def fail(self, error):
        with self.condition:
            from .llm_judge import request_error_kind, safe_error
            self.error_kind = request_error_kind(error)
            self.error = safe_error(error)
            self.fatal_error = error
            self.stopped = True
            self.condition.notify_all()

    def authentication_failed(self, error):
        # 交互任务交给调度层暂停；非交互调用保持原来的终止语义。
        if not self.on_pause:
            self.fail(error)
            return
        # CP19：在释放发送槽位之前就挡住其余请求；正式暂停由 invoke → pause → block 完成并清除该标记
        with self.condition:
            if not self.stopped:
                self.hold_new = True
                self.hold_new_until = time.monotonic() + 5

    def holding_new(self):
        """hold_new 仅在保护上限内有效。"""
        return self.hold_new and time.monotonic() < self.hold_new_until

    def cancel(self):
        """立即唤醒等待中的请求；正在进行的网络请求在返回后由闸门收尾。"""
        with self.condition:
            from . import task_statistics
            task_statistics.activity(getattr(self, "statistics_run", None), False)
            self.stopped = True
            self.paused = False
            self.hold_new = False
            self._retry_waits.clear()
            self.condition.notify_all()

    def decide(self, action, model=None, rate_limit_retries=None):
        with self.condition:
            if action == "stop":
                self.stopped = True
            elif action in {"retry", "model", "continue_remaining"} and self.paused and not self.stopped:
                if action == "continue_remaining" and self.error_kind != "content_rejected":
                    raise ValueError("仅内容审核拒绝可以继续其余任务")
                if rate_limit_retries is not None:
                    if type(rate_limit_retries) is not int or rate_limit_retries not in {0, 5, 10, 25}:
                        raise ValueError("重试次数只能是5、10、25或持续重试")
                if action == "model":
                    if not isinstance(model, str) or not model.strip():
                        raise ValueError("请选择模型")
                    self.model = model.strip()
                if action == "continue_remaining":
                    if self.on_content_skip:
                        self.on_content_skip()
                    self.skip_content_rejections = True
                if rate_limit_retries is not None:
                    self.rate_limit_retries = rate_limit_retries
                self.generation += 1
                self.paused = False
                self.hold_new = False
                self.error = ""
                self.error_kind = ""
                self.failure_summary = {}
                self._retry_waits.clear()
            else:
                raise ValueError("任务未暂停或操作无效")
            from . import task_statistics
            task_statistics.activity(getattr(self, "statistics_run", None), not self.paused and not self.stopped)
            self.condition.notify_all()

    def invoke(self, fn):
        from . import task_statistics
        task_statistics.activity(getattr(self, "statistics_run", None), not self.paused and not self.stopped)
        from .llm_judge import LLMJudgeError, AuthenticationError, BalanceInsufficientError, ContentRejectedError, RequestConfigurationError
        previous = getattr(LOCAL, "control", None)
        previous_generation = getattr(LOCAL, "invoke_generation", None)
        LOCAL.control = self
        attempts = 0
        try:
            while True:
                current_model = self.gate()
                generation = self.generation
                LOCAL.invoke_generation = generation
                try:
                    result = fn(current_model)
                    self.clear_retry()
                    return result
                except StaleRequest:
                    continue  # CP19：未发送；回到闸门等待用户决定后以当前模型重试
                except (AuthenticationError, BalanceInsufficientError) as exc:
                    if not self.on_pause:
                        self.fail(exc)
                        raise
                    if getattr(LOCAL, "defer_failures", False):
                        raise
                    self.pause(exc, generation)
                except ContentRejectedError as exc:
                    raise
                except RequestConfigurationError as exc:
                    self.fail(exc)
                    raise
                except LLMJudgeError as exc:
                    if getattr(LOCAL, "defer_failures", False) or not self.on_pause:
                        raise
                    from .llm_judge import retry_wait, retry_delay
                    delay = retry_delay(attempts, exc, base=min(120, 2 ** min(attempts + 1, 7)))
                    attempts += 1
                    self.note_retry(exc, delay, generation=generation)
                    retry_wait(delay, self)
        finally:
            LOCAL.control = previous
            LOCAL.invoke_generation = previous_generation


class ScoreCache:
    def __init__(self, directory=None):
        self.directory = Path(directory or os.getenv("PIC_SELECTER_SCORE_CACHE", str(Path.home() / ".cache/pic_selecter/scores_v2")))

    def key(self, info, model, settings):
        stat = Path(info.path).stat()
        companions = [(p, Path(p).stat().st_size, Path(p).stat().st_mtime_ns)
                      for p in (getattr(info, "companions", []) or []) if Path(p).exists()]
        from .llm_judge import SCORE_CACHE_VERSION, SCORE_PROMPT_HEAD, SCORE_PROMPT_TAIL, SCORE_PROMPT_RAW, SCORE_BATCH_PROMPT
        prompt_id = hashlib.sha256((SCORE_PROMPT_HEAD + SCORE_PROMPT_TAIL + SCORE_PROMPT_RAW + SCORE_BATCH_PROMPT).encode()).hexdigest()
        raw = [identity(model, "scoring"), SCORE_CACHE_VERSION, prompt_id, str(Path(info.path).resolve()),
               stat.st_size, stat.st_mtime_ns, companions, settings]
        return hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()

    def get(self, key):
        try:
            value = json.loads((self.directory / (key + ".json")).read_text())
            return value if isinstance(value, dict) and value.get("score_status") == "scored" else None
        except (OSError, ValueError):
            return None

    def put(self, key, value):
        if value.get("score_status") != "scored":
            return
        with _LOCK:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / (key + ".json")
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(value, ensure_ascii=False))
            temp.replace(path)
