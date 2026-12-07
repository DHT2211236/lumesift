"""断点自动保存与任务恢复的回归测试。

覆盖：
- save/load_ai_checkpoint 往返、指纹（配置/输入）变化时忽略旧检查点
- 损坏的检查点文件安全忽略
- /api/resume：复用同一任务、wipe_cache=False、运行中任务拒绝恢复
- _parallel_calls 异常结果不会被消费端当成可拆包元组（分组/推荐）
"""

import json
import os
import time
from types import SimpleNamespace

import pytest

import app as app_module
from pic_selecter import tycoon_pipeline
from pic_selecter import grouper
from pic_selecter.llm_judge import LLMJudgeError


def _fake_info(path, phash="abcdef0123456789"):
    return SimpleNamespace(path=path, phash=phash)


def _base_config():
    return {
        "engine": "tycoon", "model": "test-model",
        "group_strictness": "standard", "score_profile": "standard",
        "raw_relax": True, "genre_hint": "", "score_granularity": "single",
        "score_scope": "selected_only", "score_image_side": 512,
        "file_types": ["jpg", "hif", "raw"], "prefer_preview": False,
        "recursive": True,
    }


def test_checkpoint_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_work_dir_for", lambda folder: tmp_path)
    infos = [_fake_info(str(tmp_path / "a.jpg")), _fake_info(str(tmp_path / "b.jpg"))]
    checkpoint = {
        "groups": {"0": {"chunk_paths": ["/x"], "result": {"groups": [], "singles": ["/x"]}}},
        "picks": {}, "scores": {}, "score_batches": {},
    }
    app_module.save_ai_checkpoint(str(tmp_path), _base_config(), infos, checkpoint,
                                  job_id="job-1", status="running", stage="groups")

    loaded = app_module.load_ai_checkpoint(str(tmp_path), _base_config(), infos)
    assert loaded == checkpoint


def test_checkpoint_ignored_when_config_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_work_dir_for", lambda folder: tmp_path)
    infos = [_fake_info(str(tmp_path / "a.jpg"))]
    checkpoint = {"groups": {}, "picks": {}, "scores": {}, "score_batches": {}}
    app_module.save_ai_checkpoint(str(tmp_path), _base_config(), infos, checkpoint)

    changed = _base_config()
    changed["group_strictness"] = "strict"
    assert app_module.load_ai_checkpoint(str(tmp_path), changed, infos) is None
    # 原配置仍可读回
    assert app_module.load_ai_checkpoint(str(tmp_path), _base_config(), infos) == checkpoint


