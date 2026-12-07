"""闲置回收必须保留决定、完整观察和可重新分组的数据。"""
import gc
import sys
import weakref
from types import SimpleNamespace

import numpy as np
import pytest

import app as server
from pic_selecter import vision


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "DATA", tmp_path / "data")
    for name in ("JOBS", "SESSIONS", "INFOS_BY_JOB", "_WORK_DIR_CACHE", "_JOB_LOGS"):
        monkeypatch.setattr(server, name, {})
    for name in ("JOB", "SESSION", "ACTIVE_JOB", "LAST_INFOS"):
        monkeypatch.setattr(server, name, None)
    monkeypatch.setattr(server, "ACTIVE_JOB", "another")
    monkeypatch.setattr(server, "_CACHE_MUTATIONS", 0)
    monkeypatch.setattr(server, "_GROUPING", {"status": "idle"})
    monkeypatch.setattr(vision, "_models", {})
    monkeypatch.setattr(vision, "_DEVICE", None)
    monkeypatch.setattr(vision, "_MODEL_USERS", 0)
    monkeypatch.setattr(server, "_require_engine", lambda engine: None)


def task(folder, job_id):
    path = str(folder / (job_id + ".jpg"))
    score = {"total_score": 81.2, "stars": 4, "score_status": "scored",
             "rounds": [{"observations": [{"description": "保留完整画面证据"}]}]}
    group = server.GroupState(images=[path], ai_scores={path: score},
                              rating_decisions={path: {"stars": 5, "version": 2}},
                              rating_writes={path: {"status": "written", "decision_version": 2}})
    state = server.SessionState(folder=str(folder), dry_run=True, job_id=job_id,
                                engine="tycoon", tycoon_ai=True, groups=[group],
                                meta={path: {"brightness_mean": np.float32(17)}},
                                undo_stack=[{"group_index": 0, "group_snapshot_dict": {"winner": path}}],
                                pref_decisions=8, photo_items=[{"path": path}])
    info = server.ImageInfo(path=path, phash="1", dinov2=np.array([.1, .2], dtype=np.float32),
                            orb_descs=np.array([[1, 2]], dtype=np.uint8))
    job = server.JobState(folder=str(folder), dry_run=True, job_id=job_id,
                          engine="tycoon", status="done(ai-review)",
                          score_events={path: score}, recent_events=[{"path": path}])
    server.JOBS[job_id] = job
    server.SESSIONS[job_id] = state
    server.INFOS_BY_JOB[job_id] = [info]
    return job, state, info


def activate(job_id):
    return server.app.test_client().post("/api/activate", json={"job_id": job_id},
                                         headers={"Origin": "http://localhost"})


def test_same_folder_tasks_round_trip_preserves_all_decisions(tmp_path):
    first, state, info = task(tmp_path, "first")
    _, current, _ = task(tmp_path, "second")
    server.ACTIVE_JOB, server.SESSION = "second", current
    state_ref = weakref.ref(state)
    assert server._release_idle_memory() == ["first"]
    assert "first" not in server.INFOS_BY_JOB
    assert not first.score_events and not first.recent_events
    del state
    gc.collect()
    assert state_ref() is None
    assert activate("first").status_code == 200
    restored = server.SESSION
    path = info.path
    assert restored.groups[0].rating_decisions[path]["stars"] == 5
    assert restored.groups[0].rating_writes[path]["status"] == "written"
    assert restored.groups[0].ai_scores[path]["rounds"][0]["observations"]
    assert restored.meta[path]["brightness_mean"] == 17
    assert restored.undo_stack[0]["group_index"] == 0 and restored.pref_decisions == 8
    np.testing.assert_array_equal(server.LAST_INFOS[0].dinov2, info.dinov2)
    assert server.LAST_INFOS[0].orb_descs.dtype == np.uint8
    # Switching no longer synchronously parks other tasks.
    server._release_idle_memory()
    assert set(server.SESSIONS) == {"first"}
    restored.groups[0].rating_decisions[path]["stars"] = 3
    server.save_state(restored)
    assert activate("second").status_code == 200
    assert activate("first").status_code == 200
    assert server.SESSION.groups[0].rating_decisions[path]["stars"] == 3


@pytest.mark.parametrize("busy", ["worker", "paused", "rerate", "grouping", "writer"])
def test_busy_work_is_never_evicted(tmp_path, busy):
    job, state, _ = task(tmp_path, "job")
    if busy == "worker":
        job.worker_active = True
    elif busy == "paused":
        job.status = "paused"
    elif busy == "rerate":
        job.review_rerate = {"status": "running"}
    elif busy == "grouping":
        server._GROUPING["status"] = "running"
    else:
        next(iter(state.groups[0].rating_writes.values()))["status"] = "writing"
    job.request_control = SimpleNamespace(on_pause=object(), cancel_check=object())
    assert server._release_idle_memory() == []
    assert server.SESSIONS["job"] is state
    assert job.request_control.on_pause is not None


def test_completed_part_can_park_while_another_part_is_running(tmp_path):
    finished,state,_=task(tmp_path,"finished")
    finished.project_id="project"
    running,_,_=task(tmp_path,"running")
    running.project_id="project"
    running.worker_active=True
    server.ACTIVE_JOB="running"
    assert server._release_idle_memory() == ["finished"]
    assert "running" in server.SESSIONS
    assert server._load_session_memory(finished)[0].groups[0].rating_decisions == state.groups[0].rating_decisions


