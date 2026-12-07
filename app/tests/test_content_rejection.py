"""审核拒绝与部分继续；仅使用内存响应和临时照片。"""
import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from PIL import Image

import app
from pic_selecter import llm_judge as judge, llm_runtime as runtime, tycoon_pipeline as tycoon
from pic_selecter import scoring_pipeline_v42 as scoring, scheduler_v2
from test_dimension_scoring import offline_request


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(judge, "_client", lambda: pytest.fail("禁止调用真实模型"))
    monkeypatch.setattr(scoring, "DATA", tmp_path / "data")
    monkeypatch.setattr(app, "JOBS", {})
    monkeypatch.setattr(app, "JOB", None)
    monkeypatch.setattr(app, "SESSION", None)
    monkeypatch.setattr(app, "ACTIVE_JOB", None)
    monkeypatch.setattr(app, "save_state", lambda state: None)
    monkeypatch.setattr(app, "save_jobs_registry", lambda **kw: None)
    monkeypatch.setattr(runtime, "_LIMITERS", {})
    monkeypatch.setenv("ARK_MAX_WORKERS", "2")


def saver(checkpoint):
    return lambda key, value: checkpoint.update({key: copy.deepcopy(value)})


def continuation(checkpoint=None):
    pauses = []
    control = runtime.TaskControl("offline")
    def paused(reason):
        pauses.append(reason)
        assert control.error_kind == "content_rejected"
        control.decide("continue_remaining")
    control.on_pause = paused
    control.restore_content_policy(checkpoint, saver(checkpoint) if checkpoint is not None else None)
    return control, pauses


@pytest.mark.parametrize("body,message,status", [
    ({"error": {"code": "1301"}}, "rejected", 400),
    ({"contentFilter": [{"error": {"code": "1301"}}]}, "rejected", 400),
    ({"error": {"code": "content_policy_violation"}}, "rejected", 403),
    (None, "Error code: 400 - {'error': {'code': '1301'}}", 400),
])
def test_transport_distinguishes_content_refusal_from_auth_and_throttling(monkeypatch, body, message, status):
    error = RuntimeError(message)
    error.body, error.status_code = body, status
    monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: (_ for _ in ()).throw(error))
    control = runtime.TaskControl("offline")
    with runtime.worker_scope(control), pytest.raises(judge.ContentRejectedError) as caught:
        judge._chat_once_request(None, "offline", [], defer_rate_limit=True)
    assert caught.value.transient is False
    assert not control.retry_status()
    assert not control.retries_continuously(caught.value)
    assert not judge._is_content_rejected_exc(RuntimeError("Error code: 429 - {'code':'1302'}"))


def test_success_response_with_filter_finish_reason_is_not_parsed_as_empty_json(monkeypatch):
    monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="content_filter")]))
    with pytest.raises(judge.ContentRejectedError):
        judge._chat_once_request(None, "offline", [], defer_rate_limit=True)


def test_account_requires_decision_while_content_is_automatically_isolated():
    cp = {}
    control = runtime.TaskControl("offline")
    control.restore_content_policy(cp, saver(cp))
    control.block(judge.AuthenticationError("401"), 0)
    with pytest.raises(ValueError):
        control.decide("continue_remaining")
    assert control.paused and control.skip_content_rejections and not cp
    control.decide("retry")
    control.block(judge.ContentRejectedError("1301"), control.generation)
    assert not control.paused and control.skip_content_rejections
    restored = runtime.TaskControl("offline")
    restored.restore_content_policy(cp)
    assert restored.skip_content_rejections


def test_content_isolation_does_not_require_a_modal_policy_decision():
    control = runtime.TaskControl("offline")
    control.on_content_skip = lambda: (_ for _ in ()).throw(OSError("disk full"))
    control.block(judge.ContentRejectedError("1301"), 0)
    with pytest.raises(ValueError):
        control.decide("continue_remaining")
    assert not control.paused and control.skip_content_rejections


