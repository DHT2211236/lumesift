"""本地临时照片和模拟 API；不清理实际缓存、不请求真实模型。"""
import copy
import hashlib
import json
import threading
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import app
from pic_selecter import cache_cleanup, grouper, photo_cache, rating_decisions_v2 as ratings
from pic_selecter import scoring_pipeline_v42 as pipeline, scoring_v42 as scoring, tycoon_pipeline
from pic_selecter.llm_runtime import TaskStopped
from test_dimension_scoring import offline_request

HEADERS = {"Origin": "http://localhost"}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    data, project = tmp_path / "var", tmp_path / "project"
    data.mkdir(); project.mkdir()
    monkeypatch.setattr(app, "DATA", data)
    monkeypatch.setattr(app, "_CACHE_PROJECT_ROOT", project)
    monkeypatch.setattr(app, "_WORK_DIR_CACHE", {})
    monkeypatch.setattr(photo_cache, "ROOT", data / "analysis_previews")
    monkeypatch.setattr(pipeline, "DATA", data)
    monkeypatch.setattr(app, "JOBS", {})
    monkeypatch.setattr(app, "SESSIONS", {})
    monkeypatch.setattr(app, "INFOS_BY_JOB", {})
    monkeypatch.setattr(app, "JOB", None)
    monkeypatch.setattr(app, "SESSION", None)
    monkeypatch.setattr(app, "ACTIVE_JOB", None)
    monkeypatch.setattr(app, "_CACHE_CLEANING", False)
    monkeypatch.setattr(app, "_CACHE_MUTATIONS", 0)
    monkeypatch.setattr(app, "_GROUPING", {"status": "idle"})
    monkeypatch.setattr(app, "WATERMARK_JOB", None)
    monkeypatch.setattr(app, "_require_engine", lambda *_: None)
    monkeypatch.setattr(app, "_llm_config_for_job", lambda _: dict(provider="custom", base_url="http://offline.invalid/v1", api_key="unit-test"))
    monkeypatch.setattr(app, "setup_logger", lambda *_: None)
    monkeypatch.setattr(app, "_open_job_log", lambda *_: None)
    monkeypatch.setattr(pipeline, "request", offline_request)
    pipeline.image_preview.cache_clear()
    app._bind_thread_job(None)
    yield SimpleNamespace(data=data, project=project, base=tmp_path, client=app.app.test_client())
    app._bind_thread_job(None)
    pipeline.image_preview.cache_clear()


def photos(env, count=1):
    folder = env.base / "photos"
    folder.mkdir()
    infos = []
    for index in range(count):
        p = folder / f"{index}.jpg"
        Image.new("RGB", (2400, 1200), (80 + index, 60, 20)).save(p)
        st = p.stat()
        infos.append(grouper.ImageInfo(path=str(p), phash=f"{index:016x}", size=st.st_size, mtime=st.st_mtime))
    return folder, infos


def job_for(folder, infos, status="cancelled"):
    job = app.JobState(folder=str(folder), dry_run=True, engine="tycoon", status=status, job_id="test",
                       llm_model="offline", input_manifest=[app._input_record(i.path, i.companions) for i in infos])
    app.JOBS[job.job_id] = job
    return job


def cache_infos(folder, infos):
    for info in infos:
        photo_cache.ensure(info.path, info.companions, folder=str(folder), info=asdict(info))


def test_preview_fingerprint_offline_image_and_changed_source(isolated):
    folder, infos = photos(isolated)
    info = infos[0]
    digest = pipeline.fingerprint(info)
    record = photo_cache.ensure(info.path, [], folder=str(folder), info=asdict(info))
    with Image.open(record["image_path"]) as preview:
        assert preview.size == (2048, 1024) and preview.mode == "RGB"
    folder.rename(isolated.base / "unplugged")
    assert pipeline.fingerprint(info) == digest
    with grouper._load_image_for_analysis(info.path, []) as image:
        assert image.size == (2048, 1024)
    assert pipeline.image_preview(info.path, (), digest, 1280).startswith("data:image/")
    assert tycoon_pipeline._ThumbnailCache().get(info, 256).size == (256, 128)
    (isolated.base / "unplugged").rename(folder)
    Path(info.path).write_bytes(b"changed")
    assert photo_cache.lookup(info.path) is None
    assert pipeline.fingerprint(info) != digest


