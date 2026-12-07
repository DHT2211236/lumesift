"""两版共享的账户弹窗白名单回归；不连接真实服务商。"""
from collections import Counter
from types import SimpleNamespace

import pytest
from PIL import Image

import app
from pic_selecter import llm_judge as judge, llm_runtime as runtime, scheduler_v2, tycoon_pipeline as pipeline


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(judge, "_client", lambda: pytest.fail("禁止真实 API"))
    monkeypatch.setattr(judge, "retry_wait", lambda *a, **kw: None)
    monkeypatch.setattr(judge, "retry_delay", lambda *a, **kw: 0)
    monkeypatch.setenv("ARK_MAX_WORKERS", "1")
    runtime._LIMITERS.clear()


@pytest.mark.parametrize("status,message,body,expected", [
    (429, "too many requests", None, judge.RateLimitError),
    (429, "rejected", {"error":{"code":"insufficient_quota"}}, judge.BalanceInsufficientError),
    (429, "rejected", {"data":{"error":{"code":"1113"}}}, judge.BalanceInsufficientError),
    (402, "insufficient credits", None, judge.BalanceInsufficientError),
    (401, "invalid credential", None, judge.AuthenticationError),
    (403, "rejected", {"error":{"type":"permission_denied"}}, judge.AuthenticationError),
    (403, "gateway forbidden", None, judge.RequestConfigurationError),
    (400, "image input is not supported", None, judge.RequestConfigurationError),
    (400, "reasoning_effort is not supported", None, judge.RequestConfigurationError),
    (404, "model does not exist", None, judge.RequestConfigurationError),
    (422, "invalid parameter", None, judge.RequestConfigurationError),
    (503, "busy", None, judge.LLMJudgeError),
])
def test_transport_uses_explicit_account_evidence(monkeypatch, status, message, body, expected):
    error = RuntimeError(message)
    error.status_code, error.body = status, body
    monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: (_ for _ in ()).throw(error))
    control = runtime.TaskControl("offline", on_pause=lambda _: pytest.fail("工作线程不能弹窗"))
    with runtime.worker_scope(control), pytest.raises(expected) as caught:
        judge._chat_once_request(None, "offline", [], defer_rate_limit=True)
    assert not control.paused
    assert judge.request_error_kind(caught.value) in (
        {"api_balance", "api_authentication"} if expected in (judge.AuthenticationError, judge.BalanceInsufficientError)
        else {"api_configuration"} if expected is judge.RequestConfigurationError else {"retry"})


@pytest.mark.parametrize("kind", [judge.LLMJudgeError, judge.ResponseContractError, judge.RateLimitError, judge.ContentRejectedError])
def test_nonaccount_errors_cannot_pause_or_call_on_pause(kind):
    control = runtime.TaskControl("offline", on_pause=lambda _: pytest.fail("非账户问题不弹窗"))
    control.block(kind("ordinary error"), 0)
    assert not control.paused and not control.stopped


@pytest.mark.parametrize("kind", [judge.AuthenticationError, judge.BalanceInsufficientError, judge.ModelAccessError])
def test_account_errors_pause_once_and_are_the_only_popup_payloads(monkeypatch, tmp_path, kind):
    pauses = []
    control = runtime.TaskControl("offline", on_pause=pauses.append)
    control.block(kind("account error"), 0)
    control.block(kind("same error"), 0)
    job = app.JobState(job_id="policy", folder=str(tmp_path), dry_run=True, status="paused", request_control=control)
    monkeypatch.setattr(app, "JOBS", {job.job_id:job})
    monkeypatch.setattr(app, "JOB", job)
    monkeypatch.setattr(app, "ACTIVE_JOB", job.job_id)
    monkeypatch.setattr(app, "save_jobs_registry", lambda **kw:None)
    for value in (app.app.test_client().get("/api/job").json, app.app.test_client().get("/api/jobs").json["jobs"][0]):
        assert value["api_popup"] is True
        assert value["error_kind"] in {"api_balance", "api_authentication"}
    assert len(pauses) == 1
    control.cancel()


def test_more_than_25_output_errors_retry_only_the_failed_item_without_popup_or_model_change():
    calls, waits = Counter(), []
    control = runtime.TaskControl("chosen", on_pause=lambda _: pytest.fail("编号非法不能弹窗"))
    def work(index):
        calls[index] += 1
        if index == 1 and calls[index] <= 30:
            raise judge.LLMJudgeError("推荐 losers 编号非法：'9'")
        return index
    result = dict(pipeline._parallel_calls(work, [(0,), (1,), (2,)], control, workers=1))
    assert result == {(0,):0, (1,):1, (2,):2}
    assert calls == {0:1, 1:31, 2:1}
    assert control.model == "chosen" and not control.paused and not control.retry_status()


def test_refusal_is_returned_once_and_remaining_items_continue():
    control = runtime.TaskControl("offline", on_pause=lambda _: pytest.fail("审核拒绝不能弹窗"))
    calls = []
    def work(index):
        calls.append(index)
        if index == 1:
            raise judge.ContentRejectedError("1301")
        return index
    result = dict(pipeline._parallel_calls(work, [(0,), (1,), (2,)], control, workers=1))
    assert calls == [0, 1, 2]
    assert isinstance(result[(1,)], judge.ContentRejectedError) and result[(2,)] == 2
    assert not control.paused


