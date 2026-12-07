import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from pic_selecter import api_budget as budget, scheduler_v2 as scheduler, llm_runtime as runtime
from pic_selecter import llm_judge as judge, scoring_ordinal as ordinal, selection, task_statistics as stats
from pic_selecter.grouper import ImageInfo


def ticket(model="vision", context=None, cost=200):
    value = scheduler.ticket_for("account", model, context)
    value["estimated_tokens"] = cost
    return value


def reserve(value, limits=(2, 2, 2), **kwargs):
    reason = budget.reserve(value, limits, **kwargs)
    if reason is None:
        value["reserved"] = True
    return reason


def test_budget_limits_shared_account_model_and_context():
    a, b, c = ticket(), ticket("other"), ticket()
    assert reserve(a) is None and reserve(b) is None
    assert reserve(c) == "concurrency"
    budget.release(b)
    assert reserve(c) is None
    budget.release(a)
    budget.release(c)


def test_budget_is_shared_with_another_backend_process():
    a = ticket()
    assert reserve(a, (1, 1, 1)) is None
    code = ("import json; from pic_selecter import api_budget as b; "
            "t=json.loads("+repr(json.dumps(ticket()))+"); print(b.reserve(t,(1,1,1)))")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "concurrency"
    budget.release(a)


def test_rate_limit_is_paced_and_recovers_after_window():
    a = ticket()
    assert reserve(a, rpm=2, now=100) is None
    budget.release(a)
    assert reserve(ticket(), rpm=2, now=101) == "rate"
    b = ticket()
    assert reserve(b, rpm=2, now=130) is None
    budget.release(b)
    assert reserve(ticket(), rpm=2, now=160) is None


def test_token_budget_uses_actual_usage_and_keeps_unknown_cost():
    a = ticket(cost=600)
    assert reserve(a, tpm=1000, now=100) is None
    assert reserve(ticket(cost=600), tpm=1000, now=101) == "tokens"
    a.update(physical_attempts=1, used_tokens=100)
    budget.release(a)
    b = ticket(cost=600)
    assert reserve(b, tpm=1000, now=102) is None
    b.update(physical_attempts=1, unknown_attempts=1)
    budget.release(b)
    assert reserve(ticket(cost=400), tpm=1000, now=103) == "tokens"
    assert reserve(ticket(cost=400), tpm=1000, now=162) is None


def test_latency_backoff_requires_sustained_slowing(monkeypatch):
    monkeypatch.setattr(runtime, "worker_ceiling", lambda:8)
    scheduler.scope_for(("account", "*"))
    scope = scheduler.scope_for(("account", "vision"))
    scope.limit = 4
    for n in range(8):
        scheduler.leave("account", "vision", started=100+n*10, now=101+n*10)
    scheduler.leave("account", "vision", started=180, now=200)
    assert scope.limit == 4
    scheduler.leave("account", "vision", started=201, now=221)
    scheduler.leave("account", "vision", started=222, now=242)
    assert scope.limit == 3 and scope.latency_short > scope.latency_long


def test_transient_error_reduces_only_affected_context():
    a = ticket(context={"side":512})
    b = ticket(context={"side":384})
    assert scheduler.admit("account", "vision", 1, now=100, ticket=a)
    other = scheduler.scope_for(("account", "vision", b["context"]))
    error = judge.LLMJudgeError("timeout")
    error.transient = True
    scheduler.leave("account", "vision", error, started=100, now=110, ticket=a)
    assert scheduler.scope_for(("account", "vision", a["context"])).limit == 1
    assert other.limit == 2


@pytest.mark.parametrize("managed", [True, False])
def test_scheduled_request_never_waits_on_second_limiter(monkeypatch, managed):
    value = runtime.limiter("vision", "observation_v42")
    monkeypatch.setattr(value, "acquire", lambda:pytest.fail("网络线程不能二次等待并发名额"))
    monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw:NS(
        choices=[NS(finish_reason="stop", message=NS(content="{}"))], usage={"total_tokens":100}))
    seen = []
    call = lambda:judge._chat_once_request(None, "vision", [], task_type="observation_v42")
    if managed:
        scheduler.run(["one"], lambda _:call(), lambda item, result:seen.append(result), model="vision", workers=1)
    else:
        seen.append(call())
    assert len(seen) == 1 and value._in_flight == 0


def test_due_retries_get_one_of_every_five_dispatches(monkeypatch):
    order = []
    retry = {"r1", "r2"}
    scheduler.run(["r1", "r2"]+[f"n{i}" for i in range(10)], lambda x:order.append(x), lambda *args:[],
                  model="vision", workers=1, retry_fn=lambda x:x in retry)
    assert order[4] == "r1" and order[9] == "r2"
    assert len(order) == 12


def test_cancel_returns_while_inflight_request_retains_permit():
    started, finish = threading.Event(), threading.Event()
    ctrl = runtime.TaskControl("vision")
    def work(_):
        started.set()
        assert finish.wait(5)
        return "result"
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(scheduler.run, ["one"], work, lambda *a:[], model="vision", workers=1, control=ctrl)
        try:
            assert started.wait(2)
            ctrl.cancel()
            with pytest.raises(runtime.TaskStopped):
                future.result(.7)
            assert any(scope.active for scope in scheduler._SCOPES.values())
        finally:
            finish.set()
            deadline = time.monotonic()+2
            while any(scope.active for scope in scheduler._SCOPES.values()) and time.monotonic() < deadline:
                time.sleep(.01)
    assert not any(scope.active for scope in scheduler._SCOPES.values())
    assert not scheduler._FLIGHTS