def test_unplugged_compute_resume_and_image_endpoint_use_same_preview(isolated, monkeypatch):
    folder, infos = photos(isolated)
    cache_infos(folder, infos)
    job = job_for(folder, infos)
    config = app._checkpoint_config_for_job(job)
    app.save_ai_checkpoint(str(folder), config, infos, {"groups": {}, "v42_stages": {}}, job_id=job.job_id)
    folder.rename(isolated.base / "unplugged")
    assert app._resume_plan(job)["can_resume"]
    reply = isolated.client.get("/api/resume_info?job_id=test")
    assert reply.status_code == 200 and reply.json["can_resume"]
    recovered, skipped = grouper.compute_infos(str(folder), engine="tycoon", file_pairs=[(infos[0].path, [])])
    assert len(recovered) == 1 and not skipped and recovered[0].phash == infos[0].phash
    image = isolated.client.get("/api/image", query_string={"path": infos[0].path, "w": 512})
    assert image.status_code == 200 and image.mimetype == "image/jpeg"
    monkeypatch.setattr(app, "_run_job", lambda *_: None)
    result = isolated.client.post("/api/resume", json={"job_id": "test"}, headers=HEADERS)
    assert result.status_code == 200


def test_offline_scoring_continues_without_original_stat(isolated):
    folder, infos = photos(isolated)
    cache_infos(folder, infos)
    folder.rename(isolated.base / "unplugged")
    record = pipeline.score_paths(infos, [infos[0].path], "offline", workers=1)[infos[0].path]
    assert record["total_score"] == 60 and record["score_status"] == "scored"
    assert record["genre"] == "人像"


def test_unplug_during_cache_marks_missing_and_preserves_cached_photo(isolated, monkeypatch):
    folder, infos = photos(isolated, 2)
    job = job_for(folder, infos)
    app._bind_thread_job(job)
    original = photo_cache.ensure
    calls = []
    def ensure(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        calls.append(path)
        if len(calls) == 1:
            folder.rename(isolated.base / "unplugged")
        return result
    monkeypatch.setattr(photo_cache, "ensure", ensure)
    items = app._prepare_photo_items(str(folder), infos, job)
    assert items[0]["thumb_ready"] and not items[1]["thumb_ready"]
    assert job.pending_sources == [infos[1].path]
    assert photo_cache.lookup(infos[0].path)


def test_offline_accept_waits_for_disk_then_verifies_originals(isolated, monkeypatch):
    folder, infos = photos(isolated)
    cache_infos(folder, infos)
    path = infos[0].path
    score = dict(score_status="scored", total_score=80, stars=4, evaluation_id="evaluation")
    group = app.GroupState(images=[path], ai_scores={path: score})
    state = app.SessionState(folder=str(folder), groups=[group], dry_run=False, mode="rate")
    folder.rename(isolated.base / "unplugged")
    assert len(ratings.accept(state, "use_ai", [])["accepted"]) == 1
    decision = group.rating_decisions[path]
    assert decision["file_identity"] == hashlib.sha256((isolated.base / "unplugged" / "0.jpg").read_bytes()).hexdigest()
    result = ratings.write(state, lambda _: None, {scoring.photo_id(path): decision["version"]})
    assert not result["written"] and result["blocked"][0]["code"] == "source_missing"
    (isolated.base / "unplugged").rename(folder)
    monkeypatch.setattr(ratings, "DATA", isolated.data)
    monkeypatch.setattr(ratings, "assert_no_legacy_conflict", lambda _: None)
    result = ratings.write(state, lambda _: None, {scoring.photo_id(path): decision["version"]})
    assert result["written"] == [scoring.photo_id(path)]


def test_cleanup_preserves_tasks_keys_exports_and_undo(isolated):
    data, project = isolated.data, isolated.project
    disposable = [data/"analysis_previews"/"x.jpg", data/"evaluation_cache"/"x.json", data/"scores"/"old.json",
        data/"logs"/"requests.jsonl", data/"config"/"model_image_probes.json",
        data/"work"/"task"/"_shiguang2"/"thumbs"/"x.jpg", data/"work"/"task"/"_shiguang2"/"log.txt"]
    protected = [project/"models"/"weights.bin", data/"config"/"llm_keys.json", data/"config"/"llm_provider.json", data/"jobs_registry.json",
        data/"rating_backups"/"old"/"0", data/"work"/"task"/"winners"/"original.jpg",
        data/"work"/"task"/"losers"/"original.jpg", data/"work"/"task"/".shiguang2_state.json"]
    for path in disposable + protected:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"12345")
    plan = isolated.client.get("/api/cache").json
    assert plan["bytes"] == 5 * len(disposable)
    result = isolated.client.post("/api/cache", json={"confirm": True, "revision": plan["revision"]}, headers=HEADERS)
    assert result.status_code == 200, result.json
    assert result.json["removed_bytes"] == plan["bytes"] and not result.json["errors"]
    assert result.headers["Clear-Site-Data"] == '"cache"'
    assert all(not p.exists() for p in disposable)
    assert all(p.read_bytes() == b"12345" for p in protected)