def test_configuration_error_stops_once_without_popup_and_keeps_error_kind():
    control = runtime.TaskControl("offline", on_pause=lambda _: pytest.fail("配置错误不能弹窗"))
    calls = []
    def request(model):
        calls.append(model)
        raise judge.RequestConfigurationError("模型不支持图片")
    with pytest.raises(judge.RequestConfigurationError):
        control.invoke(request)
    assert calls == ["offline"]
    assert control.stopped and not control.paused and control.error_kind == "api_configuration"


def test_scheduler_interleaves_contract_retry_with_normal_work():
    calls, result = [], {}
    control = runtime.TaskControl("offline", on_pause=lambda _: pytest.fail("格式错误不能暂停"))
    def work(item):
        calls.append(item)
        if item == "bad" and calls.count(item) == 1:
            raise judge.ResponseContractError("JSON incomplete")
        return item
    scheduler_v2.run(["bad", "good1", "good2"], work, lambda item,value:result.update({item:value}),
                     model="offline", control=control, workers=1)
    assert calls == ["bad", "good1", "good2", "bad"] and len(result) == 3
    assert not control.paused and not control.retry_status()


def test_repeated_pick_contract_errors_shrink_grid_without_inventing_winners(monkeypatch):
    paths = [f"/photo-{i}.jpg" for i in range(9)]
    calls = []
    monkeypatch.setattr(pipeline, "_load", lambda *a:Image.new("RGB",(8,8)))
    def pick(images, model):
        ids = [row["id"] for row in images]
        calls.append(ids)
        return dict(best=ids[0], runner_up=ids[1] if len(ids)>1 else None, reason="visible relationship",
                    losers={p:"visible comparison" for p in ids[1:]}, recommendation_status="recommended" if len(ids)>1 else "single",
                    review_reasons=[])
    monkeypatch.setattr(judge, "pick_best_in_group", pick)
    monkeypatch.setattr(runtime.LOCAL, "output_attempt", 3, raising=False)
    value = pipeline._pick_for_group(paths, {p:SimpleNamespace(path=p) for p in paths}, "offline")
    assert max(map(len,calls)) == 3
    assert value["best"] in paths and set(value["losers"]) == set(paths)-{value["best"]}


def test_configuration_error_payload_is_nonmodal_and_survives_registry(monkeypatch, tmp_path):
    job = app.JobState(job_id="config", folder=str(tmp_path), dry_run=True, status="error",
                       api_error=True, api_error_kind="api_configuration", error="model not found")
    monkeypatch.setattr(app, "JOBS", {job.job_id:job})
    monkeypatch.setattr(app, "JOB", job)
    monkeypatch.setattr(app, "ACTIVE_JOB", job.job_id)
    monkeypatch.setattr(app, "save_jobs_registry", lambda **kw:None)
    for value in (app.app.test_client().get("/api/job").json, app.app.test_client().get("/api/jobs").json["jobs"][0]):
        assert value["api_popup"] is False and value["error_kind"] == "api_configuration"
    assert app._job_to_registry(job)["api_error_kind"] == "api_configuration"

@pytest.mark.parametrize("retry_option", [0, 5, 10, 25])
def test_direct_invocation_retries_output_errors_with_every_retry_option(retry_option):
    control = runtime.TaskControl("chosen", on_pause=lambda _:pytest.fail("输出错误不应弹窗"))
    control.rate_limit_retries = retry_option
    calls = []
    def request(model):
        calls.append(model)
        if len(calls) < 4:
            raise judge.ResponseContractError("missing field")
        return "valid"
    assert control.invoke(request) == "valid"
    assert calls == ["chosen"]*4 and not control.paused and not control.retry_status()


def test_permanent_configuration_error_does_not_resubmit_a_scheduler_request():
    control = runtime.TaskControl("chosen", on_pause=lambda _:pytest.fail("配置问题不应弹窗"))
    calls = []
    def work(item):
        calls.append(item)
        raise judge.RequestConfigurationError("model unavailable")
    with pytest.raises(judge.RequestConfigurationError):
        scheduler_v2.run(["bad","later"], work, lambda *a:pytest.fail("错误不能被当成结果"),
                         model="chosen", control=control, workers=1)
    assert calls == ["bad"] and control.stopped and not control.paused


@pytest.mark.parametrize("kind", ["api_balance","api_authentication"])
def test_startup_account_error_without_live_control_still_has_popup_flag(monkeypatch, tmp_path, kind):
    job = app.JobState(job_id="startup", folder=str(tmp_path), dry_run=True, status="error", api_error_kind=kind)
    monkeypatch.setattr(app, "JOB",job)
    assert app.app.test_client().get("/api/job").json["api_popup"] is True


@pytest.mark.parametrize("status,body,expected", [
    (401, None, judge.AuthenticationError),
    (429, {"error":{"code":"insufficient_quota"}}, judge.BalanceInsufficientError),
])
def test_model_catalog_preserves_account_error_types(monkeypatch, status, body, expected):
    error = RuntimeError("catalog rejected")
    error.status_code, error.body = status, body
    monkeypatch.setattr(judge,"_client",lambda:SimpleNamespace(models=SimpleNamespace(
        list=lambda:(_ for _ in ()).throw(error))))
    with pytest.raises(expected):
        judge.list_models(force=True)


