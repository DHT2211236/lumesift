"""任务清理和交互式 API 恢复；所有请求均使用本地替身。"""
import json
import functools
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from PIL import Image

import app as server
from pic_selecter import llm_judge as judge, llm_runtime as runtime, tycoon_pipeline as pipeline


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "run_tycoon_pipeline", functools.partial(pipeline.run_tycoon_pipeline, scoring_version="legacy"))
    for name in ("JOBS", "SESSIONS", "INFOS_BY_JOB", "_JOB_LOGS"):
        monkeypatch.setattr(server, name, {})
    for name in ("JOB", "SESSION", "ACTIVE_JOB", "LAST_INFOS"):
        monkeypatch.setattr(server, name, None)
    monkeypatch.setattr(server, "_task_list_undo", None)
    monkeypatch.setenv("PIC_SELECTER_CONCURRENCY_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("PIC_SELECTER_REQUEST_LOG", str(tmp_path / "requests.jsonl"))
    monkeypatch.setenv("ARK_MAX_WORKERS", "2")
    monkeypatch.setattr(runtime, "_LIMITERS", {})
    monkeypatch.setattr(server, "_jobs_registry_path", lambda: tmp_path / "registry.json")
    monkeypatch.setattr(judge, "_client", lambda: pytest.fail("必须使用离线替身"))


def post(path, payload):
    return server.app.test_client().post(path, json=payload, headers={"Origin": "http://localhost"})


def make_job(tmp_path, id="old", **kwargs):
    job = server.JobState(job_id=id, folder=str(tmp_path), dry_run=True, status="done", **kwargs)
    server.JOBS[id] = job
    return job


def test_delete_persists_clears_memory_and_preserves_files(tmp_path, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    old = make_job(tmp_path, rate_limit_retries=25)
    live = make_job(tmp_path, "live")
    live.status = "paused"
    server.ACTIVE_JOB, server.JOB = old.job_id, old
    server.SESSION = server.SESSIONS[old.job_id] = server.SessionState(
        folder=str(tmp_path), dry_run=True, job_id=old.job_id, prescreen_enabled=False)
    server.LAST_INFOS = server.INFOS_BY_JOB[old.job_id] = [object()]
    for name in ("original.jpg", "result.jpg", ".pic_selecter_autosave.json"):
        (tmp_path / name).write_bytes(b"keep-original-bytes")
    server.save_jobs_registry(force=True)
    response = post("/api/delete_jobs", {"job_ids": [old.job_id]})
    assert response.status_code == 200
    assert response.json["active_deleted"] is True
    assert server.ACTIVE_JOB is server.JOB is server.SESSION is server.LAST_INFOS is None
    assert old.job_id not in server.SESSIONS and old.job_id not in server.INFOS_BY_JOB
    assert [j["job_id"] for j in json.loads((tmp_path / "registry.json").read_text())["jobs"]] == ["live"]
    server.JOBS.clear()
    server.load_jobs_registry()
    assert set(server.JOBS) == {"live"}
    for name in ("original.jpg", "result.jpg", ".pic_selecter_autosave.json"):
        assert (tmp_path / name).read_bytes() == b"keep-original-bytes"


def test_restore_cleared_task_records_without_restarting(tmp_path, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    prior = make_job(tmp_path, "queued", project_id="p", part_index=1, part_count=1)
    prior.status = "queued"
    source = tmp_path / "original.jpg"
    source.write_bytes(b"original")
    result = post("/api/delete_jobs", {"job_ids": ["queued"], "clear_all": True, "reversible": True})
    assert result.status_code == 200
    token = result.json["undo_token"]
    assert not server.JOBS
    assert post("/api/restore_task_list", {"undo_token": "wrong"}).status_code == 410
    restored = post("/api/restore_task_list", {"undo_token": token})
    assert restored.json["restored"] == ["queued"]
    assert server.JOBS["queued"].status == "cancelled"
    assert not server.JOBS["queued"].worker_active
    assert source.read_bytes() == b"original"
    assert json.loads((tmp_path / "registry.json").read_text())["jobs"][0]["job_id"] == "queued"
    assert post("/api/restore_task_list", {"undo_token": token}).status_code == 410


def test_restore_task_list_persistence_failure_rolls_back(tmp_path, monkeypatch):
    make_job(tmp_path, "old", mode="copy")
    token = post("/api/delete_jobs", {"job_ids": ["old"], "reversible": True}).json["undo_token"]
    original = server.save_jobs_registry

    def disk_full(**options):
        raise OSError("disk full")

    monkeypatch.setattr(server, "save_jobs_registry", disk_full)
    assert post("/api/restore_task_list", {"undo_token": token}).status_code == 500
    assert not server.JOBS
    monkeypatch.setattr(server, "save_jobs_registry", original)
    assert post("/api/restore_task_list", {"undo_token": token}).status_code == 200


@pytest.mark.parametrize("status", ["grouping", "pending", "paused", "done(ai-review)", "done(prescreen)"])
def test_protected_job_makes_batch_delete_atomic(tmp_path, status):
    old = make_job(tmp_path)
    protected = make_job(tmp_path, "protected")
    protected.status = status
    assert post("/api/delete_jobs", {"job_ids": [old.job_id, protected.job_id]}).status_code == 409
    assert set(server.JOBS) == {"old", "protected"}


def test_worker_and_rerate_protected_and_invalid_ids(tmp_path):
    job = make_job(tmp_path)
    job.worker_active = True
    assert post("/api/delete_jobs", {"job_ids": ["old"]}).status_code == 409
    job.worker_active = False
    job.review_rerate = {"status": "running"}
    assert post("/api/delete_jobs", {"job_ids": ["old"]}).status_code == 409
    for payload in ({}, {"job_ids": []}, {"job_ids": [3]}, ["bad"]):
        assert post("/api/delete_jobs", payload).status_code == 400
    assert post("/api/delete_jobs", {"job_ids": ["missing"]}).status_code == 404


def test_delete_write_failure_rolls_back(tmp_path, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    job = make_job(tmp_path)
    server.JOB, server.ACTIVE_JOB = job, job.job_id
    monkeypatch.setattr(server, "_atomic_json_write", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    assert post("/api/delete_jobs", {"job_ids": ["old"]}).status_code == 500
    assert server.JOBS["old"] is server.JOB is job


def test_clear_all_includes_review_write_and_restores_empty_registry(tmp_path, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    ids = []
    for index, phase in enumerate(("prescreen", "selection", "ai-review", "write", "complete")):
        job = make_job(tmp_path, str(index), session_phase=phase)
        ids.append(job.job_id)
        server.SESSIONS[job.job_id] = object()
        server.INFOS_BY_JOB[job.job_id] = [object()]
    server.JOB, server.ACTIVE_JOB = job, job.job_id
    server.SESSION = server.LAST_INFOS = object()
    original = tmp_path / "rated-photo.xmp"
    original.write_bytes(b"Rating=3; keep unchanged")
    response = post("/api/delete_jobs", {"job_ids": ids, "clear_all": True})
    assert response.status_code == 200 and response.json["active_deleted"]
    assert set(response.json["deleted"]) == set(ids)
    assert not server.JOBS and not server.SESSIONS and not server.INFOS_BY_JOB
    assert server.JOB is server.SESSION is server.ACTIVE_JOB is server.LAST_INFOS is None
    server.load_jobs_registry()
    assert not server.JOBS
    assert original.read_bytes() == b"Rating=3; keep unchanged"


@pytest.mark.parametrize("rerate", [False, True])
def test_clear_all_waits_for_worker_and_cancels_paused_rerate(tmp_path, rerate):
    old = make_job(tmp_path, "old")
    job = make_job(tmp_path, "worker")
    job.status = "done" if rerate else "grouping"
    job.worker_active = True
    job.request_control = runtime.TaskControl("test")
    if rerate:
        job.review_rerate = {"status": "paused"}
    payload = {"job_ids": ["old", "worker"], "clear_all": True}
    response = post("/api/delete_jobs", payload)
    assert response.status_code == 202
    assert response.json["pending"] == ["worker"] and not response.json["deleted"]
    assert set(server.JOBS) == {"old", "worker"}
    assert job.cancel_requested and job.request_control.stopped
    if rerate:
        assert job.review_rerate["cancel_requested"]
    # 后台退出前，重复请求也不能提前移除。
    assert post("/api/delete_jobs", payload).status_code == 202
    job.worker_active = False
    assert post("/api/delete_jobs", payload).status_code == 200
    assert not server.JOBS


def test_clear_all_removes_inactive_paused_tasks_and_keeps_new_jobs(tmp_path):
    job = make_job(tmp_path, "paused")
    job.status = "paused"
    job.review_rerate = {"status": "pending"}
    make_job(tmp_path, "new-after-confirmation")
    response = post("/api/delete_jobs", {"job_ids": ["paused"], "clear_all": True})
    assert response.status_code == 200
    assert set(server.JOBS) == {"new-after-confirmation"}


def test_clear_all_save_failure_preserves_pending_selection(tmp_path, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    job = make_job(tmp_path, session_phase="selection")
    server.SESSIONS["old"] = state = object()
    monkeypatch.setattr(server, "_atomic_json_write", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    assert post("/api/delete_jobs", {"job_ids": ["old"], "clear_all": True}).status_code == 500
    assert server.JOBS["old"] is job and server.SESSIONS["old"] is state


def test_clear_all_validates_entire_snapshot_before_stopping(tmp_path):
    job = make_job(tmp_path)
    job.status, job.worker_active = "grouping", True
    for payload in ({"job_ids": ["old"], "clear_all": "true"},
                    {"job_ids": ["old", "missing"], "clear_all": True}):
        assert post("/api/delete_jobs", payload).status_code in {400, 404}
        assert not job.cancel_requested and job.status == "grouping"


def test_resume_applies_model_and_retries_and_persists(tmp_path, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    job = make_job(tmp_path, llm_model="old-model")
    job.status = "error"
    calls = []
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: calls.append(kw)))
    monkeypatch.setattr(server, "load_state", lambda folder, job_id="": None)
    photo = tmp_path / "a.jpg"
    photo.write_bytes(b"photo")
    job.input_manifest = [server._input_record(str(photo))]
    response = post("/api/resume", {"job_id": "old", "model": "chosen", "rate_limit_retries": 25})
    assert response.status_code == 200
    new = server.JOBS[response.json["job_id"]]
    assert new.llm_model == "chosen" and new.rate_limit_retries == 25
    assert calls[0]["args"][12] == "chosen" and calls[0]["args"][4] is False
    saved = json.loads((tmp_path / "registry.json").read_text())["jobs"]
    assert next(j for j in saved if j["job_id"] == new.job_id)["rate_limit_retries"] == 25
    job.status, job.worker_active = "cancelled", False
    for retries in (-1, 7, True, "25"):
        assert post("/api/resume", {"job_id": "old", "rate_limit_retries": retries}).status_code == 400


@pytest.mark.parametrize("kind", [judge.AuthenticationError, judge.BalanceInsufficientError])
def test_interactive_error_waits_for_explicit_decision(kind):
    event = threading.Event()
    calls = []
    control = runtime.TaskControl("free", on_pause=lambda reason: event.set())
    def request(model):
        calls.append(model)
        if model == "free":
            raise kind("API failed")
        return model
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(control.invoke, request)
        try:
            assert event.wait(2)
            assert not future.done() and calls == ["free"] and not control.stopped
            control.decide("model", "chosen", 10)
            assert future.result(2) == "chosen"
            assert control.rate_limit_retries == 10
        finally:
            control.cancel()


def test_parallel_auth_pauses_without_repeating_successes(monkeypatch):
    monkeypatch.setenv("ARK_MAX_WORKERS", "1")
    calls = []
    control = runtime.TaskControl("free")
    control.on_pause = lambda error: control.decide("model", "chosen", 25)
    def work(index):
        def request(model):
            calls.append((index, model))
            if index == 1 and model == "free":
                raise judge.BalanceInsufficientError("API 余额不足")
            return index
        return control.invoke(request)
    results = list(pipeline._parallel_calls(work, [(0,), (1,), (2,)], control, workers=1))
    assert sorted(value for _, value in results) == [0, 1, 2]
    assert calls == [(0, "free"), (1, "free"), (1, "chosen"), (2, "chosen")]


def test_repeated_error_can_pause_again_until_user_stops():
    pauses = []
    control = runtime.TaskControl("free")
    def pause(error):
        pauses.append(error)
        control.decide("stop" if len(pauses) == 3 else "retry")
    control.on_pause = pause
    with pytest.raises(runtime.TaskStopped):
        list(pipeline._parallel_calls(lambda index: (_ for _ in ()).throw(judge.AuthenticationError("invalid key")), [(0,)], control, workers=1))
    assert len(pauses) == 3


@pytest.mark.parametrize("kind", [judge.AuthenticationError, judge.BalanceInsufficientError])
def test_probe_error_returns_to_decision_and_retries_failed_items(tmp_path, monkeypatch, kind):
    infos = []
    for index in range(2):
        path = tmp_path / (str(index) + ".jpg")
        Image.new("RGB", (32, 24), "blue").save(path)
        infos.append(SimpleNamespace(path=str(path), companions=[], timestamp=index, mtime=index))
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": [], "singles": [i.path for i in infos]})
    calls, pauses = [], []
    control = runtime.TaskControl("free")
    def pause(error):
        pauses.append(error)
        control.decide("model", "chosen", 10)
    control.on_pause = pause
    def score(image, model, **kwargs):
        calls.append(model)
        if model == "free":
            raise kind("API test")
        return {"score_status": "scored", "total_score": 70, "stars": 2, "verdict": "pass", "review_required": False}
    monkeypatch.setattr(judge, "score_image", score)
    result = pipeline.run_tycoon_pipeline(infos, "free", control=control, cache_dir=tmp_path / "cache")
    assert len(pauses) == 1
    assert calls.count("chosen") == 2
    assert all(score["score_status"] == "scored" for group in result for score in group["scores"].values())


def test_continuous_retry_has_backoff_no_popup_and_no_auto_model_change(monkeypatch):
    pauses, calls, delays = [], [], []
    control = runtime.TaskControl("chosen", on_pause=pauses.append)
    control.rate_limit_retries = 0
    monkeypatch.setattr(judge, "retry_wait", lambda seconds, ctl=None: delays.append(seconds))
    def request(model):
        calls.append(model)
        if len(calls) < 31:
            error = judge.LLMJudgeError("API timeout")
            error.transient = True
            raise error
        return "success"
    assert control.invoke(request) == "success"
    assert calls == ["chosen"] * 31
    assert len(delays) == 30 and all(0 < delay <= judge.MAX_RETRY_DELAY for delay in delays)
    assert pauses == [] and not control.paused


@pytest.mark.parametrize("kind", [judge.AuthenticationError, judge.BalanceInsufficientError])
def test_continuous_mode_still_pauses_on_auth_or_balance(monkeypatch, kind):
    pauses = []
    control = runtime.TaskControl("chosen", on_pause=lambda error: (pauses.append(error), control.decide("stop")))
    control.rate_limit_retries = 0
    monkeypatch.setattr(judge, "retry_wait", lambda *args: pytest.fail("认证异常应等待用户选择"))
    with pytest.raises(runtime.TaskStopped):
        list(pipeline._parallel_calls(lambda index: control.invoke(lambda model: (_ for _ in ()).throw(kind("no token"))), [(0,)], control, workers=1))
    assert len(pauses) == 1


def test_missing_api_key_is_authentication_error(monkeypatch):
    monkeypatch.delenv("ARK_API_KEY", raising=False)
    with pytest.raises(judge.AuthenticationError, match="token"):
        judge._api_key()


def test_continuous_parallel_retry_preserves_successes(monkeypatch):
    monkeypatch.setenv("ARK_MAX_WORKERS", "1")
    delays, calls = [], {}
    control = runtime.TaskControl("chosen", on_pause=lambda error: pytest.fail("普通API错误应自动重试"))
    control.rate_limit_retries = 0
    monkeypatch.setattr(judge, "retry_wait", lambda seconds, ctl=None: delays.append(seconds))
    def work(index):
        calls[index] = calls.get(index, 0) + 1
        if index == 1 and calls[index] <= 30:
            raise judge.RateLimitError("429")
        return index
    assert sorted(value for _, value in pipeline._parallel_calls(work, [(0,), (1,), (2,)], control, workers=1)) == [0, 1, 2]
    assert calls == {0: 1, 1: 31, 2: 1}
    assert len(delays) == 30


def test_continuous_retry_can_be_cancelled_during_backoff(monkeypatch):
    waiting = threading.Event()
    control = runtime.TaskControl("chosen", on_pause=lambda error: pytest.fail("普通错误应保持自动重试"))
    control.rate_limit_retries = 0
    original_wait = judge.retry_wait
    def wait(seconds, ctl=None):
        waiting.set()
        original_wait(30, ctl)
    monkeypatch.setattr(judge, "retry_wait", wait)
    with ThreadPoolExecutor(1) as pool:
        error = judge.LLMJudgeError("timeout"); error.transient = True
        future = pool.submit(control.invoke, lambda model: (_ for _ in ()).throw(error))
        try:
            assert waiting.wait(2)
            control.cancel()
            with pytest.raises(runtime.TaskStopped):
                future.result(2)
        finally:
            control.cancel()


def test_continuous_resume_option_survives_registry_reload(tmp_path, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    job = make_job(tmp_path, llm_model="chosen")
    job.status = "error"
    photo = tmp_path / "a.jpg"
    photo.write_bytes(b"photo")
    job.input_manifest = [server._input_record(str(photo))]
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(server, "load_state", lambda folder, job_id="": None)
    response = post("/api/resume", {"job_id": "old", "rate_limit_retries": 0})
    assert response.status_code == 200
    id = response.json["job_id"]
    assert server.JOBS[id].rate_limit_retries == 0
    server.JOBS.clear()
    server.load_jobs_registry()
    assert server.JOBS[id].rate_limit_retries == 0


def test_decision_continuous_option_validates_before_mutation(tmp_path):
    job = make_job(tmp_path, llm_model="chosen")
    job.status = "paused"
    job.request_control = runtime.TaskControl("chosen", on_pause=lambda reason: None)
    job.request_control.paused = True
    bad = post("/api/job_decision", {"job_id":"old", "action":"model", "model":"", "rate_limit_retries":0})
    assert bad.status_code == 400
    assert job.request_control.rate_limit_retries == 5
    good = post("/api/job_decision", {"job_id":"old", "action":"retry", "rate_limit_retries":0})
    assert good.status_code == 200
    assert job.rate_limit_retries == 0 and job.request_control.rate_limit_retries == 0
