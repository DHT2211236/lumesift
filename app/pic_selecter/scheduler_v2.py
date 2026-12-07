"""跨任务账户/模型准入与到期重试。退避在调度线程完成，不占网络工作线程。"""
import contextvars
import hashlib
import heapq
import itertools
import json
import os
import sqlite3
import math
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from concurrent.futures import Future, ThreadPoolExecutor, wait, FIRST_COMPLETED

from . import llm_judge, llm_runtime, api_budget

_LOCK = threading.RLock()
_SCOPES = {}
_SEQUENCE = itertools.count()
_FLIGHTS = {}
_ROUTES = itertools.count()


def account_identity():
    from . import provider_pool
    return provider_pool.account_identity(llm_judge.active_config())


class Scope:
    def __init__(self):
        self.limit = min(2, llm_runtime.worker_ceiling())
        self.active = 0
        self.cooldown = 0
        self.successes = 0
        self.congestion = -1
        self.starts = deque()
        self.waiters = deque()
        self.observed_peak = 0
        self.contract_failures = 0
        self.latency_short = None
        self.latency_long = None
        self.samples = 0
        self.slow_samples = 0
        self.last_resize = -1
        self.token_estimate = 1024.0
        self.next_start = 0


def history_path():
    from .edition import CONFIG
    return Path(os.environ.get("SHIGUANG_SCHEDULER_HISTORY", str(CONFIG / "scheduler.json")))


def scope_for(key):
    if key not in _SCOPES:
        scope = Scope()
        try:
            saved = json.loads(history_path().read_text()).get("|".join(key), {})
            if (0 <= time.time()-saved.get("updated_at", 0) < 30*86400 and
                    type(saved.get("limit")) is int and 1 <= saved["limit"] <= 32):
                scope.limit = min(saved["limit"], llm_runtime.worker_ceiling())
                cost = saved.get("token_estimate")
                if isinstance(cost, (int, float)) and math.isfinite(cost) and cost > 0:
                    scope.token_estimate = cost
                until = saved.get("cooldown_until", 0)
                if isinstance(until, (int,float)) and math.isfinite(until) and until > 0:
                    scope.cooldown = time.monotonic()+max(0, until-time.time())
                for field in ("latency_short", "latency_long", "samples"):
                    value = saved.get(field)
                    if isinstance(value, (int,float)) and math.isfinite(value) and value >= 0:
                        setattr(scope, field, value)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        persisted = api_budget.health_read(["cooldown:"+context_key(key)])
        if persisted:
            until = next(iter(persisted.values()))["until"]
            scope.cooldown = time.monotonic()+max(0,until-time.time())
        _SCOPES[key] = scope
    return _SCOPES[key]


def remember(key, scope):
    from .llm_config import _write
    try:
        try:
            data = json.loads(history_path().read_text())
        except (OSError, ValueError):
            data = {}
        data["|".join(key)] = {"limit": max(1, min(scope.limit, scope.observed_peak or scope.limit)),
                              "token_estimate": scope.token_estimate, "updated_at": time.time(),
                              "cooldown_until": time.time()+max(0,scope.cooldown-time.monotonic()) if scope.cooldown else 0,
                              "latency_short":scope.latency_short, "latency_long":scope.latency_long, "samples":scope.samples}
        _write(history_path(), data, 0o600)
        api_budget.health_write("cooldown:"+context_key(key),
            dict(until=time.time()+max(0,scope.cooldown-time.monotonic())) if scope.cooldown else None)
    except (OSError, TypeError):
        pass  # 缓存不可写时继续使用本次内存反馈，不阻止任务。


def context_key(context):
    return hashlib.sha256(json.dumps(context or {}, sort_keys=True).encode()).hexdigest()[:20]