def test_content_choices_and_pending_batches_survive_disk_checkpoint_reload(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "_work_dir_for", lambda folder: tmp_path / "state")
    photo = tmp_path / "a.jpg"
    Image.new("RGB", (8, 8)).save(photo)
    infos = [SimpleNamespace(path=str(photo), phash="invalid", companions=[])]
    config = {"engine": "tycoon", "model": "offline"}
    checkpoint = {"groups": {}, "group_rejections": {"batch:0": {"chunk_paths": [str(photo)],
        "model": "offline", "reason": "1301", "error_kind": "content_rejected"}},
        "content_policy": {"continue_remaining": True}}
    app.save_ai_checkpoint(str(tmp_path), config, infos, checkpoint, job_id="content-test", status="paused", stage="grouping")
    loaded = app.load_ai_checkpoint(str(tmp_path), config, infos, job_id="content-test")
    assert loaded == checkpoint
    restored = runtime.TaskControl("offline")
    restored.restore_content_policy(loaded)
    assert restored.skip_content_rejections
    assert app._valid_ai_checkpoint({"schema": app.AUTOSAVE_SCHEMA, "kind": "tycoon_ai_checkpoint",
        "checkpoint": {"content_policy": None}}) is False


def test_parallel_content_refusals_never_prompt_and_do_not_repeat_successes():
    control, pauses = continuation()
    control.rate_limit_retries = 0
    calls = []
    def work(index):
        calls.append(index)
        if index in {1, 3}:
            raise judge.ContentRejectedError("1301")
        return index
    results = dict(tycoon._parallel_calls(work, [(i,) for i in range(5)], control, workers=1))
    assert calls == list(range(5)) and len(pauses) == 0
    assert [results[(i,)] for i in (0, 2, 4)] == [0, 2, 4]
    assert all(isinstance(results[(i,)], judge.ContentRejectedError) for i in (1, 3))


def test_cancel_during_background_retry_wakes_waiter():
    event = threading.Event()
    control = runtime.TaskControl("offline", on_pause=lambda reason: pytest.fail("普通错误不弹窗"))
    def failing(index):
        event.set()
        raise judge.RateLimitError("429")
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(lambda: list(tycoon._parallel_calls(
            failing, [(1,)], control)))
        try:
            assert event.wait(2)
            control.cancel()
            with pytest.raises(runtime.TaskStopped):
                future.result(2)
        finally:
            control.cancel()


def test_128_successful_batches_resume_and_only_two_refused_batches_retried_on_model_change(monkeypatch):
    infos = [SimpleNamespace(path=f"/{i}.jpg", timestamp=i, mtime=i, phash="invalid") for i in range(912)]
    paths = [i.path for i in infos]
    cp = {"groups": {str(bi): {"chunk_paths": paths[bi*7:bi*7+9],
        "result": {"groups": [], "singles": paths[bi*7:bi*7+9]}} for bi in range(128)}}
    control, pauses = continuation(cp)
    calls = []
    monkeypatch.setattr(tycoon, "_load", lambda *a: Image.new("RGB", (8, 8)))
    def group(batch, model, **kw):
        chunk = [x["id"] for x in batch]
        calls.append((model, chunk))
        if model == "offline":
            raise judge.ContentRejectedError("1301")
        return {"groups": [], "singles": chunk}
    monkeypatch.setattr(judge, "group_batch", group)
    result = tycoon.group_all(infos, "offline", control=control, checkpoint=cp, checkpoint_cb=saver(cp))
    assert len(calls) == 2 and len(pauses) == 0 and len(cp["groups"]) == 128
    assert result["pending"] == paths[896:]
    assert result["singles"] == paths[:896]
    assert cp["group_rejections"]["batch:128"]["chunk_paths"] == paths[896:905]
    restored = runtime.TaskControl("offline", on_pause=lambda r: pytest.fail("不应反复弹窗"))
    assert tycoon.group_all(infos, "offline", control=restored, checkpoint=cp, checkpoint_cb=saver(cp)) == result
    assert len(calls) == 2
    changed = runtime.TaskControl("chosen", on_pause=lambda r: pytest.fail("新模型可用"))
    result = tycoon.group_all(infos, "chosen", control=changed, checkpoint=cp, checkpoint_cb=saver(cp))
    assert sorted(calls[2:]) == sorted([("chosen", paths[896:905]), ("chosen", paths[903:912])])
    assert result == {"multi": [], "singles": paths}
    assert len(cp["groups"]) == 130 and not cp["group_rejections"]


