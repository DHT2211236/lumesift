"""CP21 R25：补评取消／出错／重启后的未完成状态收尾。

真实 Flask 路由（启动、取消、状态、评级列表），补评工作流以「可控停住的替身」代替：替身按生产回调顺序上报
一张已出分、一张逐维进度（dimension_active／analyzing），然后停在事件上，测试在任务真实运行中经公开路由取消。
这里验证的是产品状态逻辑；真实 HTTP、真实 v42 工作流与 openai SDK 的时序门禁见 test_rerate_http.py（本机复验）。"""
import copy
import json
import threading
import time
from dataclasses import asdict

import app as app_module
from test_app_runtime import _redo_session

A, B, C = "/mock/r25-a.jpg", "/mock/r25-b.jpg", "/mock/r25-c.jpg"
FAILED = {"score_status": "failed", "error_kind": "timeout", "error": "请求超时", "evaluation_id": "old"}
PROGRESS = {"score_status": "analyzing", "dimension_active": True, "genre": "人像", "evaluation_id": "run-b",
            "dimension_progress": {"completed": 3, "total": 10, "completed_ids": ["D1", "D2", "D3"], "failed_ids": [],
                                   "round": 1, "phase": "observe"},
            "partial_observations": {"D1": {}, "D2": {}, "D3": {}}}
SCORED = {"total_score": 82, "stars": 3, "verdict": "pass", "score_status": "scored", "genre": "人像", "evaluation_id": "run-a"}


def _setup(monkeypatch, tmp_path, *, behaviour="hold"):
    session = _redo_session(monkeypatch, tmp_path)
    job_id = session.job_id = "job-r25-settle"
    group = app_module.GroupState(images=[A, B, C], ai_picked=True,
                                  ai_scores={p: copy.deepcopy(FAILED) for p in (A, B, C)})
    session.groups = [group]
    saved = []
    monkeypatch.setattr(app_module, "save_state",
                        lambda state: saved.append(json.loads(json.dumps([asdict(g) for g in state.groups]))))
    job = app_module.JobState(folder=str(tmp_path), dry_run=True, job_id=job_id, llm_model="m", status="done(ai-review)")
    monkeypatch.setitem(app_module.JOBS, job_id, job)
    monkeypatch.setitem(app_module.SESSIONS, job_id, session)
    from types import SimpleNamespace
    infos = [SimpleNamespace(path=p) for p in group.images]
    monkeypatch.setitem(app_module.INFOS_BY_JOB, job_id, infos)
    monkeypatch.setattr(app_module, "ACTIVE_JOB", job_id)
    monkeypatch.setattr(app_module, "LAST_INFOS", infos)
    calls, held, release, cancel_seen = [], threading.Event(), threading.Event(), []

    def rerate(infos, paths, model, **kwargs):
        calls.append(list(paths))
        if len(calls) > 1:   # 再次补评：替身给出完整评分
            for path in paths:
                kwargs["progress_cb"](1, len(paths), path, {**SCORED, "evaluation_id": "again-" + path[-5]})
            return {}
        kwargs["progress_cb"](1, 3, A, dict(SCORED))
        kwargs["progress_cb"](1, 3, B, dict(PROGRESS))
        held.set()
        release.wait(10)
        cancel_seen.append(kwargs["cancel_check"]())
        if behaviour == "raise":
            raise RuntimeError("回环服务：模拟中断")
        return {}
    monkeypatch.setattr("pic_selecter.tycoon_pipeline.rerate_paths", rerate)
    client = app_module.app.test_client()
    headers = {"Origin": "http://localhost", "X-Task-ID": job_id}
    return session, group, job, job_id, client, headers, calls, held, release, cancel_seen, saved


def _wait_end(job):
    for _ in range(400):
        if job.review_rerate.get("status") in {"done", "cancelled", "error"} and not job.worker_active:
            return
        time.sleep(0.02)
    raise AssertionError(f"补评未结束：{job.review_rerate}")


def _rows(client, job_id, headers):
    data = client.get(f"/api/ai_review?job_id={job_id}", headers=headers).get_json() or {}
    return {row["path"]: row for row in data.get("photo_items") or []}