def ticket_for(account, model, context=None, *, queued_at=None, retry_attempt=0):
    scope_key = context_key(context)
    with _LOCK:
        estimate = scope_for((account, model, scope_key)).token_estimate
    return dict(id=uuid.uuid4().hex, account=account, model=model, context=scope_key,
                queued_at=time.monotonic() if queued_at is None else queued_at,
                estimated_tokens=max(1, int(estimate)), retry_attempt=retry_attempt,
                quota_wait_seconds=0.0, retry_wait_seconds=0.0, cooldown_wait_seconds=0.0,
                used_tokens=0, unknown_attempts=0, physical_attempts=0)


def _keys(account, model, ticket=None):
    keys = [(account, "*"), (account, model)]
    if ticket:
        if ticket.get("connection"):
            keys.append((account, "@connection", ticket["connection"]))
        keys.append((account, model, ticket["context"]))
    return keys


def _limits(account, model, ticket):
    keys = _keys(account, model, ticket)
    ceiling = llm_runtime.worker_ceiling()
    account_cap = (ticket or {}).get("account_concurrency") or ceiling
    connection_cap = (ticket or {}).get("max_concurrency") or ceiling
    return [min(scope_for(key).limit, connection_cap if len(key)>1 and key[1] == "@connection" else account_cap,
                1 if scope_for(key).cooldown else ceiling) for key in keys]


def provider_status(cfg):
    from . import provider_pool
    account = provider_pool.account_identity(cfg)
    with _LOCK:
        base = [scope_for((account,"*")), scope_for((account,cfg["model"]))]
        scopes = base+[s for key,s in _SCOPES.items() if key[0]==account and len(key)==3 and key[1] in {cfg["model"], "@connection"}
                       and (key[1] != "@connection" or key[2] == cfg["id"])]
        remaining = max((s.cooldown-time.monotonic() for s in scopes), default=0)
        return dict(cooldown_seconds=max(0,math.ceil(remaining)), recovering=any(s.cooldown for s in scopes))


def admit(account, model, owner, now=None, *, ticket=None):
    now = time.monotonic() if now is None else now
    with _LOCK:
        keys = _keys(account, model, ticket)
        scopes = [scope_for(key) for key in keys]
        for key, scope in _SCOPES.items():
            if key not in keys and owner in scope.waiters:
                scope.waiters.remove(owner)
        for scope in scopes:
            if owner not in scope.waiters:
                scope.waiters.append(owner)
            while scope.starts and scope.starts[0] <= now-60:
                scope.starts.popleft()
        rpm = (ticket or {}).get("rpm") or api_budget.quota("SHIGUANG_API_RPM")
        limits = _limits(account, model, ticket)
        reason = "cooldown" if any(now < s.cooldown for s in scopes) else "concurrency"
        if any(s.active >= limit or now < s.cooldown or s.waiters[0] != owner for s, limit in zip(scopes, limits)):
            if ticket:
                ticket["waiting_reason"] = reason
            return False
        if rpm > 0 and (len(scopes[0].starts) >= rpm or now < scopes[0].next_start):
            if ticket:
                ticket["waiting_reason"] = "rate"
            return False
        if ticket:
            if ticket.get("connection"):
                ticket["connection_limit"] = min(ticket.get("max_concurrency") or llm_runtime.worker_ceiling(), limits[-2])
            try:
                reason = api_budget.reserve(ticket, limits, rpm,
                                            ticket.get("tpm") or api_budget.quota("SHIGUANG_API_TPM"),
                                            global_limit=llm_runtime.worker_ceiling())
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                    raise llm_judge.RequestConfigurationError("本机调度额度记录不可用："+str(exc)) from exc
                reason = "concurrency"
            except (sqlite3.Error, OSError) as exc:
                raise llm_judge.RequestConfigurationError("本机调度额度记录不可用："+str(exc)) from exc
            ticket["waiting_reason"] = reason
            if reason:
                return False
            ticket.update(reserved=True, concurrency=min(limits),
                          in_flight_at_start=scopes[-1].active+1)
        for scope in scopes:
            scope.active += 1
            scope.observed_peak = max(scope.observed_peak, scope.active)
            scope.starts.append(now)
            scope.waiters.popleft()
        if rpm:
            scopes[0].next_start = now+60/rpm
        return True


