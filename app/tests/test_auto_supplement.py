"""自动补评的公平性、退避、断点与故障边界；不调用真实 API。"""
import copy
import json
import time
from types import SimpleNamespace

import pytest

import app
from pic_selecter import scoring_pipeline_v42 as pipeline, scoring_contracts_v42 as contract
from pic_selecter import scheduler_v2, llm_judge as judge
from pic_selecter.llm_runtime import TaskControl, TaskStopped
from test_dimension_scoring import offline_request


@pytest.fixture
def photos(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "fingerprint", lambda info: info.path)
    monkeypatch.setattr(judge, "retry_delay", lambda *a, **kw: 0)
    monkeypatch.setattr(judge, "_client", lambda: pytest.fail("禁止真实 API"))
    return [SimpleNamespace(path=str(tmp_path/f"photo-{i}.jpg"), companions=[]) for i in range(3)]


def save_to(checkpoint):
    return lambda k, v: checkpoint.update({k: copy.deepcopy(v)})


def test_retries_are_interleaved_after_four_normal_requests(photos, monkeypatch, tmp_path):
    calls, progress = [], []
    failed = 0
    def request(info, model, stage, profile=None, **kw):
        nonlocal failed
        calls.append((info.path, stage, kw.get("dimension"), kw.get("output_attempt", 0)))
        if info == photos[0] and kw.get("dimension") == "D4" and failed < 3:
            failed += 1
            raise contract.ContractError("原因字段缺失")
        return offline_request(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", request)
    control = TaskControl("offline", on_pause=lambda _: pytest.fail("不应暂停"))
    result = pipeline.score_paths(photos, [i.path for i in photos], "offline", control=control, workers=1,
        cache_dir=tmp_path/"cache", progress_cb=lambda *a: progress.append(a))
    retries = [i for i, (path, _, dim, attempt) in enumerate(calls) if path == photos[0].path and dim == "D4" and attempt > 0]
    assert len(retries) == 3
    assert retries[1]-retries[0] == retries[2]-retries[1] == 5
    assert all(r["score_status"] == "scored" for r in result.values())
    assert any(e[4]["scoring_progress"]["retrying"] == 1 for e in progress)
    assert progress[-1][4]["scoring_progress"]["retrying"] == 0


def test_cancelled_supplement_restores_saved_dimensions_and_attempts(photos, monkeypatch, tmp_path):
    photo = photos[0]
    cp, calls = {}, []
    monkeypatch.setattr(judge, "retry_delay", lambda *a, **kw: 120)
    def request(info, model, stage, profile=None, **kw):
        if kw.get("dimension") == "D4":
            raise contract.ContractError("缺少证据")
        return offline_request(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", request)
    def cancel():
        state = cp.get("v42_stages", {}).get(photo.path, {})
        return len(state.get("dimension_round", {}).get("dimensions", {})) == 11
    with pytest.raises(TaskStopped):
        pipeline.score_paths([photo], [photo.path], "offline", checkpoint_cb=save_to(cp),
            cancel_check=cancel, workers=1, cache_dir=tmp_path/"cache")
    state = cp["v42_stages"][photo.path]
    saved = copy.deepcopy(state["dimension_round"]["dimensions"])
    assert state["auto_retry"]["observe:D4"]["attempts"] == 1
    assert state["auto_retry"]["observe:D4"]["retry_at"] > time.time()
    disk = json.loads((tmp_path/"cache"/(state["cache_key"]+".json")).read_text())
    assert disk["auto_retry"] == state["auto_retry"]
    job = app.JobState(job_id="offline", folder=str(tmp_path), dry_run=True)
    assert app._restore_scoring_progress(job, cp) and job.scoring_progress["retrying"] == 1
    assert job.ai_done == 0
    # 模拟退出期间退避时间已经到期，保留真实调度时钟。
    future = time.time()+130
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(time=lambda: future, monotonic=time.monotonic))
    def continued(info, model, stage, profile=None, **kw):
        calls.append((stage, kw.get("dimension"), kw.get("output_attempt")))
        return offline_request(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", continued)
    result = pipeline.score_paths([photo], [photo.path], "offline", checkpoint=cp,
        checkpoint_cb=save_to(cp), workers=1, cache_dir=tmp_path/"cache")[photo.path]
    assert calls == [("observe", "D4", 1)] + [("observe", d, 0) for d in contract.DIMENSIONS]
    assert result["total_score"] == 60 and not cp["v42_stages"][photo.path]["auto_retry"]
    first = cp["v42_stages"][photo.path]["rounds"][0]
    assert len(first["dimensions"]) == 12 and len(saved) == 11


def test_backoff_keeps_other_photos_running_and_cancel_is_responsive(photos, monkeypatch, tmp_path):
    calls, cp = [], {}
    monkeypatch.setattr(judge, "retry_delay", lambda *a, **kw: 120)
    def request(info, model, stage, profile=None, **kw):
        calls.append((info.path, kw.get("dimension")))
        if info == photos[0] and kw.get("dimension") == "D4":
            raise contract.ContractError("无效字段")
        return offline_request(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", request)
    def cancel():
        states = cp.get("v42_stages", {})
        return all(states.get(i.path, {}).get("rounds") for i in photos[1:])
    started = time.monotonic()
    with pytest.raises(TaskStopped):
        pipeline.score_paths(photos, [i.path for i in photos], "offline", workers=1, cancel_check=cancel,
            checkpoint_cb=save_to(cp), cache_dir=tmp_path/"cache")
    assert time.monotonic()-started < 5
    assert calls.count((photos[0].path, "D4")) == 1
    assert cp["v42_stages"][photos[0].path]["auto_retry"]


@pytest.mark.parametrize("kind", ["classification", "transient", "rate_limit"])
def test_classification_and_transient_errors_are_supplemented_without_pausing(photos, monkeypatch, tmp_path, kind):
    calls, cp = [], {}
    def request(info, model, stage, profile=None, **kw):
        calls.append((stage, kw.get("dimension")))
        if len(calls) == (1 if kind == "classification" else 2):
            if kind == "classification":
                raise contract.ContractError("分类 JSON 无效")
            error = judge.RateLimitError("429") if kind == "rate_limit" else judge.LLMJudgeError("网络暂时中断")
            error.transient, error.retry_after = True, .001
            raise error
        return offline_request(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", request)
    control = TaskControl("offline", on_pause=lambda _: pytest.fail("应自动补评"))
    control.rate_limit_retries = 1
    result = pipeline.score_paths(photos[:1], [photos[0].path], "offline", workers=1, control=control,
        checkpoint_cb=save_to(cp), cache_dir=tmp_path/"cache")
    assert result[photos[0].path]["total_score"] == 60
    assert len(calls) == 26 and not cp["v42_stages"][photos[0].path]["auto_retry"]


@pytest.mark.parametrize("error_cls", [judge.AuthenticationError, judge.BalanceInsufficientError])
def test_auth_and_balance_still_pause_without_repeating_successful_dimensions(photos, monkeypatch, tmp_path, error_cls):
    calls, pauses = [], []
    def request(info, model, stage, profile=None, **kw):
        calls.append((stage, kw.get("dimension")))
        if len(calls) == 10:
            raise error_cls("需要更新 API 配置")
        return offline_request(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", request)
    control = TaskControl("offline")
    def pause(reason):
        pauses.append(reason)
        assert control.paused
        control.decide("retry")
    control.on_pause = pause
    result = pipeline.score_paths(photos[:1], [photos[0].path], "offline", workers=1,
        control=control, cache_dir=tmp_path/"cache")
    assert len(pauses) == 1 and result[photos[0].path]["total_score"] == 60
    assert calls[:9] == [("classify", None)] + [("observe", d) for d in contract.DIMENSIONS[:8]]
    assert calls[9:11] == [("observe", "D9"), ("observe", "D9")]


def test_consecutive_invalid_outputs_slow_the_model_without_rewarding_invalid_responses(monkeypatch):
    monkeypatch.setattr(judge, "retry_delay", lambda *a, **kw: kw["base"])
    account, model = "isolated-test", "offline"
    assert scheduler_v2.admit(account, model, "owner", now=1)
    scope = scheduler_v2._SCOPES[(account, model)]
    error = judge.ResponseContractError("合同无效")
    for index in range(4):
        scheduler_v2.leave(account, model, error, now=2+index)
    assert scope.limit == 1 and scope.contract_failures == 4 and scope.successes == 0
    assert scope.cooldown == 9
    assert scheduler_v2._SCOPES[(account,"*")].cooldown == 0
    scheduler_v2.leave(account, model, now=10)
    assert scope.contract_failures == 0 and scope.successes == 1