def test_cleanup_promotes_newer_dimensions_and_input_identity_before_deleting(isolated):
    folder, infos = photos(isolated)
    job = job_for(folder, infos)
    key = "a" * 64
    stage = dict(cache_key=key, evaluation_id="same", rounds=[], request_meta=[], dimension_round={"dimensions": {"D1": {}}})
    checkpoint = {"v42_stages": {infos[0].path: stage}}
    app.save_ai_checkpoint(str(folder), app._checkpoint_config_for_job(job), infos, checkpoint, job_id=job.job_id)
    work = app.work_dir(str(folder))
    grouper._save_infos_cache(str(work/app.INFOS_CACHE_FILENAME), "tycoon", "standard", False, infos)
    later = copy.deepcopy(stage)
    later["dimension_round"]["dimensions"]["D2"] = {}
    cached = isolated.data/"evaluation_cache"/(key+".json")
    cached.parent.mkdir(); cached.write_text(json.dumps(later))
    plan = isolated.client.get("/api/cache").json
    result = isolated.client.post("/api/cache", json={"confirm": True, "revision": plan["revision"]}, headers=HEADERS)
    assert result.status_code == 200 and not result.json["errors"], result.json
    restored = app._read_job_checkpoint(str(folder), job.job_id)
    assert set(restored["checkpoint"]["v42_stages"][infos[0].path]["dimension_round"]["dimensions"]) == {"D1", "D2"}
    assert cached.exists() and (work/app.INFOS_CACHE_FILENAME).exists()  # 待续任务的分析缓存默认保留。
    assert app._saved_input_infos(job)[infos[0].path]["info"]["phash"] == infos[0].phash


@pytest.mark.parametrize("kind", ["worker", "paused", "rerate", "watermark", "grouping"])
def test_cleanup_rejects_active_operations(isolated, monkeypatch, kind):
    folder, infos = photos(isolated)
    job = job_for(folder, infos)
    if kind == "worker": job.worker_active = True
    if kind == "paused": job.status = "paused"
    if kind == "rerate": job.review_rerate = {"status": "running"}
    if kind == "watermark": monkeypatch.setattr(app, "WATERMARK_JOB", SimpleNamespace(status="running"))
    if kind == "grouping": app._GROUPING["status"] = "running"
    plan = isolated.client.get("/api/cache").json
    assert plan["blocked_reason"]
    assert isolated.client.post("/api/cache", json={"confirm": True, "revision": plan["revision"]}, headers=HEADERS).status_code == 409