def test_pending_batch_does_not_break_proven_overlapping_group_or_invent_singles(monkeypatch):
    infos = [SimpleNamespace(path=f"/{i}.jpg", timestamp=i, mtime=i, phash="invalid") for i in range(16)]
    cp, calls = {}, []
    control, _ = continuation(cp)
    monkeypatch.setattr(tycoon, "_load", lambda *a: Image.new("RGB", (8, 8)))
    def group(batch, model, **kw):
        chunk = [x["id"] for x in batch]
        if chunk[0] == "/7.jpg":
            raise judge.ContentRejectedError("1301")
        return {"groups": [["/0.jpg", "/7.jpg"]], "singles": [p for p in chunk if p not in {"/0.jpg", "/7.jpg"}]}
    monkeypatch.setattr(judge, "group_batch", group)
    def score(infos, targets, multi, singles, *args, **kw):
        calls.extend(targets)
        return [{"images": [p], "best": p, "scores": {p: {"score_status": "scored", "total_score": 80, "stars": 4}}} for p in singles]
    monkeypatch.setattr(tycoon, "_score_v42_groups", score)
    rows = tycoon.run_tycoon_pipeline(infos, "offline", control=control, checkpoint=cp, checkpoint_cb=saver(cp))
    assert calls == [f"/{i}.jpg" for i in range(1, 7)]
    pending = [r for r in rows if r.get("recommendation_status") == "grouping_pending"]
    assert len(pending) == 10 and all(r["best"] is None for r in pending)
    assert len({p for row in rows for p in row["images"]}) == 16
    assert cp["groups"]["0"]["result"]["groups"] == [["/0.jpg", "/7.jpg"]]
    assert all(sc["total_score"] is None and sc["stars"] is None for row in pending for sc in row["scores"].values())


def test_cross_window_review_rejection_continues_without_fabricating_confirmed_groups(monkeypatch):
    infos = [SimpleNamespace(path=f"/{i}.jpg", timestamp=i, mtime=i, phash="0") for i in range(2)]
    cp, calls = {}, []
    control, pauses = continuation(cp)
    monkeypatch.setattr(tycoon, "_load", lambda *a: Image.new("RGB", (8, 8)))
    def group(batch, model, **kw):
        calls.append(model)
        if len(calls) == 2:
            raise judge.ContentRejectedError("1301")
        return {"groups": [], "singles": [x["id"] for x in batch]}
    monkeypatch.setattr(judge, "group_batch", group)
    result = tycoon.group_all(infos, "offline", control=control, checkpoint=cp, checkpoint_cb=saver(cp))
    assert result == {"multi": [], "singles": [], "pending": ["/0.jpg", "/1.jpg"]}
    assert len(pauses) == 0 and len(calls) == 2


def test_scoring_refusal_stops_remaining_dimensions_preserves_progress_and_other_photos(monkeypatch, tmp_path):
    infos = []
    for i in range(2):
        path = tmp_path / f"{i}.jpg"
        Image.new("RGB", (20, 20), "red").save(path)
        infos.append(SimpleNamespace(path=str(path), companions=[]))
    cp, calls = {}, []
    control, pauses = continuation(cp)
    def request(info, model, stage, profile=None, **kw):
        calls.append((info.path, model, stage, kw.get("dimension")))
        if info == infos[0] and model == "offline" and kw.get("dimension") == "D3":
            raise judge.ContentRejectedError("1301")
        return offline_request(info, model, stage, profile, **kw)
    monkeypatch.setattr(scoring, "request", request)
    args = dict(checkpoint=cp, checkpoint_cb=saver(cp), cache_dir=tmp_path / "cache", workers=1)
    records = scoring.score_paths(infos, [i.path for i in infos], "offline", control=control, **args)
    blocked = records[infos[0].path]
    assert blocked["total_score"] is None and blocked["stars"] is None and blocked["error_kind"] == "content_rejected"
    assert len(pauses) == 0
    assert [c[3] for c in calls if c[0] == infos[0].path and c[2] == "observe"] == ["D1", "D2", "D3"]
    assert len(cp["v42_stages"][infos[0].path]["dimension_round"]["dimensions"]) == 2
    assert records[infos[1].path]["score_status"] == "scored"
    calls.clear()
    restored = runtime.TaskControl("offline", on_pause=lambda r: pytest.fail("恢复不再请求拒绝项"))
    scoring.score_paths(infos, [i.path for i in infos], "offline", control=restored, **args)
    assert not calls
    changed = runtime.TaskControl("chosen", on_pause=lambda r: pytest.fail("新模型可用"))
    scoring.score_paths(infos, [i.path for i in infos], "chosen", control=changed, **args)
    assert calls and all(c[0] == infos[0].path and c[1] == "chosen" for c in calls)


