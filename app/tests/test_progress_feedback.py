import pytest

import app as server
from pic_selecter import llm_judge as judge, llm_runtime as runtime


def test_local_groups_survive_missing_event_history_and_use_real_units(monkeypatch, tmp_path):
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="wall", ai_stage="scoring", ai_total=3)
    server._remember_grouping_display(job, "grouping", 1, 5, "本地特征", dict(local_phase="features", unit="张"))
    assert job.local_grouping_progress["group_count"] is None
    server._remember_grouping_display(job, "grouping", 2, 2, "本地分组完成",
        dict(local_phase="grouped", unit="组", groups=[["a", "b"], ["c"]]))
    server._remember_grouping_display(job, "picking", 1, 2, "组选优",
        dict(local_phase="picking", unit="组", group_paths=["b", "a"], best="b", selected=["b", "a"]))
    assert len(job.wall_groups) == 2
    assert job.ai_stage == "scoring"
    assert job.local_grouping_progress["group_count"] == 1
    job.recent_events = []
    monkeypatch.setattr(server, "JOB", job)
    monkeypatch.setattr(server, "JOBS", {job.job_id:job})
    monkeypatch.setattr(server, "ACTIVE_JOB", job.job_id)
    payload = server.app.test_client().get("/api/job?since=999").json
    assert payload["events"] == []
    assert payload["local_grouping_progress"]["unit"] == "组"
    group = next(g for g in payload["wall_groups"] if len(g["paths"]) == 2)
    assert group["number"] == 1 and group["best"] == "b"
    assert group["selected"] == ["b", "a"]
    assert server._job_to_registry(job)["wall_groups"] == job.wall_groups


def test_checkpoint_counts_records_instead_of_record_fields():
    checkpoint = {
        "groups": {str(i): {"chunk_paths": ["photo"], "result": {}} for i in range(13)},
        "picks": {"group": {"best": "photo", "reason": "reason", "rounds": []}},
        "score_batches": {"batch": {"photo1": {}, "photo2": {}}},
        "v42_stages": {"photo1": {"classifications": [], "observations": [], "result": {}}},
    }
    assert server.checkpoint_progress(checkpoint, "groups") == (13, "批")
    assert server.checkpoint_progress(checkpoint, "grouping") == (13, "批")
    assert server.checkpoint_progress(checkpoint, "picking") == (1, "组")
    assert server.checkpoint_progress(checkpoint, "scoring") == (1, "张")
    assert server.checkpoint_progress(checkpoint, "score_batches") == (1, "批")
    assert server.checkpoint_progress(checkpoint, "started") == (16, "项")
    assert server.checkpoint_progress({}, "scoring") == (0, "批")


def test_waiting_status_keeps_other_workers_and_clears_on_decision(monkeypatch):
    monkeypatch.setattr(runtime.time, "time", lambda: 1000)
    control = runtime.TaskControl("model", on_pause=lambda reason: None)
    error = judge.RateLimitError("429")
    control.note_retry(error, 10, key="a")
    control.note_retry(error, 20, key="b")
    control.clear_retry("a")
    assert control.retry_status() == {"reason": "模型限流", "retry_at": 1020}
    control.block(judge.AuthenticationError("401"), control.generation)
    assert control.paused and control.retry_status() == {}
    control.decide("model", "other", 0)
    control.note_retry(error, 10, generation=0)
    assert control.retry_status() == {}
    control.note_retry(error, 10, generation=1)
    assert control.retry_status()["retry_at"] == 1010
    control.cancel()
    assert control.retry_status() == {}


@pytest.mark.parametrize("error", [judge.AuthenticationError("401"), judge.BalanceInsufficientError("余额不足")])
def test_auth_and_balance_are_not_shown_as_automatic_retry(error):
    control = runtime.TaskControl("model")
    control.note_retry(error, 10)
    assert control.retry_status() == {}