def test_cleanup_rejects_stale_plan_and_failed_save_without_deletion(isolated, monkeypatch):
    p = isolated.data/"scores"/"result.json"
    p.parent.mkdir(); p.write_text("old")
    plan = isolated.client.get("/api/cache").json
    p.write_text("new-data")
    assert isolated.client.post("/api/cache", json={"confirm": True, "revision": plan["revision"]}, headers=HEADERS).status_code == 409
    plan = isolated.client.get("/api/cache").json
    monkeypatch.setattr(app, "_preserve_task_caches", lambda: (_ for _ in ()).throw(OSError("磁盘已满")))
    reply = isolated.client.post("/api/cache", json={"confirm": True, "revision": plan["revision"]}, headers=HEADERS)
    assert reply.status_code == 503 and p.read_text() == "new-data" and not app._CACHE_CLEANING


def test_cleanup_never_follows_shared_symlinks_and_reports_changed_files(isolated):
    external = isolated.base/"shared"; external.mkdir()
    original = external/"original.jpg"; original.write_bytes(b"original")
    (isolated.project/"models").symlink_to(external, target_is_directory=True)
    root = isolated.data/"scores"; root.mkdir()
    linked = root/"outside"; linked.symlink_to(external, target_is_directory=True)
    changed = root/"change.json"; changed.write_text("old")
    plan = cache_cleanup.inventory(isolated.data, isolated.project)
    changed.write_text("changed")
    result = cache_cleanup.clear(plan)
    assert original.read_bytes() == b"original" and not linked.is_symlink()
    assert changed.read_text() == "changed" and len(result["errors"]) == 1
    assert result["failed_paths"] == [str(changed)]
    assert any("共享" in notice for notice in result["notices"])


def test_supplement_cancels_and_resumes_only_missing_dimensions(isolated, monkeypatch):
    folder, infos = photos(isolated)
    cache_infos(folder, infos)
    checkpoint = {}
    def stop(info, model, stage, profile=None, **kwargs):
        if kwargs.get("dimension") == "D10":
            raise TaskStopped("cancel")
        return offline_request(info, model, stage, profile, **kwargs)
    monkeypatch.setattr(pipeline, "request", stop)
    token = pipeline.judge.set_task_config(app._llm_config_for_job(None))
    try:
        with pytest.raises(TaskStopped):
            pipeline.score_paths(infos, [infos[0].path], "offline", workers=1,
                checkpoint_cb=lambda k,v:checkpoint.update({k:copy.deepcopy(v)}))
    finally:
        pipeline.judge.reset_task_config(token)
    job = job_for(folder, infos, "done(ai-review)")
    group = app.GroupState(images=[infos[0].path], ai_picked=True)
    state = app.SessionState(folder=str(folder), dry_run=True, mode="rate", groups=[group], tycoon_ai=True, job_id=job.job_id)
    app.SESSIONS[job.job_id] = state
    app.INFOS_BY_JOB[job.job_id] = infos
    app.save_ai_checkpoint(str(folder), app._checkpoint_config_for_job(job), infos, checkpoint, job_id=job.job_id)
    entered, release = threading.Event(), threading.Event()
    calls = []
    def continued(info, model, stage, profile=None, **kwargs):
        calls.append(kwargs.get("dimension"))
        if len(calls) == 1:
            entered.set(); release.wait(5)
        return offline_request(info, model, stage, profile, **kwargs)
    monkeypatch.setattr(pipeline, "request", continued)
    first = isolated.client.post("/api/ai_review/rerate", json={"job_id": job.job_id}, headers=HEADERS)
    assert first.status_code == 202 and entered.wait(2)
    assert isolated.client.post("/api/ai_review/rerate", json={"job_id": job.job_id}, headers=HEADERS).json["duplicate"]
    cancelled = isolated.client.post("/api/ai_review/rerate/cancel", json={"job_id": job.job_id}, headers=HEADERS)
    assert cancelled.json["task"]["cancel_requested"]
    release.set()
    for _ in range(200):
        if not job.worker_active: break
        threading.Event().wait(.01)
    assert job.review_rerate["status"] == "cancelled" and not job.worker_active
    saved = app._read_job_checkpoint(str(folder), job.job_id)["checkpoint"]
    completed_ids = set(saved["v42_stages"][infos[0].path]["dimension_round"]["dimensions"])
    assert len(completed_ids) >= 9
    calls.clear()
    result = isolated.client.post("/api/ai_review/rerate", json={"job_id": job.job_id}, headers=HEADERS)
    assert result.status_code == 202
    for _ in range(400):
        if not job.worker_active: break
        threading.Event().wait(.01)
    assert job.review_rerate["status"] == "done", job.review_rerate
    missing = [d for d in pipeline.contract.DIMENSIONS if d not in completed_ids]
    assert calls[:len(missing)] == missing
    assert calls[len(missing):] == list(pipeline.contract.DIMENSIONS)  # 新一轮独立复核。
    assert group.ai_scores[infos[0].path]["total_score"] == 60
    assert not job.review_rerate["failed"]


