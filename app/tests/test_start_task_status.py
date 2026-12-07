"""启动幂等和恢复阶段回归；不调用照片模型或真实 API。"""
from types import SimpleNamespace
from pathlib import Path

import pytest

import app as server


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for name in ("JOBS", "SESSIONS", "INFOS_BY_JOB", "_JOB_LOGS"):
        monkeypatch.setattr(server, name, {})
    for name in ("JOB", "SESSION", "ACTIVE_JOB", "LAST_INFOS"):
        monkeypatch.setattr(server, name, None)
    monkeypatch.setattr(server, "DATA", tmp_path / "data")
    monkeypatch.setattr(server, "_work_dir_for", lambda folder: tmp_path / "work")
    monkeypatch.setattr(server, "_infos_from_state", lambda state: [])
    monkeypatch.setattr(server, "_release_idle_memory", lambda: [])


def post(path, data):
    if path == "/api/start" and server.sys.platform == "darwin" and data.get("mode", "copy") in {"copy", "move"} and data.get("folder"):
        root = Path(data["folder"]).parent / "test-archive"
        root.mkdir(exist_ok=True)
        data = {"archive_root": str(root), "archive_layout": "selected_root_v1", **data}
    return server.app.test_client().post(path, json=data, headers={"Origin": "http://localhost"})


def session(tmp_path, engine="expert", **kwargs):
    path = str(tmp_path / "photo.jpg")
    group = server.GroupState(images=[path], rating_decisions={path: {"stars": 4}})
    return server.SessionState(folder=str(tmp_path), dry_run=True, engine=engine,
                               job_id="saved", groups=[group], prescreen_enabled=False, **kwargs)


@pytest.mark.parametrize("engine,phase", [("fast", "selection"), ("expert", "selection"),
                                         ("tycoon", "ai-review")])
def test_restore_uses_actual_engine_and_preserves_decisions(tmp_path, engine, phase):
    state = session(tmp_path, engine, tycoon_ai=engine == "tycoon")
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="saved", engine=engine)
    server.JOBS[job.job_id] = job
    server._install_saved_session(job, state)
    assert job.session_phase == phase
    assert job.status == ("done(ai-review)" if engine == "tycoon" else "done")
    assert list(server.load_state(str(tmp_path)).groups[0].rating_decisions.values()) == [{"stars": 4}]
    assert server.SESSIONS[job.job_id] is state


def test_prescreen_write_and_complete_are_separate(tmp_path):
    state = session(tmp_path)
    state.prescreen_enabled = True
    job = server.JobState(folder=str(tmp_path), dry_run=True, status="done")
    server._sync_session_phase(job, state)
    assert (job.status, job.session_phase) == ("done", "prescreen")
    state.prescreen_reviewed = True
    state.groups[0].finished = True
    server._sync_session_phase(job, state)
    assert (job.status, job.session_phase) == ("done", "write")
    assert not server._job_can_delete(job)
    state.groups[0].applied = True
    server._sync_session_phase(job, state)
    assert (job.status, job.session_phase, job.label) == ("done", "complete", "任务完成")
    assert server._job_can_delete(job)


def test_confirmed_deep_results_wait_for_write_not_another_review(tmp_path):
    state = session(tmp_path, "tycoon", tycoon_ai=True)
    state.groups[0].finished, state.groups[0].review_status = True, "confirmed"
    job = server.JobState(folder=str(tmp_path), dry_run=True, status="done(ai-review)")
    server._sync_session_phase(job, state)
    assert (job.status, job.session_phase) == ("done", "write")


def test_jobs_repairs_evicted_historical_task_without_loading_it_into_memory(tmp_path):
    state = session(tmp_path)
    server._save_session_memory(state)
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id=state.job_id,
                          engine="expert", status="done(ai-review)")
    server.JOBS[job.job_id] = job
    result = server.app.test_client().get("/api/jobs").json["jobs"][0]
    assert (result["status"], result["session_phase"], result["label"]) == (
        "done", "selection", "分组完成，待选片")
    assert not result["deletable"] and server.SESSIONS == {}
    assert post("/api/delete_jobs", {"job_ids": [job.job_id]}).status_code == 409
    assert post("/api/activate", {"job_id": job.job_id}).status_code == 200
    assert server.SESSION.groups[0].rating_decisions == state.groups[0].rating_decisions