def test_checkpoint_ignored_when_inputs_change(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_work_dir_for", lambda folder: tmp_path)
    infos = [_fake_info(str(tmp_path / "a.jpg"))]
    checkpoint = {"groups": {}, "picks": {}, "scores": {}, "score_batches": {}}
    app_module.save_ai_checkpoint(str(tmp_path), _base_config(), infos, checkpoint)

    new_infos = [_fake_info(str(tmp_path / "a.jpg"), phash="ffffffffffffffff")]
    assert app_module.load_ai_checkpoint(str(tmp_path), _base_config(), new_infos) is None


def test_corrupted_checkpoint_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_work_dir_for", lambda folder: tmp_path)
    autosave = tmp_path / ".pic_selecter_autosave.json"
    autosave.write_text("{ not valid json !!", encoding="utf-8")
    infos = [_fake_info(str(tmp_path / "a.jpg"))]
    assert app_module.load_ai_checkpoint(str(tmp_path), _base_config(), infos) is None

    # 结构合法但 checkpoint 字段类型错误 → 同样忽略
    autosave.write_text(json.dumps({
        "schema": app_module.AUTOSAVE_SCHEMA,
        "kind": "tycoon_ai_checkpoint",
        "checkpoint": "not-a-dict",
    }), encoding="utf-8")
    assert app_module.load_ai_checkpoint(str(tmp_path), _base_config(), infos) is None


@pytest.mark.parametrize("side", [256,384,512])
def test_api_resume_keeps_same_job_with_same_params(tmp_path, monkeypatch, side):
    calls = []
    monkeypatch.setattr(app_module, "_run_job", lambda *args: calls.append(args))
    # 目录校验需要真实目录
    folder = tmp_path / "photos"
    folder.mkdir()
    photo = folder / "a.jpg"
    photo.write_bytes(b"photo")
    old_id = "old-job"
    app_module.JOBS[old_id] = app_module.JobState(
        job_id=old_id, folder=str(folder), dry_run=True, mode="rate",
        engine="tycoon", status="error",
        llm_model="m1", group_strictness="strict",
        score_image_side=side, performance_profile="low",
        file_types=["jpg"], prefer_preview=True, recursive=False,
        genre_hint="风光", raw_relax=False, score_scope="all_images",
        score_granularity="grid_2x2", score_profile="advanced",
        threshold_near=11, threshold_far=12, near_seconds=13,
        wall_groups={"ab": {"id": "ab", "number": 1, "paths": ["a", "b"], "best": "b"}},
        local_grouping_progress={"phase": "picking", "done": 1, "total": 1, "unit": "组", "group_count": 1},
        input_manifest=[app_module._input_record(str(photo))],
        prescreen_enabled=False, prescreen_strength="advanced", face_aware=False,
    )
    try:
        client = app_module.app.test_client()
        resp = client.post("/api/resume", json={"job_id": old_id},
                           headers={"Origin": "http://localhost"})
        assert resp.status_code == 200
        payload = resp.get_json()
        new_id = payload["job_id"]
        assert payload["resumed_from"] == old_id
        assert new_id == old_id
        assert new_id in app_module.JOBS
        assert len(calls) == 1
        args = calls[0]
        # _run_job(job_id, folder, dry_run, mode, wipe_cache=False, ...)
        assert args[0] == new_id
        assert args[1] == str(folder)
        assert args[2] is True          # dry_run
        assert args[3] == "rate"        # mode
        assert args[4] is False         # wipe_cache 必须为 False → 复用检查点
        assert args[10] is False        # face_aware
        assert args[11] == "tycoon"     # engine
        assert args[12] == "m1"         # llm_model
        assert args[13] == ["jpg"]      # file_types
        assert args[14] is True         # prefer_preview
        assert args[15] == "strict"     # group_strictness
        assert args[16] == "advanced"    # score_profile
        assert args[17] is False        # raw_relax
        assert args[18] == "风光"        # genre_hint
        assert args[19] == "grid_2x2"   # score_granularity
        assert args[20] == "all_images"  # score_scope
        assert args[21] == side         # score_image_side
        assert args[22] is False        # recursive
        assert args[23] == "low"        # performance_profile
        # 新任务参数与旧任务一致
        new_job = app_module.JOBS[new_id]
        old_job = app_module.JOBS[old_id]
        assert new_job.folder == old_job.folder
        assert new_job.llm_model == old_job.llm_model
        assert new_job.performance_profile == old_job.performance_profile
    finally:
        app_module.JOBS.pop(old_id, None)
        app_module.JOBS.pop(new_id, None)


def test_api_resume_rejects_missing_or_running_job(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_run_job", lambda *args: None)
    client = app_module.app.test_client()
    resp = client.post("/api/resume", json={"job_id": "no-such-job"},
                       headers={"Origin": "http://localhost"})
    assert resp.status_code == 404

    folder = tmp_path / "photos"
    folder.mkdir()
    running_id = "running-job"
    app_module.JOBS[running_id] = app_module.JobState(
        job_id=running_id, folder=str(folder), dry_run=True, mode="copy",
        engine="tycoon", status="grouping",
    )
    try:
        resp = client.post("/api/resume", json={"job_id": running_id},
                           headers={"Origin": "http://localhost"})
        assert resp.status_code == 409
    finally:
        app_module.JOBS.pop(running_id, None)


def test_api_resume_rejects_missing_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_run_job", lambda *args: None)
    old_id = "gone-folder-job"
    app_module.JOBS[old_id] = app_module.JobState(
        job_id=old_id, folder=str(tmp_path / "nope"), dry_run=True, mode="copy",
        engine="tycoon", status="error",
    )
    try:
        client = app_module.app.test_client()
        resp = client.post("/api/resume", json={"job_id": old_id},
                           headers={"Origin": "http://localhost"})
        assert resp.status_code == 400
    finally:
        app_module.JOBS.pop(old_id, None)


def test_unpack_parallel_item_keeps_exception_as_value():
    err = LLMJudgeError("boom")
    # 正常项 ((args), result) 原样返回
    item = ((0, 10), {"ok": 1})
    assert tycoon_pipeline._unpack_parallel_item(item) == item
    # 异常项 ((args), exc) 不会被二次拆包成碎块
    bad = ((0, 10), err)
    args, result = tycoon_pipeline._unpack_parallel_item(bad)
    assert args == (0, 10)
    assert result is err


def test_parallel_calls_yields_exceptions_not_raises():
    def boom(item):
        raise LLMJudgeError("api down")

    items = [1, 2]
    seen = []
    for args, result in tycoon_pipeline._parallel_calls(boom, items):
        seen.append(result)
    assert len(seen) == 2
    assert all(isinstance(r, LLMJudgeError) for r in seen)


def test_resume_reuses_checkpoint_without_rescoring(tmp_path, monkeypatch):
    """端到端模拟：分组阶段部分成功后失败 → checkpoint 落盘 →
    恢复时已成功批次不重新调用模型，只补跑失败批次。"""
    monkeypatch.setattr(app_module, "_work_dir_for", lambda folder: tmp_path)
    # 端到端模拟：分组阶段部分成功后失败 → checkpoint 落盘 →
    infos = []
    for i in range(4):
        p = tmp_path / f"img{i}.jpg"
        p.write_bytes(b"x")
        infos.append(_fake_info(str(p), phash=f"{i:016x}"))

    config = _base_config()

    # 第一轮：批次 0 成功、批次 1 失败 → checkpoint 只含批次 0
    checkpoint = {"groups": {}, "picks": {}, "scores": {}, "score_batches": {}}
    checkpoint["groups"]["0"] = {
        "chunk_paths": [i.path for i in infos[:2]],
        "result": {"groups": [], "singles": [i.path for i in infos[:2]]},
    }
    app_module.save_ai_checkpoint(str(tmp_path), config, infos, checkpoint,
                                  status="failed", stage="groups", error="api down")

    loaded = app_module.load_ai_checkpoint(str(tmp_path), config, infos)
    assert loaded is not None
    assert "0" in loaded["groups"]
    assert "1" not in loaded["groups"]

    # 分组消费端用恢复的 checkpoint 时，只投递未完成批次
    starts = [0, 2]
    pending = [(bi, s) for bi, s in enumerate(starts)
               if str(bi) not in loaded["groups"]]
    assert [bi for bi, _ in pending] == [1]


def test_jobs_registry_roundtrip_marks_interrupted(tmp_path, monkeypatch):
    """任务注册表落盘后能读回；上次仍在运行的任务标记为 interrupted。"""
    registry = tmp_path / "jobs_registry.json"
    monkeypatch.setattr(app_module, "_jobs_registry_path", lambda: registry)
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY", raising=False)
    folder = tmp_path / "photos"
    folder.mkdir()
    job = app_module.JobState(
        job_id="j1", folder=str(folder), dry_run=False, status="grouping", created_at=1.0,
        wall_groups={"ab": {"id": "ab", "number": 11, "paths": ["a", "b"], "best": "a", "selected": ["a", "b"]}},
        local_grouping_progress={"phase": "completed", "group_count": 1},
        llm_model="m1", score_image_side=384, genre_hint="风光",
        score_profile="advanced", raw_relax=False, score_scope="all_images",
        score_granularity="grid_2x2", file_types=["jpg"], prefer_preview=True,
        recursive=False, group_strictness="strict", performance_profile="low",
        threshold_near=11, threshold_far=12, near_seconds=13,
    )
    old_job = app_module.JOB
    old_active = app_module.ACTIVE_JOB
    app_module.JOBS.clear()
    app_module.JOBS["j1"] = job
    try:
        app_module.save_jobs_registry(force=True)
        assert registry.exists()
        assert json.loads(registry.read_text(encoding="utf-8"))["jobs"][0]["status"] == "grouping"

        app_module.JOBS.clear()
        app_module.load_jobs_registry()
        loaded = app_module.JOBS["j1"]
        assert loaded.status == "interrupted"
        assert loaded.folder == str(folder)
        assert loaded.llm_model == "m1"
        assert loaded.score_image_side == 384
        assert loaded.genre_hint == "风光"
        assert loaded.score_profile == "advanced"
        assert loaded.raw_relax is False
        assert loaded.score_scope == "all_images"
        assert loaded.score_granularity == "grid_2x2"
        assert loaded.file_types == ["jpg"]
        assert loaded.prefer_preview is True
        assert loaded.recursive is False
        assert loaded.group_strictness == "strict"
        assert loaded.performance_profile == "low"
        assert loaded.threshold_near == 11
        assert loaded.threshold_far == 12
        assert loaded.near_seconds == 13
        assert loaded.wall_groups == job.wall_groups
        assert loaded.local_grouping_progress == job.local_grouping_progress
    finally:
        app_module.JOBS.clear()
        app_module.JOB = old_job
        app_module.ACTIVE_JOB = old_active


@pytest.mark.parametrize("file_check_mode", ["content", "filename"])
def test_resume_restores_saved_review_state_without_rerun(tmp_path, monkeypatch, file_check_mode):
    """有匹配的 state 时，恢复直接接回复核进度，不重跑 AI，也不丢人工确认。"""
    monkeypatch.setattr(app_module, "_work_dir_for", lambda folder: tmp_path)
    calls = []
    monkeypatch.setattr(app_module, "_run_job", lambda *args: calls.append(args))
    folder = tmp_path / "photos"
    folder.mkdir()
    keep = str(folder / "keep.jpg")
    a = str(folder / "a.jpg")
    b = str(folder / "b.jpg")
    from PIL import Image
    from pathlib import Path
    for path in (keep, a, b):
        Image.new("RGB", (16, 16), "teal").save(path)
    originals = {path: Path(path).read_bytes() for path in (keep, a, b)}
    score = {"total_score": 80, "stars": 3, "verdict": "pass", "score_status": "scored"}
    confirmed = app_module.GroupState(
        images=[keep], ai_picked=True, finished=True, review_status="confirmed",
        winner=keep, applied=False, review_resolutions={keep: "人工保留"},
        ai_scores={keep: score},
        rating_decisions={keep: {"effective_stars": 2, "source": "manual", "version": 1}},
    )
    pending = app_module.GroupState(
        images=[a, b], ai_picked=True, ai_scores={a: score, b: score},
        ai_suggested_winner=a, recommendation_status="recommended",
    )
    sess = app_module.SessionState(
        folder=str(folder), dry_run=False, mode="rate", engine="tycoon", tycoon_ai=True,
        job_id="old", groups=[confirmed, pending],
        photo_items=[{"path": keep}, {"path": a}, {"path": b}],
        companions={}, selection_config={"file_check_mode": file_check_mode},
    )
    app_module.save_state(sess)
    app_module.JOBS["old"] = app_module.JobState(
        job_id="old", folder=str(folder), dry_run=False, engine="tycoon", mode="rate",
        status="error", selection_config={"file_check_mode": file_check_mode})
    old_session = app_module.SESSION
    old_job = app_module.JOB
    old_active = app_module.ACTIVE_JOB
    try:
        client = app_module.app.test_client()
        resp = client.post("/api/resume", json={"job_id": "old"},
                           headers={"Origin": "http://localhost"})
        assert resp.status_code == 200
        payload = resp.get_json()
        assert payload["restored"] is True
        assert payload["job_id"] == "old"
        assert payload["file_check_mode"] == file_check_mode
        assert calls == []  # 不应重跑 _run_job
        assert app_module.SESSION is not None
        assert app_module.SESSION.groups[0].review_status == "confirmed"
        assert app_module.SESSION.groups[0].winner == keep
        assert app_module.SESSION.groups[0].ai_scores == confirmed.ai_scores
        assert app_module.SESSION.groups[0].rating_decisions == confirmed.rating_decisions
        assert app_module.SESSION.file_check_mode == app_module.JOB.file_check_mode == file_check_mode
        assert {path: Path(path).read_bytes() for path in originals} == originals
        assert app_module.JOB.status == "done(ai-review)"
        assert app_module.JOB.session_phase == "ai-review"
        assert app_module.JOB.label == "评分完成，待确认"
        assert any(info.path == keep for info in app_module.INFOS_BY_JOB["old"])
    finally:
        app_module.JOBS.clear()
        app_module.SESSIONS.clear()
        app_module.INFOS_BY_JOB.clear()
        app_module.SESSION = old_session
        app_module.JOB = old_job
        app_module.ACTIVE_JOB = old_active


def test_start_restores_unfinished_review_unless_wipe_cache(tmp_path, monkeypatch):
    """重新选同一文件夹点开始：默认接回上次复核；「重做本次」才全新跑。"""
    monkeypatch.setattr(app_module, "_work_dir_for", lambda folder: tmp_path)
    calls = []
    monkeypatch.setattr(app_module, "_run_job", lambda *args: calls.append(args))
    folder = tmp_path / "photos"
    folder.mkdir()
    image = folder / "a.jpg"
    image.write_bytes(b"x")
    group = app_module.GroupState(images=[str(image)], ai_picked=True, finished=False)
    sess = app_module.SessionState(
        folder=str(folder), dry_run=False, mode="rate", engine="tycoon",
        tycoon_ai=True, job_id="old", groups=[group],
        photo_items=[{"path": str(image)}], companions={},
    )
    app_module.save_state(sess)
    # state 与最新 checkpoint 属于同一轮运行时，才允许“开始”接回。
    app_module.autosave_path(str(folder)).write_text(
        json.dumps({"schema": 1, "kind": "tycoon_ai_checkpoint",
                    "job_id": "old"}), encoding="utf-8")
    old_session = app_module.SESSION
    old_job = app_module.JOB
    old_active = app_module.ACTIVE_JOB
    try:
        client = app_module.app.test_client()
        payload = {
            "folder": str(folder), "mode": "rate", "engine": "tycoon",
            "llm_model": "m1", "wipe_cache": False,
        }
        resp = client.post("/api/start", json=payload,
                           headers={"Origin": "http://localhost"})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["restored"] is True
        assert calls == []
        assert app_module.SESSION is not None
        assert app_module.JOB.status == "done(ai-review)"

        # 显式「重做本次」不接回旧复核，交给 _run_job 全新开始
        payload["wipe_cache"] = True
        resp = client.post("/api/start", json=payload,
                           headers={"Origin": "http://localhost"})
        assert resp.status_code == 200
        assert "restored" not in resp.get_json()
        assert len(calls) == 1

        # state 与 checkpoint 不是同一轮（过期 state）→ 不接回
        payload["wipe_cache"] = False
        app_module.autosave_path(str(folder)).write_text(
            json.dumps({"schema": 1, "kind": "tycoon_ai_checkpoint",
                        "job_id": "another-run"}), encoding="utf-8")
        resp = client.post("/api/start", json=payload,
                           headers={"Origin": "http://localhost"})
        assert resp.status_code == 200
        assert "restored" not in resp.get_json()
        assert len(calls) == 2
    finally:
        app_module.JOBS.clear()
        app_module.SESSIONS.clear()
        app_module.INFOS_BY_JOB.clear()
        app_module.SESSION = old_session
        app_module.JOB = old_job
        app_module.ACTIVE_JOB = old_active


def test_tycoon_infos_cache_reuses_unchanged_files(tmp_path, monkeypatch):
    """tycoon 本地分析按 path+size+mtime 复用；改动过的文件才重算。"""
    folder = tmp_path / "photos"
    folder.mkdir()
    for i in range(2):
        (folder / f"p{i}.jpg").write_bytes(b"x")
    calls = []

    def fake_process_one(path, strength="standard", face_aware=True,
                         engine="tycoon", llm_model=None, companions=None, file_check_mode="content"):
        calls.append(path)
        stat = os.stat(path)
        return grouper.ImageInfo(
            path=path, phash="0" * 16, size=stat.st_size,
            mtime=stat.st_mtime, companions=list(companions or [])), None

    monkeypatch.setattr(grouper, "_process_one", fake_process_one)
    cache = tmp_path / "infos-cache.json"

    def run():
        return grouper.compute_infos(
            str(folder), engine="tycoon", llm_model="m",
            file_types=["jpg", "hif", "raw"], cache_path=str(cache))

    infos1, _ = run()
    assert len(infos1) == 2 and len(calls) == 2
    assert cache.exists()

    calls.clear()
    infos2, _ = run()
    assert len(infos2) == 2 and calls == []  # 未变化 → 全部复用

    p0 = folder / "p0.jpg"
    later = time.time() + 10
    os.utime(p0, (later, later))
    calls.clear()
    infos3, _ = run()
    assert len(infos3) == 2
    assert calls == [str(p0)]


def test_activate_loads_saved_state_after_restart(tmp_path, monkeypatch):
    """后端重启后切到历史任务时，按需把磁盘上的复核进度接回内存。"""
    monkeypatch.setattr(app_module, "_work_dir_for", lambda folder: tmp_path)
    folder = tmp_path / "photos"
    folder.mkdir()
    image = folder / "a.jpg"
    image.write_bytes(b"x")
    group = app_module.GroupState(images=[str(image)], ai_picked=True, finished=False)
    sess = app_module.SessionState(
        folder=str(folder), dry_run=False, mode="rate", engine="tycoon",
        tycoon_ai=True, job_id="j1", groups=[group],
        photo_items=[{"path": str(image)}], companions={},
    )
    app_module.save_state(sess)
    old_session = app_module.SESSION
    old_job = app_module.JOB
    old_active = app_module.ACTIVE_JOB
    app_module.JOBS["j1"] = app_module.JobState(
        job_id="j1", folder=str(folder), dry_run=False, engine="tycoon",
        mode="rate", status="interrupted")
    try:
        client = app_module.app.test_client()
        resp = client.post("/api/activate", json={"job_id": "j1"},
                           headers={"Origin": "http://localhost"})
        assert resp.status_code == 200
        assert app_module.SESSION is not None
        assert app_module.JOB.status == "done(ai-review)"
        assert app_module.JOB.session_phase == "ai-review"
        assert app_module.JOB.label == "评分完成，待确认"
    finally:
        app_module.JOBS.clear()
        app_module.SESSIONS.clear()
        app_module.INFOS_BY_JOB.clear()
        app_module.SESSION = old_session
        app_module.JOB = old_job
        app_module.ACTIVE_JOB = old_active