def test_job_endpoints_expose_retry_and_checkpoint_units(monkeypatch, tmp_path):
    control = runtime.TaskControl("model")
    control.note_retry(judge.RateLimitError("429"), 10)
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="feedback", status="grouping",
        ai_stage="grouping", ai_done=13, ai_total=14, checkpoint_completed=13,
        checkpoint_unit="批", request_control=control)
    monkeypatch.setattr(server, "JOB", job)
    monkeypatch.setattr(server, "JOBS", {job.job_id: job})
    monkeypatch.setattr(server, "ACTIVE_JOB", job.job_id)
    client = server.app.test_client()
    for payload in (client.get("/api/job").json, client.get("/api/jobs").json["jobs"][0]):
        assert payload["retry_status"]["reason"] == "模型限流"
        assert payload["checkpoint_completed"] == 13
        assert payload["checkpoint_unit"] == "批"
    control.paused = True
    assert client.get("/api/job").json["retry_status"] == {}


def test_retry_decision_removes_stale_paused_save_label(monkeypatch, tmp_path):
    control = runtime.TaskControl("model")
    control.paused = True
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="decision", status="paused",
        request_control=control, paused_at=123, autosave_status="paused", api_error=True)
    monkeypatch.setattr(server, "JOB", job)
    monkeypatch.setattr(server, "JOBS", {job.job_id: job})
    response = server.app.test_client().post("/api/job_decision", json={"job_id":job.job_id,
        "action":"retry", "rate_limit_retries":25}, headers={"Origin":"http://localhost"})
    assert response.status_code == 200
    assert job.status == "grouping" and job.rate_limit_retries == 25
    assert job.paused_at == 0 and job.autosave_status == "已保存" and not job.api_error


def test_job_endpoints_separate_classification_from_formal_scores(monkeypatch, tmp_path):
    counts = {"classified":180, "scored":0, "processed":0, "targets":226}
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="score-progress", status="grouping",
        ai_stage="scoring", ai_total=226, checkpoint_completed=226, checkpoint_stage="v42_stages", scoring_progress=counts)
    monkeypatch.setattr(server, "JOB", job)
    monkeypatch.setattr(server, "JOBS", {job.job_id:job})
    monkeypatch.setattr(server, "ACTIVE_JOB", job.job_id)
    client = server.app.test_client()
    for payload in (client.get("/api/job").json, client.get("/api/jobs").json["jobs"][0]):
        assert payload["scoring_progress"] == counts
    assert server._job_to_registry(job)["scoring_progress"] == counts


def test_score_snapshot_restores_more_than_the_event_ring(monkeypatch, tmp_path):
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="many-scores", ai_stage="scoring")
    checkpoint = {"v42_stages": {str(tmp_path/f"{i}.jpg"): {
        "profile":{"classification_status":"ready"},
        "result":{"photo_id":str(i), "score_status":"needs_review", "provisional_score":60+i/10, "total_score":None}
    } for i in range(120)}}
    assert server._restore_scoring_progress(job, checkpoint)
    monkeypatch.setattr(server, "JOB", job)
    monkeypatch.setattr(server, "JOBS", {job.job_id:job})
    monkeypatch.setattr(server, "ACTIVE_JOB", job.job_id)
    client = server.app.test_client()
    first = client.get("/api/job?since=0").json
    assert first["ai_done"] == first["scoring_progress"]["provisional"] == 120
    assert len(first["score_events"]) == 120 and not first["events"]
    assert client.get(f"/api/job?since={first['event_seq']}").json["score_events"] == []
    path = str(tmp_path/"0.jpg")
    server._remember_scoring_result(job, {"path":path, "photo_id":"0", "score_status":"scored", "total_score":70, "provisional_score":None})
    job.recent_events = [job.score_events[path]]
    newer = client.get(f"/api/job?since={first['event_seq']}").json
    assert len(newer["events"]) == 1 and newer["score_events"] == []
    assert newer["events"][0]["ai"]["total_score"] == 70
    # 慢客户端错过环形日志时，也能拿回每张照片的最新结果。
    job.event_seq += 100
    job.recent_events = [{"seq":job.event_seq, "kind":"ai", "ai_stage":"scoring"}]
    recovered = client.get(f"/api/job?since={first['event_seq']}").json
    assert len(recovered["score_events"]) == 120
    assert next(e for e in recovered["score_events"] if e["path"] == path)["ai"]["total_score"] == 70