def test_completed_score_only_classifies_missing_genre(isolated, monkeypatch):
    folder, infos = photos(isolated)
    path = infos[0].path
    calls, events, checkpoint = [], [], {}
    def classify(info, model, stage, profile=None, **kwargs):
        calls.append(stage)
        assert stage == "classify"
        return offline_request(info, model, stage, profile, **kwargs)
    monkeypatch.setattr(pipeline, "request", classify)
    result = tycoon_pipeline.rerate_paths(infos, [path], "offline", genre_only_paths=[path],
        checkpoint=checkpoint, checkpoint_cb=lambda k,v:checkpoint.update({k:copy.deepcopy(v)}),
        progress_cb=lambda *args:events.append(args))
    assert calls == ["classify"] and result[path]["genre"] == "人像"
    assert "total_score" not in result[path] and "rounds" not in result[path]
    tycoon_pipeline.rerate_paths(infos, [path], "offline", genre_only_paths=[path], checkpoint=checkpoint)
    assert calls == ["classify"]


def test_supplement_endpoint_preserves_formal_score_and_input_identity(isolated):
    folder, infos = photos(isolated)
    job = job_for(folder, infos, "done(ai-review)")
    path = infos[0].path
    original = dict(score_status="scored", total_score=81.5, stars=4,
                    evaluation_id="original", genre="未分类", rounds=[{"saved":True}])
    group = app.GroupState(images=[path], ai_picked=True, ai_scores={path:copy.deepcopy(original)})
    state = app.SessionState(folder=str(folder), dry_run=True, mode="rate", groups=[group], tycoon_ai=True, job_id=job.job_id)
    app.SESSIONS[job.job_id] = state
    app.save_ai_checkpoint(str(folder), app._checkpoint_config_for_job(job), infos, {}, job_id=job.job_id)
    assert app._infos_from_state(state)[0].phash == infos[0].phash
    result = isolated.client.post("/api/ai_review/rerate", json={"job_id":job.job_id}, headers=HEADERS)
    assert result.status_code == 202
    for _ in range(200):
        if not job.worker_active: break
        threading.Event().wait(.01)
    assert job.review_rerate["status"] == "done", job.review_rerate
    assert group.ai_scores[path] == {**original, "genre":"人像", "classification_status":"ready",
                                     "classification_model":"offline", "genre_only":True}
    saved = app._read_job_checkpoint(str(folder), job.job_id)
    assert saved["inputs"][0]["phash"] == infos[0].phash
    assert not app._can_supplement(group, path)


