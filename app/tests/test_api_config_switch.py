"""API 切换与断点恢复；使用隔离配置和模拟目录，不发送网络请求。"""
import copy
import json
from types import SimpleNamespace

import pytest

import app as server
from pic_selecter import llm_config, llm_judge, llm_runtime


@pytest.fixture
def api_switch(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_work_dir_for", lambda folder: tmp_path / "state")
    monkeypatch.setattr(server, "_jobs_registry_path", lambda: tmp_path / "registry.json")
    for name in ("JOBS", "SESSIONS", "INFOS_BY_JOB", "_JOB_LOGS"):
        monkeypatch.setattr(server, name, {})
    for name in ("JOB", "SESSION", "ACTIVE_JOB", "LAST_INFOS"):
        monkeypatch.setattr(server, name, None)
    for name, value in {"CONFIG_DIR":tmp_path/"config", "CONFIG_FILE":tmp_path/"config/provider.json",
                        "KEYS_FILE":tmp_path/"config/keys.json", "LEGACY_KEY_FILE":tmp_path/"config/legacy"}.items():
        monkeypatch.setattr(llm_config, name, value)
    monkeypatch.setenv("PIC_SELECTER_LLM_PROVIDER", "custom")
    monkeypatch.setenv("ARK_BASE_URL", "https://new.invalid/v1")
    monkeypatch.setenv("ARK_API_KEY", "new-fake-key")
    llm_config.persist("custom", "https://new.invalid/v1", "new-fake-key", "new-model")
    monkeypatch.setattr(server, "_submitted_models", lambda config: [
        {"id":"new-model", "vision":"supported"}, {"id":"old-model", "vision":"supported"}])
    photo = tmp_path / "one.jpg"
    photo.write_bytes(b"unchanged original")
    info = SimpleNamespace(path=str(photo), phash="1234", companions=[])
    job = server.JobState(folder=str(tmp_path), job_id="switch", dry_run=True, engine="tycoon",
        status="cancelled", llm_model="old-model", llm_provider="custom",
        llm_base_url="https://old.invalid/v1", llm_api_key="old-fake-key",
        input_manifest=[server._input_record(str(photo))], ai_stage="grouping", checkpoint_completed=1)
    job.photo_items = list(job.input_manifest)
    server.JOB = server.JOBS[job.job_id] = job
    server.ACTIVE_JOB = job.job_id
    checkpoint = {"groups":{"0":{"chunk_paths":[str(photo)],
        "result":{"groups":[], "singles":[str(photo)], "source_model":"old-model"}}},
        "picks":{}, "scores":{}, "score_batches":{}}
    server.save_ai_checkpoint(job.folder, server._checkpoint_config_for_job(job), [info], checkpoint,
                              job_id=job.job_id, status="cancelled")
    monkeypatch.setattr(server, "load_state", lambda folder, job_id="": None)
    starts = []
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: starts.append(kw)))
    return job, info, checkpoint, starts


def choices(job):
    response = server.app.test_client().get("/api/resume_models",
        query_string={"job_id":job.job_id, "source":"current"})
    assert response.status_code == 200
    return response.json["sources"][0]


def resume(job, config, **extra):
    return server.app.test_client().post("/api/resume", json={
        "job_id":job.job_id, "model":config["model"], "config_source":"current",
        "config_revision":config["revision"], **extra}, headers={"Origin":"http://localhost"})


def test_switch_preserves_completed_checkpoint_and_entire_api_identity(api_switch):
    job, info, checkpoint, starts = api_switch
    before = server.job_checkpoint_path(job.folder, job.job_id).read_bytes()
    original = server._checkpoint_config_for_job(job)
    config = choices(job)
    assert config["matches_job"] is False
    response = resume(job, config)
    assert response.status_code == 200 and len(starts) == 1
    current = server.JOBS[job.job_id]
    assert (current.llm_provider, current.llm_base_url, current.llm_api_key, current.llm_model) == (
        "custom", "https://new.invalid/v1", "new-fake-key", "new-model")
    assert current.resume_source_config == original
    assert server.job_checkpoint_path(job.folder, job.job_id).read_bytes() == before
    restored = server.load_ai_checkpoint(job.folder, server._checkpoint_config_for_job(current), [info],
        job_id=job.job_id, source_config=current.resume_source_config)
    assert restored["groups"] == checkpoint["groups"]
    assert not current.restart_requested
    assert "fake-key" not in json.dumps(server._job_to_registry(current))