def test_immediate_resume_reuses_request_still_finishing_after_cancel():
    started, finish = threading.Event(), threading.Event()
    ctrl = runtime.TaskControl("vision")
    calls, results = [], []
    def work(_):
        calls.append(1)
        started.set()
        assert finish.wait(5)
        return "saved"
    def run(control):
        scheduler.run(["same-photo"], work, lambda item,value:results.append(value), model="vision",
                      workers=1, control=control, key_fn=lambda item:item)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run, ctrl)
        try:
            assert started.wait(2)
            ctrl.cancel()
            with pytest.raises(runtime.TaskStopped):
                first.result(.7)
            resumed = pool.submit(run, runtime.TaskControl("vision"))
            time.sleep(.1)
            assert calls == [1] and not resumed.done()
            finish.set()
            resumed.result(2)
        finally:
            finish.set()
    assert results == ["saved"] and calls == [1]


def test_cache_and_idle_cleanup_wait_for_cancelled_http_to_finish(monkeypatch):
    import app
    monkeypatch.setattr(app, "JOBS", {})
    monkeypatch.setattr(app, "SESSIONS", {})
    scope = scheduler.scope_for(("account", "*"))
    scope.active = 1
    assert "API请求" in app._cache_busy_reason()
    assert app._release_idle_memory() == []
    scope.active = 0


def photo(tmp_path):
    path = tmp_path/"photo.jpg"
    Image.new("RGB", (64,48)).save(path)
    return ImageInfo(path=str(path), phash="0")


def test_ordinal_retry_after_is_checkpointed_before_cancel_and_resumes_only_pending(tmp_path, monkeypatch):
    p = photo(tmp_path)
    saved, calls = {}, []
    config = selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL, experiment_id="baseline"))
    def fail(*args, **kwargs):
        calls.append(1)
        error = judge.RateLimitError("rate limit")
        error.retry_after = 600
        raise error
    monkeypatch.setattr(ordinal, "request", fail)
    def save(key, value):
        saved[key] = copy.deepcopy(value)
    def cancel():
        return bool(saved.get("v42_stages", {}).get(p.path, {}).get("retry_due_at"))
    with pytest.raises(runtime.TaskStopped):
        ordinal.score_paths([p], [p.path], "vision", config=config, checkpoint_cb=save, cancel_check=cancel, workers=1)
    state = saved["v42_stages"][p.path]
    assert state["retry_due_at"] > time.time()+590 and state["attempts"]["observe"] == 1
    assert not state.get("result")
    # 模拟退出600秒后恢复，不改变调度器的单调时钟。
    clock = time.time()+610
    monkeypatch.setattr(ordinal, "time", NS(time=lambda:clock, monotonic=time.monotonic))
    for scope in scheduler._SCOPES.values():
        scope.cooldown = 0
    def success(infos, *args, **kwargs):
        calls.append(2)
        return {ordinal.scoring_v42.photo_id(p.path):dict(reason="Visible", prediction=1, confidence=.8)}, {"model":"vision"}
    monkeypatch.setattr(ordinal, "request", success)
    result = ordinal.score_paths([p], [p.path], "vision", config=config, checkpoint=saved, checkpoint_cb=save, workers=1)
    assert calls == [1,2] and result[p.path]["stars"] == 2
    ordinal.score_paths([p], [p.path], "vision", config=config, checkpoint=saved, workers=1)
    assert calls == [1,2]


def test_statistics_exposes_waits_and_p95_without_filling_old_records():
    records = [dict(elapsed_seconds=x, queue_wait_seconds=2, quota_wait_seconds=1, retry_wait_seconds=0,
                    retry_attempt=int(x > 17)) for x in range(1,21)]
    value = stats.usage_summary(records)
    assert value["api_response_p95_seconds"] == 19
    assert value["queue_wait_mean_seconds"] == 2 and value["quota_wait_mean_seconds"] == 1
    assert value["retry_requests"] == 3
    assert stats.usage_summary([{}])["queue_wait_mean_seconds"] is None
    assert stats.usage_summary([{}])["retry_requests"] is None


@pytest.mark.parametrize("limit, failures, expected_status", [(5, 99, "failed"), (0, 6, "scored")])
def test_ordinal_transient_retry_uses_task_option_not_contract_budget(tmp_path, monkeypatch, limit, failures, expected_status):
    p = photo(tmp_path)
    calls = []
    config = selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL, experiment_id="baseline"))
    ctrl = runtime.TaskControl("vision")
    ctrl.rate_limit_retries = limit
    monkeypatch.setattr(judge, "retry_delay", lambda *a, **kw:0)
    def request(*args, **kwargs):
        calls.append(1)
        if len(calls) <= failures:
            error = judge.LLMJudgeError("timeout")
            error.transient = True
            raise error
        return {ordinal.scoring_v42.photo_id(p.path):dict(reason="Visible", prediction=1, confidence=.8)}, {}
    monkeypatch.setattr(ordinal, "request", request)
    result = ordinal.score_paths([p], [p.path], "vision", config=config, control=ctrl, workers=1)
    assert result[p.path]["score_status"] == expected_status
    assert len(calls) == (6 if limit else 7)
    if expected_status == "failed":
        assert result[p.path]["stars"] is None and not ordinal.valid_record(result[p.path])