def test_cancel_while_running_settles_unfinished_keeps_scored_and_allows_resupplement(monkeypatch, tmp_path):
    session, group, job, job_id, client, headers, calls, held, release, cancel_seen, saved = _setup(monkeypatch, tmp_path)
    start = client.post("/api/ai_review/rerate", json={"job_id": job_id}, headers=headers)
    assert start.status_code == 202, start.get_json()
    try:
        assert held.wait(5), "替身未停在运行中"
        running = client.get(f"/api/ai_review/rerate?job_id={job_id}").get_json()["task"]
        assert running["status"] == "running" and job.worker_active
        assert group.ai_scores[A]["score_status"] == "scored" and group.ai_scores[B]["score_status"] == "analyzing"
        cancel = client.post("/api/ai_review/rerate/cancel", json={"job_id": job_id}, headers=headers)
        assert cancel.status_code == 200 and cancel.get_json()["task"]["cancel_requested"] is True
    finally:
        release.set()
    _wait_end(job)
    assert cancel_seen == [True]
    task = client.get(f"/api/ai_review/rerate?job_id={job_id}").get_json()["task"]
    assert task["status"] == "cancelled" and task["unfinished"] == 1, task
    # 已出分保留；运行中的 B 恢复为补评前记录（不再显示评分中）；未触达的 C 不变
    assert group.ai_scores[A]["score_status"] == "scored" and group.ai_ratings.get(A) == 3
    assert group.ai_scores[B] == FAILED and B not in group.ai_ratings
    assert group.ai_scores[C] == FAILED
    assert not any(app_module._is_rerate_progress(s) for s in group.ai_scores.values())
    # 保存的最后一份状态与内存一致；按持久化格式重新读取也一致（重启读取）
    reloaded = app_module._group_from_dict(saved[-1][0])
    assert reloaded.ai_scores == group.ai_scores
    # 补评资格：A 不再可补，B、C 仍可补
    assert not app_module._can_supplement(group, A)
    assert app_module._can_supplement(group, B) and app_module._can_supplement(group, C)
    rows = _rows(client, job_id, headers)   # 选片页实际读取的接口字段
    assert set(rows) >= {A, B, C}, rows
    assert rows[B]["score_status"] == "failed" and rows[B]["can_supplement"] is True
    assert rows[C]["can_supplement"] is True and rows[A]["can_supplement"] is False
    assert not any(r["score_status"] == "analyzing" for r in rows.values())
    # 再次补评只送 B、C，并能完成；A 的原分不被改写
    again = client.post("/api/ai_review/rerate", json={"job_id": job_id}, headers=headers)
    assert again.status_code == 202, again.get_json()
    _wait_end(job)
    assert sorted(calls[1]) == sorted([B, C]), calls
    assert job.review_rerate["status"] == "done" and job.review_rerate["unfinished"] == 0
    assert group.ai_scores[A]["evaluation_id"] == "run-a"
    assert group.ai_scores[B]["score_status"] == group.ai_scores[C]["score_status"] == "scored"


def test_error_exit_also_settles_unfinished(monkeypatch, tmp_path):
    session, group, job, job_id, client, headers, calls, held, release, cancel_seen, saved = _setup(
        monkeypatch, tmp_path, behaviour="raise")
    assert client.post("/api/ai_review/rerate", json={"job_id": job_id}, headers=headers).status_code == 202
    assert held.wait(5)
    release.set()
    _wait_end(job)
    assert job.review_rerate["status"] == "error"
    assert group.ai_scores[A]["score_status"] == "scored"
    assert group.ai_scores[B] == FAILED and app_module._can_supplement(group, B)


def test_settle_does_not_overwrite_a_later_write(monkeypatch, tmp_path):
    session, group, job, job_id, client, headers, calls, held, release, cancel_seen, saved = _setup(monkeypatch, tmp_path)
    assert client.post("/api/ai_review/rerate", json={"job_id": job_id}, headers=headers).status_code == 202
    try:
        assert held.wait(5)
        later = {"score_status": "analyzing", "dimension_active": True, "evaluation_id": "later-run"}
        with app_module._state_lock():   # 收尾前由其他写入替换了 B 的记录
            group.ai_scores[B] = later
        assert client.post("/api/ai_review/rerate/cancel", json={"job_id": job_id}, headers=headers).status_code == 200
    finally:
        release.set()
    _wait_end(job)
    assert group.ai_scores[B] is later, "收尾不得覆盖本任务之后的写入"
    assert job.review_rerate["unfinished"] == 0


def test_settle_helper_restores_none_and_stale_originals():
    group = app_module.GroupState(images=[A, B, C], ai_picked=True)
    written = {A: dict(PROGRESS), B: dict(PROGRESS), C: dict(PROGRESS)}
    group.ai_scores = dict(written)
    originals = {A: None, B: dict(PROGRESS, evaluation_id="stale"), C: dict(FAILED)}
    settled = app_module._settle_rerate_leftovers([group], {A: 0, B: 0, C: 0}, [A, B, C], {C}, written, originals)
    assert settled == [A, B]
    assert A not in group.ai_scores
    assert group.ai_scores[B]["score_status"] == "failed" and group.ai_scores[B]["request_failed"] is True
    assert not set(app_module._RERATE_PROGRESS_KEYS) & set(group.ai_scores[B])
    assert group.ai_scores[C] is written[C], "已完成（completed）的照片不收尾"


def test_restart_read_settles_stale_progress_and_keeps_other_records():
    raw = asdict(app_module.GroupState(images=[A, B, C], ai_picked=True,
                                       ai_scores={A: dict(SCORED), B: {**FAILED, **PROGRESS}, C: dict(FAILED)}))
    group = app_module._group_from_dict(json.loads(json.dumps(raw)))
    assert group.ai_scores[A] == SCORED and group.ai_scores[C] == FAILED
    b = group.ai_scores[B]
    assert b["score_status"] == "failed" and b["request_failed"] is True and b["error_kind"] == "timeout"
    assert not set(app_module._RERATE_PROGRESS_KEYS) & set(b)
    assert app_module._can_supplement(group, B)
    assert app_module._group_from_dict(asdict(group)).ai_scores == group.ai_scores