def test_same_endpoint_key_rotation_is_detected(api_switch):
    job, _, _, _ = api_switch
    job.llm_base_url, job.llm_model = "https://new.invalid/v1", "new-model"
    assert choices(job)["matches_job"] is False
    job.llm_api_key = "new-fake-key"
    assert choices(job)["matches_job"] is True


def test_changed_config_rejects_switch_without_touching_original(api_switch, monkeypatch):
    job, _, _, starts = api_switch
    config = choices(job)
    monkeypatch.setenv("ARK_API_KEY", "rotated-fake-key")
    response = resume(job, config)
    assert response.status_code == 409 and response.json["config_changed"]
    assert job.llm_api_key == "old-fake-key" and job.llm_model == "old-model"
    assert not starts


def test_model_from_another_api_cannot_be_submitted(api_switch):
    job, _, _, starts = api_switch
    response = resume(job, choices(job), model="foreign-model")
    assert response.status_code == 400
    assert job.llm_base_url == "https://old.invalid/v1"
    assert not starts


def test_pool_removed_during_resume_validation_returns_conflict(api_switch, monkeypatch):
    job, _, _, starts = api_switch
    config = choices(job)
    original = server._resume_llm_config
    calls = 0
    def changed(candidate, source):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ValueError("请勾选供应商")
        return original(candidate, source)
    monkeypatch.setattr(server, "_resume_llm_config", changed)
    response = resume(job, config)
    assert response.status_code == 409 and response.json["config_changed"]
    assert not starts and job.status == "cancelled"


def test_saved_review_switch_keeps_scores_and_manual_decisions(api_switch, monkeypatch):
    job, info, _, starts = api_switch
    group = server.GroupState(images=[info.path])
    group.ai_scores[info.path] = {"total_score":72.3, "stars":3}
    group.rating_decisions[info.path] = {"effective_stars":2, "source":"manual", "version":1}
    saved = server.SessionState(folder=job.folder, dry_run=True, mode="rate", groups=[group],
        job_id=job.job_id, engine="tycoon", tycoon_ai=True, llm_provider=job.llm_provider,
        llm_base_url=job.llm_base_url, llm_model=job.llm_model)
    monkeypatch.setattr(server, "load_state", lambda folder, job_id="": copy.deepcopy(saved))
    response = resume(job, choices(job))
    assert response.status_code == 200 and response.json["restored"]
    state = server.SESSIONS[job.job_id]
    assert state.groups[0].ai_scores == group.ai_scores
    assert state.groups[0].rating_decisions == group.rating_decisions
    assert (state.llm_base_url, state.llm_model) == ("https://new.invalid/v1", "new-model")
    assert (job.llm_api_key, job.llm_model) == ("new-fake-key", "new-model")
    assert not starts


def test_stop_reports_supplement_and_closes_the_old_gate(api_switch):
    job, _, _, _ = api_switch
    job.status = "paused"
    job.request_control = llm_runtime.TaskControl("old-model")
    job.request_control.paused = True
    job.review_rerate = {"status":"running", "original_status":"done(ai-review)"}
    response = server.app.test_client().post("/api/job_decision",
        json={"job_id":job.job_id, "action":"stop"}, headers={"Origin":"http://localhost"})
    assert response.status_code == 200 and response.json["supplement"]
    assert job.request_control.stopped and job.review_rerate["cancel_requested"]


def test_task_views_expose_endpoint_and_model_without_key(api_switch):
    job, _, _, _ = api_switch
    for endpoint in ("/api/jobs", "/api/job"):
        response = server.app.test_client().get(endpoint)
        assert response.status_code == 200
        item = response.json["jobs"][0] if endpoint.endswith("jobs") else response.json
        assert item["llm_base_url"] == "https://old.invalid/v1"
        assert item["llm_model"] == "old-model"
        assert "fake-key" not in json.dumps(response.json)

