import pytest

import app
from test_cache_supplement import isolated, HEADERS


@pytest.fixture(autouse=True)
def reset_switch(monkeypatch):
    monkeypatch.setattr(app, "_DATA_SWITCH_TOKEN", "")
    monkeypatch.setattr(app, "_DATA_SWITCH_UNTIL", 0)
    monkeypatch.setattr(app, "_PART_GROUPINGS", {})


def test_switch_fences_new_writes_until_matching_release(isolated):
    response = isolated.client.post("/api/data_directory/prepare", json={}, headers=HEADERS)
    assert response.status_code == 200
    token = response.json["token"]
    assert isolated.client.post("/api/preferences", json={}, headers=HEADERS).status_code == 409
    assert isolated.client.get("/api/version").status_code == 200
    assert isolated.client.post("/api/data_directory/release", json={"token": "wrong"}, headers=HEADERS).status_code == 409
    assert isolated.client.post("/api/data_directory/release", json={"token": token}, headers=HEADERS).status_code == 200
    assert isolated.client.post("/api/preferences", json={}, headers=HEADERS).status_code == 200


def test_queued_parts_are_saved_held_and_can_be_resumed_later(isolated, monkeypatch):
    job = app.JobState(folder="/qa", dry_run=True, job_id="part", project_id="project", status="queued")
    app.JOBS[job.job_id] = job
    calls = []
    monkeypatch.setattr(app, "save_jobs_registry", lambda **kwargs: calls.append(kwargs))
    response = isolated.client.post("/api/data_directory/prepare", json={}, headers=HEADERS)
    assert response.status_code == 200
    assert job.part_hold and job.cancel_requested and job.status == "part-paused"
    assert calls == [{"force": True, "strict": True}]


def test_save_failure_releases_fence_and_keeps_original_runtime(isolated, monkeypatch):
    def fail(**kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(app, "save_jobs_registry", fail)
    response = isolated.client.post("/api/data_directory/prepare", json={}, headers=HEADERS)
    assert response.status_code == 409 and "保存" in response.json["error"]
    assert not app._DATA_SWITCH_TOKEN
    assert isolated.client.post("/api/preferences", json={}, headers=HEADERS).status_code == 200


def test_export_and_review_are_not_interrupted_for_directory_switch(isolated):
    app._GROUPING["status"] = "running"
    assert isolated.client.post("/api/data_directory/prepare", json={}, headers=HEADERS).status_code == 409
    assert not app._DATA_SWITCH_TOKEN


def test_active_worker_must_finish_checkpoint_before_switch(isolated, monkeypatch):
    job = app.JobState(folder="/qa", dry_run=True, job_id="running", status="grouping", worker_active=True)
    app.JOBS[job.job_id] = job
    def checkpoint(_):
        assert job.cancel_requested
        job.worker_active, job.status = False, "cancelled"
    monkeypatch.setattr(app.time, "sleep", checkpoint)
    response = isolated.client.post("/api/data_directory/prepare", json={}, headers=HEADERS)
    assert response.status_code == 200
    assert not job.worker_active and job.cancel_requested


def test_unfinished_checkpoint_does_not_switch_or_leave_writes_locked(isolated, monkeypatch):
    job = app.JobState(folder="/qa", dry_run=True, job_id="stuck", status="grouping", worker_active=True)
    app.JOBS[job.job_id] = job
    clock = iter([0, 0, 0, 0, 30, 60, 90, 120])
    monkeypatch.setattr(app.time, "monotonic", lambda: next(clock, 1000))
    monkeypatch.setattr(app.time, "sleep", lambda _: None)
    response = isolated.client.post("/api/data_directory/prepare", json={}, headers=HEADERS)
    assert response.status_code == 409 and not app._DATA_SWITCH_TOKEN
    assert job.worker_active


@pytest.mark.parametrize("source", ["session", "registry"])
def test_serialization_type_error_releases_fence_and_allows_immediate_retry(isolated, monkeypatch, source):
    job = app.JobState(folder=str(isolated.base), dry_run=True, job_id="serialize", status="queued")
    app.JOBS[job.job_id] = job
    state = app.SessionState(folder=job.folder, dry_run=True, job_id=job.job_id, groups=[])
    app.SESSIONS[job.job_id] = state
    path = app._session_memory_path(state.folder, state.job_id)
    app._atomic_json_write(path, {"previous": "preserved"})
    previous = path.read_bytes()
    if source == "session":
        state.photo_items = [{"unsupported": object()}]
    else:
        monkeypatch.setenv("PIC_SELECTER_NO_REGISTRY", "0")
        job.input_manifest = [{"unsupported": object()}]
    response = isolated.client.post("/api/data_directory/prepare", json={}, headers=HEADERS)
    assert response.status_code == 409 and "保存" in response.json["error"]
    assert (app._DATA_SWITCH_TOKEN, app._DATA_SWITCH_UNTIL) == ("", 0)
    assert app._CACHE_MUTATIONS == 0 and app.DATA == isolated.data
    assert not job.worker_active and job.status == "cancelled"
    if source == "session":
        assert path.read_bytes() == previous
    assert not list(path.parent.glob("*.tmp"))
    state.photo_items = []
    job.input_manifest = []
    response = isolated.client.post("/api/data_directory/prepare", json={}, headers=HEADERS)
    assert response.status_code == 200
    assert isolated.client.post("/api/data_directory/release", json={"token": response.json["token"]}, headers=HEADERS).status_code == 200
    assert isolated.client.post("/api/preferences", json={}, headers=HEADERS).status_code == 200


def test_unexpected_prepare_exception_also_releases_fence(isolated, monkeypatch):
    def fail(**kwargs):
        raise RuntimeError("mock unexpected persistence failure")
    monkeypatch.setattr(app, "save_jobs_registry", fail)
    with monkeypatch.context() as patch:
        patch.setitem(app.app.config, "PROPAGATE_EXCEPTIONS", True)
        with pytest.raises(RuntimeError):
            isolated.client.post("/api/data_directory/prepare", json={}, headers=HEADERS)
    assert (app._DATA_SWITCH_TOKEN, app._DATA_SWITCH_UNTIL) == ("", 0)
    assert app._CACHE_MUTATIONS == 0