@pytest.mark.parametrize("action", ["stop", "retry", "model"])
def test_supplement_reuses_original_api_popup_without_cancelling_main_task(isolated, monkeypatch, action):
    folder, infos = photos(isolated)
    job = job_for(folder, infos, "done(ai-review)")
    group = app.GroupState(images=[infos[0].path], ai_picked=True)
    state = app.SessionState(folder=str(folder), dry_run=True, mode="rate", groups=[group], tycoon_ai=True, job_id=job.job_id)
    app.SESSIONS[job.job_id] = state
    app.INFOS_BY_JOB[job.job_id] = infos
    from pic_selecter.llm_judge import AuthenticationError
    def rerate(*args, control, **kwargs):
        def call(model):
            if control.generation == 0:
                raise AuthenticationError("模拟密钥失效")
            assert model == ("replacement" if action == "model" else "offline")
        control.invoke(call)
    monkeypatch.setattr(tycoon_pipeline, "rerate_paths", rerate)
    assert isolated.client.post("/api/ai_review/rerate", json={"job_id":job.job_id}, headers=HEADERS).status_code == 202
    for _ in range(200):
        if job.status == "paused": break
        threading.Event().wait(.01)
    assert job.api_error and job.review_rerate["status"] == "paused"
    assert job.paused_at > 0
    response = isolated.client.post("/api/job_decision", json={"job_id":job.job_id, "action":action,
        "model":"replacement", "rate_limit_retries":25}, headers=HEADERS)
    assert response.status_code == 200
    for _ in range(200):
        if not job.worker_active: break
        threading.Event().wait(.01)
    assert job.review_rerate["status"] == ("cancelled" if action == "stop" else "done")
    assert job.status == "done(ai-review)" and not job.cancel_requested and not job.api_error
    assert state.llm_model == ("replacement" if action == "model" else "offline")


def test_supplement_thread_failure_releases_job(isolated, monkeypatch):
    folder, infos = photos(isolated)
    job = job_for(folder, infos, "done(ai-review)")
    app.SESSIONS[job.job_id] = app.SessionState(folder=str(folder), dry_run=True, mode="rate",
        groups=[app.GroupState(images=[infos[0].path], ai_picked=True)], tycoon_ai=True, job_id=job.job_id)
    app.INFOS_BY_JOB[job.job_id] = infos
    def fail():
        raise RuntimeError("模拟线程资源不足")
    monkeypatch.setattr(app.threading, "Thread", lambda **kwargs:SimpleNamespace(start=fail))
    reply = isolated.client.post("/api/ai_review/rerate", json={"job_id":job.job_id}, headers=HEADERS)
    assert reply.status_code == 503 and not job.worker_active
    assert job.review_rerate["status"] == "error"


def test_corrupt_preview_regenerates_online_and_waits_offline(isolated):
    folder, infos = photos(isolated)
    record = photo_cache.ensure(infos[0].path, folder=str(folder))
    Path(record["image_path"]).write_bytes(b"broken")
    assert photo_cache.lookup(infos[0].path) is None
    repaired = photo_cache.ensure(infos[0].path, folder=str(folder))
    with Image.open(repaired["image_path"]) as image:
        assert image.size == (2048, 1024)
    folder.rename(isolated.base/"unplugged")
    Path(repaired["image_path"]).write_bytes(b"broken")
    assert photo_cache.image(infos[0].path) is None


def test_existing_offline_decision_keeps_identity_after_cache_cleanup(isolated):
    folder, infos = photos(isolated)
    path = infos[0].path
    cache_infos(folder, infos)
    group = app.GroupState(images=[path], ai_scores={path:dict(score_status="scored", total_score=80,
        stars=4, evaluation_id="original")})
    state = app.SessionState(folder=str(folder), dry_run=True, mode="rate", groups=[group])
    assert ratings.accept(state, "use_ai", [])["accepted"]
    previous = copy.deepcopy(group.rating_decisions[path])
    folder.rename(isolated.base/"unplugged")
    cache_cleanup.clear(cache_cleanup.inventory(isolated.data, isolated.project))
    result = ratings.accept(state, "selected_backup", [scoring.photo_id(path)])
    assert result["accepted"]
    assert group.rating_decisions[path]["effective_stars"] == 4
    assert group.rating_decisions[path]["is_backup"] is True
    assert group.rating_decisions[path]["file_identities"] == previous["file_identities"]