def leave(account, model, error=None, started=None, now=None, *, ticket=None):
    now = time.monotonic() if now is None else now
    with _LOCK:
        keys = _keys(account, model, ticket)
        for key in keys:
            scope = scope_for(key)
            scope.active = max(0, scope.active-1)
            if isinstance(error, llm_judge.RateLimitError):
                if started is None or started > scope.congestion:
                    scope.limit = max(1, scope.limit//2)
                    scope.congestion = now
                scope.cooldown = max(scope.cooldown, now + (getattr(error, "retry_after", None) or 10))
                scope.successes = 0
                remember(key, scope)
            elif isinstance(error, llm_judge.ResponseContractError):
                scope.successes = 0
                if key[1] != "*":
                    scope.contract_failures += 1
                    if scope.contract_failures >= 3:
                        scope.limit = max(1, scope.limit//2)
                        delay = llm_judge.retry_delay(0, base=min(120, 2**min(scope.contract_failures-2, 7)))
                        scope.cooldown = max(scope.cooldown, now+delay)
                        remember(key, scope)
            elif error is not None and getattr(error, "transient", False):
                # 超时/5xx也属于拥堵信号；同一批在途失败只降一次。
                scope.successes = 0
                if key == keys[-1] and (started is None or started > scope.congestion):
                    scope.limit = max(1, scope.limit//2)
                    scope.congestion = now
                    scope.last_resize = now
                    remember(key, scope)
            elif error is None:
                scope.contract_failures = 0
                recovering = bool(scope.cooldown)
                scope.cooldown = 0
                scope.successes += 1
                slow = False
                if key == keys[-1] and started is not None:
                    latency = max(.001, now-started)
                    scope.samples += 1
                    scope.latency_short = latency if scope.latency_short is None else .3*latency+.7*scope.latency_short
                    scope.latency_long = latency if scope.latency_long is None else .05*latency+.95*scope.latency_long
                    slow = scope.samples >= 8 and scope.latency_short > 1.5*scope.latency_long
                    scope.slow_samples = scope.slow_samples+1 if slow else 0
                    if scope.slow_samples >= 3 and scope.limit > 1 and now-scope.last_resize >= 10:
                        scope.limit = max(1, scope.limit-1)
                        scope.last_resize = now
                        scope.successes = 0
                        scope.slow_samples = 0
                        remember(key, scope)
                    if ticket and ticket.get("physical_attempts") and not ticket.get("unknown_attempts"):
                        cost = ticket["used_tokens"]/ticket["physical_attempts"]
                        scope.token_estimate = .2*cost+.8*scope.token_estimate
                    remember(key, scope)
                if recovering:
                    remember(key, scope)
                if (scope.successes >= 12 and not slow and scope.observed_peak >= scope.limit
                        and now-max(scope.congestion, scope.last_resize) > 10):
                    scope.limit = min(llm_runtime.worker_ceiling(), scope.limit+1)
                    scope.successes = 0
                    scope.last_resize = now
                    remember(key, scope)
        if ticket:
            api_budget.release(ticket)


def forget(owner):
    with _LOCK:
        for scope in _SCOPES.values():
            try:
                scope.waiters.remove(owner)
            except ValueError:
                pass


def run(items, work, advance, *, model, control=None, cancel_check=None, workers=None, key_fn=None,
        batch_work=None, batch_key=None, batch_limit=None, local_fn=None, poll_items=None, priority_fn=None,
        ready_at_fn=None, defer_transient=False, batch_wait=0, request_context_fn=None, retry_fn=None):
    """advance(item, result)返回后续item；每个item的work只做一个网络阶段。"""
    owner = next(_SEQUENCE)
    ready = []
    timings = {}
    tickets = {}
    waits = {}
    fresh_since_retry = 0
    def enqueue(item, attempts=0, ready_at=0):
        due = max(ready_at, ready_at_fn(item) if ready_at_fn else 0)
        sequence = next(_SEQUENCE)
        timings[sequence] = time.monotonic()
        waits[sequence] = dict(checked_at=max(timings[sequence],due), quota_wait_seconds=0.0,
                               cooldown_wait_seconds=0.0, reason="concurrency")
        heapq.heappush(ready, (due, sequence, item, attempts))
    for item in items:
        enqueue(item)
    running = {}
    source_open = poll_items is not None
    batch_wait_started = {}
    parent = contextvars.copy_context()
    workers = max(1, min(workers or llm_runtime.worker_ceiling(), llm_runtime.worker_ceiling()))
    generation = control.generation if control else 0
    pooled = bool(llm_judge.active_config().get("provider_pool"))
    from . import provider_pool
    namespace = (getattr(control,"statistics_job",None), "pool" if pooled else (account_identity(),model))

    def flight_key(item):
        return hashlib.sha256(json.dumps([namespace,key_fn(item)],sort_keys=True,default=str).encode()).hexdigest() if key_fn else None

    def existing(item):
        key = flight_key(item)
        if not key:
            return "new", None
        with _LOCK:
            if key in _FLIGHTS:
                return "shared", _FLIGHTS[key]
        return api_budget.flight(key)

    def note_wait(entry, reason):
        state = waits[entry[1]]
        checked = time.monotonic()
        field = "quota_wait_seconds" if state["reason"] in {"rate","tokens"} else "cooldown_wait_seconds" if state["reason"] == "cooldown" else None
        if field:
            state[field] += max(0,checked-state["checked_at"])
        state.update(checked_at=checked,reason=reason)

    def remove(entries):
        sequences = {entry[1] for entry in entries}
        ready[:] = [entry for entry in ready if entry[1] not in sequences]
        heapq.heapify(ready)
        for sequence in sequences:
            timings.pop(sequence,None)
            waits.pop(sequence,None)
            tickets.pop(sequence,None)

    def reused(state, value):
        proxy = Future()
        if state == "done":
            proxy.set_result([value])
        else:
            original,index = value
            def transfer(done):
                if done.cancelled():
                    proxy.set_exception(llm_runtime.TaskStopped("原请求未发送"))
                elif done.exception() is not None:
                    proxy.set_exception(done.exception())
                else:
                    proxy.set_result([done.result()[index]])
            original.add_done_callback(transfer)
        return proxy

    def finalize(done, ticket, started):
        with ticket["finish_lock"]:
            if ticket.get("finalized"):
                return
            error = llm_runtime.TaskStopped("原请求未发送") if done.cancelled() else done.exception()
            outcomes = done.result() if error is None else None
            feedback = llm_judge.ResponseContractError("评分输出无效") if (
                defer_transient and outcomes and all(isinstance(r,dict) and r.get("invalid") for r in outcomes)) else error
            api_budget.finish_flights(ticket,outcomes)
            leave(ticket["account"],ticket["model"],feedback,started,ticket=ticket)
            if pooled:
                provider_pool.finished(ticket["config"],feedback,time.monotonic()-started,
                                       started_at=ticket["started_at"],ticket_id=ticket["id"])
            with _LOCK:
                for key in ticket.get("flight_keys",()):
                    if key in _FLIGHTS and _FLIGHTS[key][0] is done:
                        _FLIGHTS.pop(key,None)
            ticket["finalized"] = True

    def perform(bundle, ticket):
        token = llm_judge.set_thread_config(ticket["config"]) if ticket.get("config") else None
        with llm_runtime.worker_scope(control):
            llm_runtime.LOCAL.shared_admitted = True
            llm_runtime.LOCAL.admission = ticket
            try:
                return batch_work(bundle) if batch_work else [work(item) for item in bundle]
            finally:
                llm_runtime.LOCAL.shared_admitted = False
                llm_runtime.LOCAL.admission = None
                if token is not None:
                    llm_judge.reset_thread_config(token)

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="shiguang-v2")
    try:
        try:
            while ready or running or source_open:
                if control and generation != control.generation:
                    generation = control.generation
                    ready[:] = [(0, sequence, item, 0) for _, sequence, item, _ in ready]
                    heapq.heapify(ready)
                if source_open:
                    additions, source_done = poll_items()
                    source_open = not source_done
                    for item in additions:
                        enqueue(item)
                if cancel_check and cancel_check():
                    raise llm_runtime.TaskStopped("任务已取消")
                if control and control.stopped:
                    control.gate()
                paused = control and control.paused
                while ready and not paused and len(running) < workers and ready[0][0] <= time.monotonic():
                    current_model = control.model if control else model
                    account = account_identity()
                    eligible = [entry for entry in ready if entry[0] <= time.monotonic()]
                    def is_retry(entry):
                        return bool(entry[3] or (retry_fn(entry[2]) if retry_fn else entry[0] > 0))
                    if priority_fn:
                        first = min(eligible, key=lambda e:(priority_fn(e[2]), e[0], e[1]))
                    else:
                        preferred = [e for e in eligible if is_retry(e) == (fresh_since_retry >= 4)]
                        first = min(preferred or eligible, key=lambda e:(e[0], e[1]))
                    item = first[2]
                    if local_fn and local_fn(item):
                        remove([first])
                        for follow in advance(item, work(item)) or ():
                            enqueue(follow)
                        continue
                    state,value = existing(item)
                    if state in {"shared","done"}:
                        shared = reused(state,value)
                        remove([first])
                        from . import task_statistics
                        task_statistics.scheduler_event(control,"inflight_reused" if state == "shared" else "saved_response_reused",flight_key(item))
                        running[shared] = ([item],first[3],current_model,None,[flight_key(item)],None)
                        continue
                    if state == "active":
                        note_wait(first,"flight")
                        # 未知在途请求不能阻塞其他独立照片。
                        others = [entry for entry in eligible if entry is not first and existing(entry[2])[0] != "active"]
                        if not others:
                            break
                        first = min(others,key=lambda e:(e[0],e[1]))
                        item = first[2]
                        if local_fn and local_fn(item):
                            remove([first])
                            for follow in advance(item,work(item)) or ():
                                enqueue(follow)
                            continue
                        state,value = existing(item)
                        if state in {"shared","done"}:
                            shared=reused(state,value)
                            remove([first])
                            from . import task_statistics
                            task_statistics.scheduler_event(control,"inflight_reused" if state == "shared" else "saved_response_reused",flight_key(item))
                            running[shared]=([item],first[3],current_model,None,[flight_key(item)],None)
                            continue
                    bundle_entries = [first]
                    limit = batch_limit(item) if batch_limit else 1
                    if batch_key and limit > 1:
                        group_key = batch_key(item)
                        bundle_entries += [entry for entry in sorted(ready) if entry is not first and entry[0] <= time.monotonic()
                                           and entry[3] == first[3] and is_retry(entry) == is_retry(first)
                                           and batch_key(entry[2]) == group_key and existing(entry[2])[0] == "new"][:limit-1]
                    bundle = [entry[2] for entry in bundle_entries]
                    if batch_wait and source_open and len(bundle) < limit:
                        group_key = batch_key(item) if batch_key else item
                        began = batch_wait_started.setdefault(group_key, time.monotonic())
                        if time.monotonic() - began < batch_wait:
                            break
                        batch_wait_started.pop(group_key, None)
                    attempts = first[3]
                    chosen = None
                    keys = [flight_key(x) for x in bundle] if key_fn else []
                    reasons = []
                    if pooled:
                        candidates = provider_pool.configs()
                        if not candidates:
                            all_rows = provider_pool.configs(include_blocked=True)
                            if running:
                                break
                            message = "全部已勾选供应商不可用，请在模型设置中修正配置或启用其他供应商"
                            faults = [provider_pool.status(r) for r in all_rows]
                            account_errors = {
                                "api_authentication": llm_judge.AuthenticationError,
                                "api_balance": llm_judge.BalanceInsufficientError,
                            }
                            for kind, error_type in account_errors.items():
                                fault = next((f for f in faults if f.get("error_kind") == kind), None)
                                if fault:
                                    if fault.get("error"):
                                        message += "\n" + fault["error"]
                                    error = error_type(message)
                                    break
                            else:
                                raise llm_judge.RequestConfigurationError(message)
                            if control and control.on_pause:
                                control.block(error, control.generation)
                                control.gate()
                                for r in all_rows:
                                    provider_pool.retry(r)
                                continue
                            raise error
                        offset = next(_ROUTES) % len(candidates)
                        candidates = candidates[offset:] + candidates[:offset]
                        prepared = []
                        for cfg in candidates:
                            candidate_account = provider_pool.account_identity(cfg)
                            context = {**(request_context_fn(bundle) if request_context_fn else {}),
                                       "connection":cfg["connection_id"], "reasoning_effort":cfg.get("reasoning_effort","auto")}
                            candidate = ticket_for(candidate_account,cfg["model"],context,queued_at=timings[first[1]],
                                retry_attempt=max(attempts,int(retry_fn(item) if retry_fn else is_retry(first))))
                            candidate.update(config=cfg,connection=cfg["connection_id"],max_concurrency=cfg.get("concurrency") or llm_runtime.worker_ceiling(),
                                account_concurrency=cfg["account_concurrency"],rpm=cfg["account_rpm"],tpm=cfg["account_tpm"],probe_scopes=cfg["probe_scopes"],flight_keys=keys)
                            with _LOCK:
                                scopes = [scope_for(k) for k in _keys(candidate_account,cfg["model"],candidate)]
                                limits = _limits(candidate_account,cfg["model"],candidate)
                                busy = max(s.active/limit for s,limit in zip(scopes,limits))
                                latency = scopes[-1].latency_short if scopes[-1].samples >= 3 else None
                            prepared.append((busy,latency,candidate))
                        comparable = len({c["model"] for _,_,c in prepared}) == 1 and all(latency is not None for _,latency,_ in prepared)
                        prepared.sort(key=lambda row:(row[0],row[1] if comparable else 0))
                        for _,_,candidate in prepared:
                            with _LOCK:
                                admitted = not any(k in _FLIGHTS for k in keys) and admit(candidate["account"],candidate["model"],owner,ticket=candidate)
                            if admitted:
                                chosen=candidate
                                break
                            reasons.append(candidate.get("waiting_reason","flight"))
                    else:
                        context = request_context_fn(bundle) if request_context_fn else {}
                        ticket = tickets.get(first[1])
                        if ticket is None or ticket["model"] != current_model or ticket["account"] != account:
                            ticket = tickets[first[1]] = ticket_for(account,current_model,context,queued_at=timings[first[1]],
                                retry_attempt=max(attempts,int(retry_fn(item) if retry_fn else is_retry(first))))
                        ticket["flight_keys"] = keys
                        with _LOCK:
                            if not any(k in _FLIGHTS for k in keys) and admit(account,current_model,owner,ticket=ticket):
                                chosen=ticket
                        reasons.append(ticket.get("waiting_reason","flight"))
                    if chosen is None:
                        if reasons and all(r == "oversized" for r in reasons):
                            raise llm_judge.RequestConfigurationError("本次请求估计Token超过全部可用接口的每分钟Token上限，请提高限额或启用其他接口；进度已保留")
                        reason = "concurrency" if "concurrency" in reasons else next((r for r in reasons if r != "oversized"),"concurrency")
                        note_wait(first,reason)
                        break
                    ticket=chosen
                    account,current_model=ticket["account"],ticket["model"]
                    note_wait(first,"dispatch")
                    started=time.monotonic()
                    ticket.update(started_at=time.time(),finish_lock=threading.Lock(),
                        queue_wait_seconds=max(0,started-timings[first[1]]),
                        retry_wait_seconds=max(0,min(started,first[0])-timings[first[1]]),
                        **{field:waits[first[1]][field] for field in ("quota_wait_seconds","cooldown_wait_seconds")})
                    remove(bundle_entries)
                    fresh_since_retry=0 if is_retry(first) else fresh_since_retry+1
                    with _LOCK:
                        future=pool.submit(parent.copy().run,perform,bundle,ticket)
                        running[future]=(bundle,attempts,current_model,started,keys,ticket)
                        for index,key in enumerate(keys):
                            _FLIGHTS[key]=(future,index)
                    if pooled:
                        provider_pool.started(ticket["config"])
                    future.add_done_callback(lambda done,t=ticket,s=started:finalize(done,t,s))
                if running:
                    complete, _ = wait(running, timeout=.1, return_when=FIRST_COMPLETED)
                else:
                    complete = []
                    # 仅调度器休眠；退避项不占线程/额度。
                    time.sleep(.1)
                for future in complete:
                    bundle, attempts, sent_model, started, keys, ticket = running.pop(future)
                    if started is not None:
                        finalize(future,ticket,started)
                    error = future.exception()
                    outcomes = future.result() if error is None else None
                    if error is None:
                        if control and not any(entry[3] for entry in ready):
                            control.clear_retry(("scheduler", owner))
                        for item, result in zip(bundle, outcomes):
                            for follow in advance(item, result) or ():
                                enqueue(follow)
                        api_budget.acknowledge(keys or ())
                        continue
                    if isinstance(error, llm_runtime.TaskStopped):
                        if started is None and not (control and control.stopped):
                            for item in bundle:
                                enqueue(item)
                            continue
                        raise error
                    if not pooled and control and sent_model != control.model:
                        for item in bundle:
                            enqueue(item)
                        continue
                    if isinstance(error, llm_judge.ContentRejectedError):
                        for item in bundle:
                            for follow in advance(item, error) or ():
                                enqueue(follow)
                        continue
                    kind = llm_judge.request_error_kind(error)
                    if pooled and kind in {"api_configuration", "api_balance", "api_authentication"}:
                        for item in bundle:
                            enqueue(item, attempts+1)
                        continue
                    if kind == "api_configuration":
                        if control:
                            control.fail(error)
                        raise error
                    if kind in {"api_balance", "api_authentication"}:
                        if control and control.on_pause:
                            control.block(error, control.generation)
                            for item in bundle:
                                enqueue(item)
                        else:
                            raise error
                        continue
                    retryable = isinstance(error, llm_judge.LLMJudgeError)
                    limit = control.rate_limit_retries if control else 5
                    if retryable and defer_transient:
                        for item in bundle:
                            for follow in advance(item, error) or ():
                                enqueue(follow)
                    elif retryable and (control and control.on_pause or limit == 0 or attempts < limit):
                        delay = llm_judge.retry_delay(attempts, error, base=min(120, 2**min(attempts+1, 7)))
                        if control:
                            control.note_retry(error, max(delay, (getattr(error, "retry_after", None) or 10) if isinstance(error, llm_judge.RateLimitError) else delay), ("scheduler", owner))
                        for item in bundle:
                            enqueue(item, attempts+1, time.monotonic()+delay)
                    else:
                        for item in bundle:
                            for follow in advance(item, error) or ():
                                enqueue(follow)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    finally:
        if control:
            control.clear_retry(("scheduler", owner))
        forget(owner)