def test_cached_phase_repairs_old_status_and_registry_round_trips(tmp_path, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="old", engine="fast",
                          status="done(ai-review)", session_phase="selection", start_request_id="request-1")
    server.JOBS[job.job_id] = job
    server._repair_terminal_job(job)
    server.save_jobs_registry(force=True)
    server.JOBS.clear()
    server.load_jobs_registry()
    loaded = server.JOBS["old"]
    assert (loaded.status, loaded.session_phase, loaded.start_request_id) == ("done", "selection", "request-1")


def test_start_retry_creates_one_worker_even_when_restart_selected(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: started.append(kw)))
    data = dict(folder=str(tmp_path), engine="fast", mode="copy", selection_config={},
                history_choice="restart", start_request_id="same-request")
    first = post("/api/start", data)
    second = post("/api/start", data)
    assert first.status_code == second.status_code == 200
    assert first.json["job_id"] == second.json["job_id"] and second.json["existing"]
    assert len(started) == len(server.JOBS) == 1
    assert server.app.test_client().get("/api/jobs").json["jobs"][0]["start_request_id"] == "same-request"


@pytest.mark.parametrize("side", [256,384,512])
@pytest.mark.parametrize("experiment", ["baseline","bilingual_reason"])
def test_start_keeps_selected_api_size_in_job_and_worker(tmp_path, monkeypatch, side, experiment):
    from pic_selecter import provider_pool, llm_judge
    started = []
    monkeypatch.setattr(provider_pool, "path", lambda: tmp_path / "no-providers.json")
    monkeypatch.setattr(llm_judge, "active_config", lambda: dict(provider="custom", base_url="http://localhost", model="mock"))
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: started.append(kw)))
    response = post("/api/start", dict(folder=str(tmp_path), engine="tycoon", mode="copy", llm_model="mock",
        selection_config=dict(experiment_id=experiment), score_image_side=side,
        score_granularity="grid_2x2", history_choice="restart"))
    assert response.status_code == 200
    job = server.JOBS[response.json["job_id"]]
    assert job.score_image_side == side and job.score_granularity == "single"
    assert len(started) == 1 and started[0]["args"][21] == side


def test_history_lookup_respects_engine_and_does_not_create_worker(tmp_path, monkeypatch):
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="expert", engine="expert", status="done")
    server.JOBS[job.job_id] = job
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: None))
    data = dict(folder=str(tmp_path), engine="expert", mode="copy", selection_config={})
    response = post("/api/start", data)
    assert response.json["needs_history_choice"] and len(server.JOBS) == 1
    response = post("/api/start", {**data, "engine": "fast"})
    assert response.json["job_id"] != "expert" and len(server.JOBS) == 2


def test_clear_during_start_waits_for_reserved_worker(tmp_path, monkeypatch):
    cancellations, started = [], []
    def save(**kwargs):
        if not cancellations:
            cancellations.append(None)
            ids = list(server.JOBS)
            cancellations[0] = post("/api/delete_jobs", {"job_ids": ids, "clear_all": True})
    monkeypatch.setattr(server, "save_jobs_registry", save)
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: SimpleNamespace(
        start=lambda: started.append(server.JOBS[kw["args"][0]])))
    response = post("/api/start", {"folder": str(tmp_path), "engine": "fast", "selection_config": {}})
    assert response.status_code == 200
    assert cancellations[0].status_code == 202
    assert len(started) == 1 and started[0].worker_active and started[0].cancel_requested


def test_failed_worker_start_can_still_be_cleared(tmp_path, monkeypatch):
    def fail():
        raise RuntimeError("cannot start")
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: SimpleNamespace(start=fail))
    response = post("/api/start", {"folder": str(tmp_path), "engine": "fast", "selection_config": {}})
    assert response.status_code == 503
    job = next(iter(server.JOBS.values()))
    assert not job.worker_active and job.status == "error"
    assert post("/api/delete_jobs", {"job_ids": [job.job_id], "clear_all": True}).status_code == 200
    assert not server.JOBS


@pytest.mark.parametrize("bad_id", [True, [], "x" * 101])
def test_invalid_request_id_does_not_create_task(tmp_path, bad_id):
    assert post("/api/start", {"folder": str(tmp_path), "start_request_id": bad_id}).status_code == 400
    assert not server.JOBS