def test_full_task_runs_offline_then_cleanup_keeps_offline_preview(isolated):
    folder, infos = photos(isolated)
    cache_infos(folder, infos)
    job = job_for(folder, infos, "pending")
    job.mode = "rate"
    app.ACTIVE_JOB, app.JOB = job.job_id, job
    folder.rename(isolated.base / "unplugged")
    app._run_job(job.job_id, str(folder), True, "rate", False, 8, 16, 5, False, "standard", engine="tycoon", llm_model="offline")
    assert job.status == "done(ai-review)", job.error
    assert job.source_offline and app.SESSIONS[job.job_id].groups[0].ai_scores[infos[0].path]["total_score"] == 60
    assert isolated.client.get("/api/ai_review").json["photo_items"][0]["score"]["genre"] == "人像"
    plan = isolated.client.get("/api/cache").json
    assert plan["offline_tasks"] == 1
    assert isolated.client.post("/api/cache", json={"confirm":True, "revision":plan["revision"]}, headers=HEADERS).status_code == 200
    assert photo_cache.lookup(infos[0].path)  # 清理后仍可离线打开照片和继续人工复核。
    # 人工复核可恢复，但原片写入仍需连接磁盘；评分完整保留。
    assert app._read_job_checkpoint(str(folder), job.job_id)["checkpoint"]["v42_stages"][infos[0].path]["result"]["total_score"] == 60


def test_partial_cache_task_analyzes_ready_photos_then_rejoins_without_rescoring(isolated, monkeypatch):
    folder, infos = photos(isolated, 2)
    job = job_for(folder, infos, "pending")
    job.mode = "rate"
    app.ACTIVE_JOB, app.JOB = job.job_id, job
    ensure = photo_cache.ensure
    prepared = []
    def unplug(path, *args, **kwargs):
        record = ensure(path, *args, **kwargs)
        prepared.append(path)
        if len(prepared) == 1:
            folder.rename(isolated.base / "unplugged")
        return record
    monkeypatch.setattr(photo_cache, "ensure", unplug)
    monkeypatch.setattr(pipeline.judge, "group_batch", lambda batch, *args, **kwargs: {"groups":[], "singles":[item["id"] for item in batch]})
    app._run_job(job.job_id, str(folder), True, "rate", False, 8, 16, 5, False, "standard", engine="tycoon", llm_model="offline")
    assert job.status == "interrupted" and job.pending_sources == [infos[1].path], job.error
    checkpoint = app._read_job_checkpoint(str(folder), job.job_id)
    assert checkpoint["checkpoint"]["v42_stages"][infos[0].path]["result"]["total_score"] == 60
    plan = isolated.client.get("/api/cache").json
    cleaned = isolated.client.post("/api/cache", json={"confirm":True,"revision":plan["revision"]}, headers=HEADERS)
    assert cleaned.status_code == 200
    assert app._saved_input_infos(job)[infos[1].path]["info"]["phash"]
    (isolated.base / "unplugged").rename(folder)
    job.resume_checkpoint_id = job.job_id
    calls = []
    def request(info, *args, **kwargs):
        calls.append(info.path)
        return offline_request(info, *args, **kwargs)
    monkeypatch.setattr(pipeline, "request", request)
    app._run_job(job.job_id, str(folder), True, "rate", False, 8, 16, 5, False, "standard", engine="tycoon", llm_model="offline")
    assert job.status == "done(ai-review)" and not job.pending_sources, job.error
    assert set(calls) == {infos[1].path}
    assert sum(len(g.images) for g in app.SESSIONS[job.job_id].groups) == 2
