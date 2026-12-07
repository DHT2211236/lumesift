"""G6：补评在发出首个评分请求前，会先在本地视觉进程补测缺本地测量的照片（生产语义，不发 HTTP）。
G5-NATIVE 观察：回环补评首次等待 60 秒未发 HTTP，卡在本地视觉进程 Pipe.poll。G5 中这一阶段既不公开进度，也不接收取消
（selection.enrich 不传 cancel_check，本地视觉单次请求最长等 180 秒）。这里用真实 Flask 路由和「只在收到取消时才返回」的
本地补测替身，验证：本地阶段可见（phase/local_done/local_total）、可被公开取消路由打断、取消后不再发评分。
真实本地模型与真实 HTTP 时序仍由 test_rerate_http.py 在本机复验。"""
import multiprocessing
import threading
import time
from types import SimpleNamespace

import pytest

import app as app_module
from test_rerate_settle import _setup, _wait_end


def test_cancel_during_local_measurement_stops_before_any_scoring_request(monkeypatch, tmp_path):
    session, group, job, job_id, client, headers, calls, held, release, cancel_seen, saved = _setup(monkeypatch, tmp_path)
    session.pipeline_version = "v42-hybrid"
    for info in app_module.INFOS_BY_JOB[job_id]:
        info.quality = {}
    entered, seen = threading.Event(), []

    def slow_enrich(info, config, *, expert=True, cancel_check=None):
        seen.append(cancel_check)
        entered.set()
        deadline = time.monotonic() + 10  # 替身：像真实本地推理那样不主动返回，只认取消
        while time.monotonic() < deadline:
            if cancel_check and cancel_check():
                from pic_selecter.llm_runtime import TaskStopped
                raise TaskStopped("本地视觉任务已取消，进度已保存")
            time.sleep(0.02)
        info.quality["local_measurement"] = {"done": True}
        return info

    scoring = []
    monkeypatch.setattr("pic_selecter.selection.enrich", slow_enrich)
    monkeypatch.setattr("pic_selecter.hybrid_pipeline.score_paths", lambda *a, **k: scoring.append(a))
    start = client.post("/api/ai_review/rerate", json={"job_id": job_id}, headers=headers)
    assert start.status_code == 202, start.get_json()
    try:
        assert entered.wait(5), "补评没有进入本地补测"
        running = client.get(f"/api/ai_review/rerate?job_id={job_id}").get_json()["task"]
        assert running["status"] in {"pending", "running"} and running["phase"] == "local", running
        assert running["local_total"] == 3 and running["local_done"] == 0, running
        began = time.monotonic()
        cancel = client.post("/api/ai_review/rerate/cancel", json={"job_id": job_id}, headers=headers)
        assert cancel.status_code == 200 and cancel.get_json()["task"]["cancel_requested"] is True
        _wait_end(job)
        assert time.monotonic() - began < 3  # 不必等本地推理自己返回
    finally:
        release.set()
    task = client.get(f"/api/ai_review/rerate?job_id={job_id}").get_json()["task"]
    assert task["status"] == "cancelled", task
    assert seen and all(callable(c) for c in seen)  # 取消检查一路传到本地视觉请求
    assert scoring == [] and calls == []  # 取消后没有进入评分（不发 HTTP）
    assert all(score["score_status"] == "failed" for score in group.ai_scores.values())  # 未出分，记录不变


def test_local_stage_is_reported_then_scoring_phase(monkeypatch, tmp_path):
    session, group, job, job_id, client, headers, *_ = _setup(monkeypatch, tmp_path)
    session.pipeline_version = "v42-hybrid"
    for info in app_module.INFOS_BY_JOB[job_id]:
        info.quality = {}
    phases = []

    def enrich(info, config, *, expert=True, cancel_check=None):
        info.quality["local_measurement"] = {"done": True}
        return info

    def score_paths(infos, paths, model, **kwargs):
        phases.append(dict(job.review_rerate))
    monkeypatch.setattr("pic_selecter.selection.enrich", enrich)
    monkeypatch.setattr("pic_selecter.hybrid_pipeline.score_paths", score_paths)
    assert client.post("/api/ai_review/rerate", json={"job_id": job_id}, headers=headers).status_code == 202
    _wait_end(job)
    assert phases and phases[0]["phase"] == "scoring" and phases[0]["local_done"] == phases[0]["local_total"] == 3


def test_vision_worker_request_honours_cancel_while_child_is_silent(monkeypatch):
    """本地视觉进程不回包（真实 Pipe，另一端不应答）：带 cancel_check 时 0.2 秒粒度内结束，并终止该进程。"""
    from pic_selecter import vision_worker
    from pic_selecter.llm_runtime import TaskStopped
    worker = vision_worker.VisionWorker.__new__(vision_worker.VisionWorker)
    worker.connection, other = multiprocessing.Pipe()
    terminated = []
    worker.process = SimpleNamespace(is_alive=lambda: True, terminate=lambda: terminated.append(True))
    worker.lock = threading.Lock()
    flag = threading.Event()
    threading.Timer(0.3, flag.set).start()
    outcome = []

    def request():
        try:
            worker.enrich(SimpleNamespace(path="/p/a.jpg"), {}, True, cancel_check=flag.is_set)
            outcome.append("returned")
        except TaskStopped:
            outcome.append("stopped")
        except Exception as exc:  # noqa: BLE001
            outcome.append(type(exc).__name__)
    thread = threading.Thread(target=request, daemon=True)
    thread.start()
    thread.join(3)  # 不响应取消时会等到 180 秒上限：这里限时判失败，不拖住整套测试
    try:
        assert outcome == ["stopped"] and terminated == [True], (outcome, terminated)
    finally:
        other.close()  # 让未结束的请求以 EOF 收场


def test_selection_enrich_passes_cancel_check_to_isolated_worker(monkeypatch):
    from pic_selecter import photo_cache, selection, vision
    captured = {}
    monkeypatch.setattr(photo_cache, "lookup", lambda *a, **k: None)
    monkeypatch.setattr(photo_cache, "ensure", lambda *a, **k: None)

    def isolated(info, config, *, expert=True, cancel_check=None):
        captured["cancel_check"] = cancel_check
        return info
    monkeypatch.setattr(vision, "enrich_isolated", isolated)
    config = selection.normalize({}, engine="tycoon")
    info = SimpleNamespace(path="/p/a.jpg", companions=[], quality={}, dinov2=None, aesthetic_score=None,
                           face_embeddings=None)
    check = lambda: False
    try:
        selection.enrich(info, config, cancel_check=check)
    except Exception:
        pass  # 替身只返回原对象，后续测量可能因缺字段失败；这里只核对取消检查已传给本地视觉进程
    assert captured.get("cancel_check") is check
