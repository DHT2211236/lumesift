"""CP16 回归：补评进行中时，请求守卫放行同一任务的重复提交（202 duplicate）与取消，其他写操作仍 409；
请求身份不一致 409 TASK_MISMATCH；重复提交不产生额外模型调用；取消后保留已完成结果。真实路由，补评工作流以停住的替身代替。"""
import threading
import time

import app as app_module
from test_app_runtime import _redo_session


def _start(monkeypatch, tmp_path):
    session = _redo_session(monkeypatch, tmp_path)
    job_id = session.job_id = "job-guard"
    for path in ("/mock/a.jpg",):
        session.groups[0].ai_scores[path] = {"total_score": None, "stars": None, "verdict": "review",
                                             "score_status": "needs_review", "review_required": True}
    session.groups[0].finished = False; session.groups[0].ai_picked = True
    job = app_module.JobState(folder=str(tmp_path), dry_run=True, job_id=job_id, llm_model="m", status="done(ai-review)")
    monkeypatch.setitem(app_module.JOBS, job_id, job)
    monkeypatch.setitem(app_module.SESSIONS, job_id, session)
    from types import SimpleNamespace
    infos = [SimpleNamespace(path=p) for g in session.groups for p in g.images]
    monkeypatch.setitem(app_module.INFOS_BY_JOB, job_id, infos)
    monkeypatch.setattr(app_module, "ACTIVE_JOB", job_id)
    monkeypatch.setattr(app_module, "LAST_INFOS", infos)  # 当前激活任务的照片信息取自 LAST_INFOS
    calls, entered, release = [], threading.Event(), threading.Event()

    def rerate(infos, paths, model, **kwargs):
        calls.append(list(paths))
        kwargs["progress_cb"](1, 1, paths[0], {"total_score": 80, "stars": 3, "verdict": "pass", "score_status": "scored"})
        entered.set()
        release.wait(10)
        return {paths[0]: {"stars": 3}}
    monkeypatch.setattr("pic_selecter.tycoon_pipeline.rerate_paths", rerate)
    client = app_module.app.test_client()
    headers = {"Origin": "http://localhost", "X-Task-ID": job_id}
    first = client.post("/api/ai_review/rerate", json={"job_id": job_id}, headers=headers)
    assert first.status_code == 202, (first.status_code, first.get_json())
    assert entered.wait(5) and job.worker_active
    return session, job, job_id, client, headers, calls, release


def _finish(job, release):
    release.set()
    for _ in range(200):
        if job.review_rerate.get("status") in {"done", "cancelled"} and not job.worker_active:
            return
        time.sleep(0.02)


def test_duplicate_and_mismatch_and_other_writes_during_rerate(monkeypatch, tmp_path):
    session, job, job_id, client, headers, calls, release = _start(monkeypatch, tmp_path)
    try:
        dup = client.post("/api/ai_review/rerate", json={"job_id": job_id}, headers=headers)
        assert dup.status_code == 202 and dup.get_json()["duplicate"] is True, dup.get_json()
        mismatch = client.post("/api/ai_review/rerate", json={"job_id": "other-job"}, headers=headers)
        assert mismatch.status_code == 409 and mismatch.get_json()["code"] == "TASK_MISMATCH"
        other = client.post("/api/skip_group", json={"job_id": job_id}, headers=headers)
        assert other.status_code == 409 and other.get_json()["code"] == "TASK_BUSY"
    finally:
        _finish(job, release)
    assert len(calls) == 1, "重复提交不得产生额外模型调用"
    assert job.review_rerate["status"] == "done"


def test_cancel_reaches_route_and_keeps_completed(monkeypatch, tmp_path):
    session, job, job_id, client, headers, calls, release = _start(monkeypatch, tmp_path)
    try:
        cancel = client.post("/api/ai_review/rerate/cancel", json={"job_id": job_id}, headers=headers)
        assert cancel.status_code == 200, cancel.get_json()
        assert cancel.get_json()["task"]["cancel_requested"] is True
        bad = client.post("/api/ai_review/rerate/cancel", json={"job_id": "other-job"}, headers=headers)
        assert bad.status_code == 409 and bad.get_json()["code"] == "TASK_MISMATCH"
    finally:
        _finish(job, release)
    assert len(calls) == 1
    # 取消前已完成的一张（替身经 progress_cb 上报的 paths[0]）保留，且与重新读取的会话一致
    done_path = calls[0][0]
    kept = next(g.ai_scores.get(done_path) for g in session.groups if done_path in g.images)
    assert kept["score_status"] == "scored" and job.review_rerate["status"] == "cancelled"


def test_original_task_processing_still_blocks_rerate(monkeypatch, tmp_path):
    session = _redo_session(monkeypatch, tmp_path)
    job_id = session.job_id = "job-busy"
    job = app_module.JobState(folder=str(tmp_path), dry_run=True, job_id=job_id, status="scoring", worker_active=True)
    monkeypatch.setitem(app_module.JOBS, job_id, job)
    monkeypatch.setitem(app_module.SESSIONS, job_id, session)
    monkeypatch.setattr(app_module, "ACTIVE_JOB", job_id)
    r = app_module.app.test_client().post("/api/ai_review/rerate", json={"job_id": job_id},
                                          headers={"Origin": "http://localhost", "X-Task-ID": job_id})
    assert r.status_code == 409 and r.get_json()["code"] == "TASK_BUSY"