def test_disk_failure_keeps_live_data(tmp_path, monkeypatch):
    _, state, info = task(tmp_path, "job")
    monkeypatch.setattr(server, "_save_session_memory", lambda state: (_ for _ in ()).throw(OSError("disk full")))
    assert server._release_idle_memory() == []
    assert server.SESSIONS["job"] is state
    assert server.INFOS_BY_JOB["job"][0] is info


@pytest.mark.parametrize("contents", ["{broken", "null", '{"session": []}', '{"session": {}, "infos": {}}'])
def test_corrupt_snapshot_does_not_switch_or_restart_task(tmp_path, contents):
    job, _, _ = task(tmp_path, "old")
    server._release_idle_memory()
    snapshot = server._session_memory_path(job.folder, job.job_id)
    snapshot.write_text(contents, encoding="utf-8")
    _, current, _ = task(tmp_path, "current")
    server.ACTIVE_JOB, server.SESSION = "current", current
    response = activate("old")
    assert response.status_code == 409
    assert server.SESSION is current and server.ACTIVE_JOB == "current"
    assert server._resume_plan(job)["can_restart"] is False


def test_parked_task_can_resume_and_survives_cache_cleanup(tmp_path):
    job, _, info = task(tmp_path, "old")
    server._release_idle_memory()
    plan = server._resume_plan(job)
    assert plan["can_resume"] and plan["saved"].job_id == "old"
    assert plan["infos"][0].path == info.path
    from pic_selecter import cache_cleanup
    inventory = cache_cleanup.inventory(server.DATA, tmp_path / "project")
    snapshot = server._session_memory_path(job.folder, job.job_id)
    assert str(snapshot) not in {entry["path"] for entry in inventory["entries"]}
    jobs = server.app.test_client().get("/api/jobs").json["jobs"]
    assert jobs[0]["has_session"] is True


def test_finished_controller_releases_checkpoint_reference(tmp_path):
    class Checkpoint:
        pass
    job, _, _ = task(tmp_path, "job")
    checkpoint = Checkpoint()
    reference = weakref.ref(checkpoint)
    job.request_control = SimpleNamespace(on_pause=lambda value=checkpoint: value,
                                           cancel_check=lambda: False)
    del checkpoint
    server._release_idle_memory()
    assert job.request_control is None and reference() is None


def test_models_are_released_only_after_last_user_including_errors(monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(
        mps=SimpleNamespace(is_available=lambda: True, empty_cache=lambda: calls.append("mps")),
        cuda=SimpleNamespace(is_available=lambda: False)))
    class Model:
        pass
    with pytest.raises(RuntimeError, match="cancelled"):
        with vision.model_session():
            model = Model()
            ref = weakref.ref(model)
            vision._models["test"] = model
            del model
            with vision.model_session():
                assert vision.reset_runtime_state() is False
            assert ref() is not None and vision._MODEL_USERS == 1 and not calls
            raise RuntimeError("cancelled")
    assert ref() is None and vision._models == {} and vision._MODEL_USERS == 0
    assert calls == ["mps"]


@pytest.mark.parametrize("failing", [False, True])
def test_job_exit_releases_expert_models(tmp_path, monkeypatch, failing):
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="expert",
                          engine="expert", worker_active=True)
    server.JOBS["expert"] = job
    server.ACTIVE_JOB = "expert"
    monkeypatch.setattr(server, "setup_logger", lambda folder: None)
    monkeypatch.setattr(server, "_open_job_log", lambda *args: None)
    monkeypatch.setattr(server.grouper, "scan_folder", lambda *args, **kwargs: [])
    def load_models(engine):
        vision._models["test"] = object()
        if failing:
            raise RuntimeError("load failed")
    monkeypatch.setattr(server, "_require_engine", load_models)
    monkeypatch.setattr(server.grouper, "compute_infos", lambda *args, **kwargs: ([], []))
    monkeypatch.setattr(server, "group_infos", lambda *args, **kwargs: [])
    server._run_job("expert", str(tmp_path), True, "rate", False, 10, 6, 300,
                    False, "standard", engine="expert")
    assert not job.worker_active and not vision._models and vision._MODEL_USERS == 0
    assert job.status == ("error" if failing else "done")


@pytest.mark.parametrize("platform,configured", [("darwin", False), ("darwin", True), ("linux", False), ("win32", False)])
def test_allocator_configuration_only_reexecutes_once_on_mac(monkeypatch, platform, configured):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "argv", ["app.py", "--port", "5058", "--no-browser"])
    if configured:
        monkeypatch.setenv("MallocLargeCache", "0")
    else:
        monkeypatch.delenv("MallocLargeCache", raising=False)
    calls = []
    monkeypatch.setattr(server.os, "execve", lambda *args: calls.append(args))
    server._configure_memory_allocator()
    if platform == "darwin" and not configured:
        executable, arguments, env = calls[0]
        assert executable == sys.executable
        assert arguments == [sys.executable, *sys.argv]
        assert env["MallocLargeCache"] == "0"
        assert "MallocLargeCache" not in server.os.environ
    else:
        assert not calls