def test_scheduler_still_pauses_for_auth_after_continuing_content_errors():
    calls, pauses, results = [], [], {}
    control = runtime.TaskControl("offline")
    def pause(reason):
        pauses.append(control.error_kind)
        control.decide("continue_remaining" if control.error_kind == "content_rejected" else "model", "chosen")
    control.on_pause = pause
    def work(item):
        calls.append((item, control.model))
        if item == 0:
            raise judge.ContentRejectedError("1301")
        if control.model == "offline":
            raise judge.AuthenticationError("401")
        return item
    scheduler_v2.run([0, 1, 2], work, lambda item, value: results.update({item: value}),
                     model="offline", control=control, workers=1)
    assert pauses == ["api_authentication"]
    assert calls.count((0, "offline")) == 1
    assert isinstance(results[0], judge.ContentRejectedError) and results[1] == 1 and results[2] == 2


def test_nonmodal_refusal_and_review_serialize_pending_state_without_auto_accepting(tmp_path):
    control = runtime.TaskControl("offline", on_pause=lambda r: None)
    control.block(judge.ContentRejectedError("1301"), 0)
    job = app.JobState(job_id="test", folder=str(tmp_path), dry_run=True, status="grouping", request_control=control)
    app.JOBS["test"], app.JOB, app.ACTIVE_JOB = job, job, "test"
    client = app.app.test_client()
    assert client.get("/api/job").json["api_popup"] is False
    assert client.get("/api/jobs").json["jobs"][0]["api_popup"] is False
    response = client.post("/api/job_decision", json={"job_id": "test", "action": "continue_remaining"}, headers={"Origin": "http://localhost"})
    assert response.status_code == 409 and control.skip_content_rejections and job.status == "grouping"
    assert not client.get("/api/job").json["can_skip_content"]
    group = app.GroupState(images=[str(tmp_path / "a.jpg")], ai_picked=True, recommendation_status="grouping_pending")
    group.ai_scores[group.images[0]] = {"score_status": "failed", "total_score": None, "stars": None,
        "grouping_pending": True, "error_kind": "content_rejected"}
    assert "分组待处理" in app._ai_group_accept_problem(group)
    assert not app._can_supplement(group, group.images[0])
    app.SESSION = app.SessionState(folder=str(tmp_path), dry_run=True, mode="rate", engine="tycoon",
        tycoon_ai=True, job_id="test", groups=[group])
    review = client.get("/api/ai_review").json
    assert review["content_pending"] == 1
    assert not review["groups"][0]["can_accept_ai"]
    assert review["photo_items"][0]["score"]["grouping_pending"] is True


def test_decision_api_reports_failed_save_and_stays_paused(tmp_path, monkeypatch):
    control = runtime.TaskControl("offline", on_pause=lambda r: None)
    control.block(judge.AuthenticationError("401"), 0)
    monkeypatch.setattr(control, "decide", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    job = app.JobState(job_id="test", folder=str(tmp_path), dry_run=True, status="paused", request_control=control)
    app.JOBS["test"] = job
    response = app.app.test_client().post("/api/job_decision", json={"job_id":"test", "action":"retry"}, headers={"Origin":"http://localhost"})
    assert response.status_code == 409 and "进度保存失败" in response.json["error"]
    assert job.status == "paused" and control.paused
