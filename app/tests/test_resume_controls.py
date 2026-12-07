"""取消、同任务恢复及输入边界；全部离线，不访问真实照片或模型。"""
import copy
import json
from types import SimpleNamespace

import pytest

import app as server
from pic_selecter import grouper, llm_runtime, tycoon_pipeline
from pic_selecter import llm_config, llm_judge


@pytest.fixture
def setup_job(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_work_dir_for", lambda folder: tmp_path / "state")
    monkeypatch.setattr(server, "_jobs_registry_path", lambda: tmp_path / "registry.json")
    for key in ("JOBS", "SESSIONS", "INFOS_BY_JOB", "_JOB_LOGS"):
        monkeypatch.setattr(server, key, {})
    for key in ("JOB", "SESSION", "ACTIVE_JOB", "LAST_INFOS"):
        monkeypatch.setattr(server, key, None)
    photo = tmp_path / "one.jpg"
    photo.write_bytes(b"original")
    info = SimpleNamespace(path=str(photo), phash="1234", companions=[])
    job = server.JobState(folder=str(tmp_path), job_id="same-job", dry_run=True,
        engine="tycoon", status="cancelled", llm_model="old-model", created_at=1,
        llm_provider="custom", llm_base_url="https://offline.invalid/v1",
        input_manifest=[server._input_record(str(photo))], ai_stage="grouping", checkpoint_completed=1)
    server.JOB = server.JOBS[job.job_id] = job
    server.ACTIVE_JOB = job.job_id
    checkpoint = {"groups":{"0":{"chunk_paths":[str(photo)], "result":{"groups":[],"singles":[str(photo)],"source_model":"old-model"}}},
                  "picks":{},"scores":{},"score_batches":{}}
    server.save_ai_checkpoint(job.folder, server._checkpoint_config_for_job(job), [info], checkpoint,
                              job_id=job.job_id, status="cancelled")
    starts = []
    monkeypatch.setattr(server.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: starts.append(kw)))
    return job, info, checkpoint, starts


def post(payload, endpoint="/api/resume"):
    return server.app.test_client().post(endpoint, json=payload, headers={"Origin":"http://localhost"})


@pytest.fixture
def switched_config(setup_job, monkeypatch, tmp_path):
    job, info, checkpoint, starts = setup_job
    monkeypatch.setattr(llm_config, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(llm_config, "CONFIG_FILE", tmp_path / "config" / "provider.json")
    monkeypatch.setattr(llm_config, "KEYS_FILE", tmp_path / "config" / "keys.json")
    monkeypatch.setenv("PIC_SELECTER_LLM_PROVIDER", "custom")
    monkeypatch.setenv("ARK_BASE_URL", "https://new.invalid/v1")
    monkeypatch.setenv("ARK_API_KEY", "new-test-key")
    llm_config.persist("custom", "https://new.invalid/v1", "new-test-key", "new-model")
    job.llm_api_key = "old-test-key"
    calls = []
    def models(config, **kwargs):
        calls.append(dict(config))
        return [{"id": "new-model" if config["base_url"] == "https://new.invalid/v1" else "old-model", "vision": "supported"},
                {"id": "same-model-id", "vision": "supported"}]
    monkeypatch.setattr(server, "_submitted_models", models)
    return job, info, checkpoint, starts, calls


def resume_choices(job):
    response = server.app.test_client().get("/api/resume_models", query_string={"job_id": job.job_id})
    assert response.status_code == 200
    return {s["source"]: s for s in response.json["sources"]}


def test_resume_catalogues_keep_current_and_original_configs_distinct(switched_config):
    job, _, _, starts, calls = switched_config
    sources = resume_choices(job)
    assert sources["current"]["model"] == "new-model"
    assert sources["original"]["model"] == "old-model"
    assert calls[0]["api_key"] == "new-test-key" and calls[1]["api_key"] == "old-test-key"
    assert job.llm_base_url == "https://offline.invalid/v1" and job.llm_model == "old-model"
    assert not starts and not job.resume_history
    assert "test-key" not in json.dumps(sources)
    # 首页已选择但尚未设为默认的可用型号，也应正确成为本次恢复默认值。
    r = server.app.test_client().get("/api/resume_models", query_string={"job_id": job.job_id, "source": "current", "current_model": "same-model-id"})
    assert len(r.json["sources"]) == 1 and r.json["sources"][0]["model"] == "same-model-id"


def test_resume_switches_complete_snapshot_and_preserves_original_checkpoint(switched_config):
    job, info, checkpoint, starts, _ = switched_config
    source_config = server._checkpoint_config_for_job(job)
    sources = resume_choices(job)
    before = server.job_checkpoint_path(job.folder, job.job_id).read_bytes()
    r = post({"job_id": job.job_id, "model": "new-model", "config_source": "current", "config_revision": sources["current"]["revision"]})
    assert r.status_code == 200 and len(starts) == 1
    assert job.llm_base_url == "https://new.invalid/v1" and job.llm_api_key == "new-test-key" and job.llm_model == "new-model"
    assert job.resume_source_config == source_config
    assert job.resume_history[-1]["from_base_url"] == "https://offline.invalid/v1"
    assert job.resume_history[-1]["base_url"] == "https://new.invalid/v1"
    assert server.job_checkpoint_path(job.folder, job.job_id).read_bytes() == before
    target_config = server._checkpoint_config_for_job(job)
    assert server.load_ai_checkpoint(job.folder, target_config, [info], job_id=job.job_id) is None
    restored = server.load_ai_checkpoint(job.folder, target_config, [info], job_id=job.job_id, source_config=job.resume_source_config)
    assert restored["groups"] == checkpoint["groups"]
    assert server._resume_plan(job)["can_resume"]
    assert "test-key" not in json.dumps(server._job_to_registry(job))


def test_resume_can_explicitly_keep_original_snapshot(switched_config):
    job, _, _, starts, _ = switched_config
    original = resume_choices(job)["original"]
    r = post({"job_id": job.job_id, "model": "same-model-id", "config_source": "original", "config_revision": original["revision"]})
    assert r.status_code == 200 and len(starts) == 1
    assert job.llm_base_url == "https://offline.invalid/v1" and job.llm_api_key == "old-test-key"
    assert job.llm_model == "same-model-id"


def test_resume_changes_provider_in_addition_to_model_endpoint_and_key(switched_config):
    job, info, checkpoint, starts, _ = switched_config
    job.llm_provider = "zhipu"
    job.llm_base_url = llm_config.PROVIDERS["zhipu"]["base_url"]
    server.save_ai_checkpoint(job.folder, server._checkpoint_config_for_job(job), [info], checkpoint, job_id=job.job_id)
    current = resume_choices(job)["current"]
    response = post({"job_id": job.job_id, "model": "new-model", "config_source": "current", "config_revision": current["revision"]})
    assert response.status_code == 200 and starts
    assert job.llm_provider == "custom" and job.llm_api_key == "new-test-key"
    assert job.resume_history[-1]["from_provider"] == "zhipu"
    assert job.resume_history[-1]["provider"] == "custom"
    assert server.load_ai_checkpoint(job.folder, server._checkpoint_config_for_job(job), [info], job_id=job.job_id,
                                     source_config=job.resume_source_config)["groups"] == checkpoint["groups"]


def test_stale_resume_revision_cannot_start_with_changed_credentials(switched_config, monkeypatch):
    job, _, _, starts, calls = switched_config
    current = resume_choices(job)["current"]
    monkeypatch.setenv("ARK_API_KEY", "rotated-test-key")
    r = post({"job_id": job.job_id, "model": "new-model", "config_source": "current", "config_revision": current["revision"]})
    assert r.status_code == 409 and r.json["config_changed"]
    assert len(calls) == 2 and not starts and not job.resume_history
    assert job.llm_model == "old-model" and job.llm_api_key == "old-test-key"


def test_model_cannot_be_paired_with_the_wrong_endpoint(switched_config):
    job, _, _, starts, _ = switched_config
    current = resume_choices(job)["current"]
    r = post({"job_id": job.job_id, "model": "old-model", "config_source": "current", "config_revision": current["revision"]})
    assert r.status_code == 400 and "可用目录" in r.json["error"]
    assert not starts and not job.resume_history


def test_catalogue_errors_are_visible_redacted_and_scoped(switched_config, monkeypatch):
    job, _, _, starts, _ = switched_config
    original = server._submitted_models
    def models(config, **kwargs):
        if config["base_url"] == "https://offline.invalid/v1":
            raise ValueError("old-test-key 无权限")
        return original(config, **kwargs)
    monkeypatch.setattr(server, "_submitted_models", models)
    sources = resume_choices(job)
    assert sources["current"]["model"] == "new-model"
    assert "无权限" in sources["original"]["error"]
    assert "old-test-key" not in json.dumps(sources)
    assert not starts


def test_resume_progress_does_not_count_stage_entries_as_formal_scores(setup_job):
    job, info, checkpoint, _ = setup_job
    checkpoint["v42_stages"] = {"empty": {}, "classified": {"classifications": [{"photo_id": "p"}], "profile": {"classification_status": "ready"}},
        "pending": {"classifications": [{"photo_id": "q"}], "profile": {"classification_status": "ready"}, "result": {"score_status": "needs_review", "total_score": None}},
        "scored": {"result": {"score_status": "scored", "status": "final", "total_score": 82.0}}}
    server.save_ai_checkpoint(job.folder, server._checkpoint_config_for_job(job), [info], checkpoint, job_id=job.job_id)
    progress = server.app.test_client().get("/api/resume_info", query_string={"job_id": job.job_id}).json["progress"]
    assert progress["v42_stages"] == 4 and progress["classified"] == 2 and progress["scored"] == 1


def test_explicit_config_transfer_still_checks_input_and_group_settings(switched_config):
    job, info, _, _, _ = switched_config
    source = server._checkpoint_config_for_job(job)
    target = {**source, "base_url": "https://new.invalid/v1"}
    assert server.load_ai_checkpoint(job.folder, {**target, "group_strictness": "changed"}, [info], job_id=job.job_id, source_config=source) is None
    assert server.load_ai_checkpoint(job.folder, target, [SimpleNamespace(path=info.path, phash="changed")], job_id=job.job_id, source_config=source) is None


def test_config_rotation_during_catalogue_check_is_rejected_before_mutating_job(switched_config, monkeypatch):
    job, _, _, starts, _ = switched_config
    current = resume_choices(job)["current"]
    catalog = server._submitted_models
    def changed(config, **kwargs):
        result = catalog(config, **kwargs)
        monkeypatch.setenv("ARK_API_KEY", "rotated-test-key")
        return result
    monkeypatch.setattr(server, "_submitted_models", changed)
    r = post({"job_id": job.job_id, "model": "new-model", "config_source": "current", "config_revision": current["revision"]})
    assert r.status_code == 409 and r.json["config_changed"]
    assert not starts and not job.resume_history and job.llm_api_key == "old-test-key"


def test_pending_config_transfer_survives_registry_reload(switched_config, monkeypatch):
    job, info, checkpoint, starts, _ = switched_config
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    current = resume_choices(job)["current"]
    r = post({"job_id": job.job_id, "model": "new-model", "config_source": "current", "config_revision": current["revision"]})
    assert r.status_code == 200
    server.JOBS = {}
    server.JOB = server.ACTIVE_JOB = None
    server.load_jobs_registry()
    restored = server.JOBS[job.job_id]
    assert restored.llm_base_url == "https://new.invalid/v1" and not restored.worker_active
    assert restored.resume_source_config["base_url"] == "https://offline.invalid/v1"
    assert server._resume_plan(restored)["can_resume"]
    assert len(starts) == 1


@pytest.mark.parametrize("source", [[], {}, "unknown"])
def test_invalid_resume_source_is_rejected(setup_job, source):
    job, _, _, starts = setup_job
    assert post({"job_id": job.job_id, "config_source": source}).status_code == 400
    assert not starts


def test_worker_uses_new_provider_snapshot_and_saves_reused_checkpoint(switched_config, monkeypatch):
    job, info, checkpoint, _, _ = switched_config
    current = resume_choices(job)["current"]
    assert post({"job_id": job.job_id, "model": "new-model", "config_source": "current", "config_revision": current["revision"]}).status_code == 200
    monkeypatch.setattr(server, "setup_logger", lambda folder: None)
    monkeypatch.setattr(server, "_require_engine", lambda engine: None)
    monkeypatch.setattr(server, "_open_job_log", lambda *args: None)
    monkeypatch.setattr(grouper, "compute_infos", lambda *args, **kwargs: ([info], []))
    monkeypatch.setattr(server, "_prepare_photo_items", lambda *args, **kwargs: [])
    def run(infos, **kwargs):
        config = llm_judge.active_config()
        assert config["base_url"] == "https://new.invalid/v1" and config["api_key"] == "new-test-key"
        assert kwargs["model"] == "new-model"
        assert kwargs["checkpoint"]["groups"] == checkpoint["groups"]
        assert kwargs["checkpoint"]["resume_successful_stages"]
        post({"job_id": job.job_id}, "/api/cancel_job")
        raise tycoon_pipeline.TycoonCancel()
    monkeypatch.setattr(tycoon_pipeline, "run_tycoon_pipeline", run)
    server._run_job(job.job_id, job.folder, True, "copy", False, 12, 24, 5, True, "standard", False, "tycoon", job.llm_model, ["jpg", "hif", "raw"])
    saved = server._read_job_checkpoint(job.folder, job.job_id)
    assert saved["base_url"] == "https://new.invalid/v1" and saved["model"] == "new-model"
    assert saved["checkpoint"]["groups"] == checkpoint["groups"]
    assert job.status == "cancelled" and not job.worker_active
    assert server._resume_plan(job)["can_resume"]


def test_resume_restores_scoring_before_worker_starts(setup_job):
    job, info, checkpoint, starts = setup_job
    checkpoint["v42_stages"] = {info.path: {
        "profile":{"classification_status":"ready"},
        "rounds":[{"observation":"saved"}],
        "result":{"score_status":"needs_review", "total_score":None, "provisional_score":73.2}}}
    server.save_ai_checkpoint(job.folder, server._checkpoint_config_for_job(job), [info], checkpoint, job_id=job.job_id)
    assert post({"job_id":job.job_id}).status_code == 200
    assert len(starts) == 1 and job.status == "pending"
    payload = server.app.test_client().get("/api/job").json
    assert payload["ai_stage"] == "scoring" and payload["ai_done"] == payload["ai_total"] == 1
    assert payload["scoring_progress"] == {"classified":1,"processed":1,"provisional":1,"scored":0,"targets":1,"retrying":0}
    assert payload["score_events"][0]["path"] == info.path
    assert payload["score_events"][0]["ai"]["provisional_score"] == 73.2
    assert "继续照片评分" in payload["label"]


def test_explicit_restart_does_not_display_old_scoring_progress(setup_job):
    job, _, _, starts = setup_job
    job.ai_stage, job.ai_done, job.ai_total = "scoring", 11, 226
    job.scoring_progress = {"classified":197,"processed":11,"scored":0,"targets":226}
    assert post({"job_id":job.job_id, "restart":True}).status_code == 200
    assert starts and job.ai_stage == "" and job.ai_done == job.ai_total == 0
    assert job.scoring_progress == {}


@pytest.mark.parametrize("pending_grouping", [False, True])
def test_resumed_scoring_ignores_complete_group_replay_but_exposes_missing_batches(setup_job, monkeypatch, pending_grouping):
    job, info, checkpoint, _ = setup_job
    checkpoint["v42_stages"] = {info.path:{"profile":{"classification_status":"ready"},"rounds":[],"result":None}}
    server.save_ai_checkpoint(job.folder, server._checkpoint_config_for_job(job), [info], checkpoint, job_id=job.job_id)
    assert post({"job_id":job.job_id}).status_code == 200
    monkeypatch.setattr(server,"setup_logger",lambda *a:None)
    monkeypatch.setattr(server,"_require_engine",lambda *a:None)
    monkeypatch.setattr(server,"_open_job_log",lambda *a:None)
    monkeypatch.setattr(grouper,"compute_infos",lambda *a,**kw:([info],[]))
    monkeypatch.setattr(server,"_prepare_photo_items",lambda *a,**kw:[])
    def run(infos, **kwargs):
        assert job.ai_stage == "scoring" and job.ai_done == 0 and job.ai_total == 1
        assert job.checkpoint_stage == "scoring" and job.checkpoint_unit == "张"
        kwargs["progress_cb"]("grouping", 35,35,"已恢复35/35批")
        assert job.ai_stage == "scoring" and job.ai_total == 1 and job.ai_done == 0
        kwargs["progress_cb"]("picking", 3,5,"已恢复组内推荐",{"progress_only":True})
        assert job.ai_stage == "scoring" and job.ai_total == 1
        if pending_grouping:
            kwargs["progress_cb"]("grouping",34,35,"还需补充分组1批")
            assert job.ai_stage == "scoring" and job.ai_done == 0 and job.ai_total == 1
            assert "补充分组" in job.label
        else:
            kwargs["progress_cb"]("scoring",0,1,"继续评分",{"progress_only":True})
            assert job.ai_stage == "scoring" and job.ai_total == 1
        post({"job_id":job.job_id},"/api/cancel_job")
        raise tycoon_pipeline.TycoonCancel()
    monkeypatch.setattr(tycoon_pipeline,"run_tycoon_pipeline",run)
    server._run_job(job.job_id,job.folder,True,"copy",False,12,24,5,True,"standard",False,
                    "tycoon",job.llm_model,["jpg","hif","raw"])
    assert job.status == "cancelled"


def test_resume_same_record_model_change_and_duplicate_protection(setup_job):
    job, info, checkpoint, starts = setup_job
    assert server.app.test_client().get("/api/resume_info",query_string={"job_id":job.job_id}).json["can_resume"]
    response = post({"job_id":job.job_id,"model":"new-model"})
    assert response.status_code == 200 and response.json["job_id"] == job.job_id
    assert len(server.JOBS) == len(starts) == 1
    assert job.resume_history[-1]["from_model"] == "old-model"
    assert job.resume_history[-1]["model"] == "new-model"
    assert not job.cancel_requested and job.worker_active
    assert post({"job_id":job.job_id}).status_code == 409
    loaded = server.load_ai_checkpoint(job.folder,server._checkpoint_config_for_job(job),[info],job_id=job.job_id)
    assert loaded == checkpoint and loaded["groups"]["0"]["result"]["source_model"] == "old-model"


def test_cancel_then_resume_repeatedly_keeps_one_record(setup_job):
    job, _, _, starts = setup_job
    for _ in range(3):
        assert post({"job_id":job.job_id}).status_code == 200
        control = llm_runtime.TaskControl(job.llm_model)
        control.paused = True
        job.request_control = control
        assert post({"job_id":job.job_id},"/api/cancel_job").status_code == 200
        assert control.stopped and not control.paused
        assert post({"job_id":job.job_id}).status_code == 409  # 旧线程仍在收尾
        job.worker_active = False
    assert len(server.JOBS) == 1 and len(starts) == 3 and len(job.resume_history) == 3


@pytest.mark.parametrize("damage",["missing","invalid_json","wrong_schema","wrong_job","modified","deleted"])
def test_invalid_checkpoint_never_silently_restarts(setup_job,damage):
    job, info, _, starts = setup_job
    path = server.job_checkpoint_path(job.folder,job.job_id)
    if damage == "missing":
        path.unlink()
        server.autosave_path(job.folder).unlink()
    elif damage == "invalid_json":
        path.write_text("{broken")
    elif damage in {"wrong_schema","wrong_job"}:
        data = json.loads(path.read_text())
        data["schema" if damage == "wrong_schema" else "job_id"] = "bad"
        path.write_text(json.dumps(data))
    elif damage == "modified":
        from pathlib import Path
        Path(info.path).write_bytes(b"changed-file")
    elif damage == "deleted":
        from pathlib import Path
        Path(info.path).unlink()
    response = post({"job_id":job.job_id})
    assert response.status_code == 409 and response.json["restart_required"]
    assert not starts and not job.worker_active and not job.resume_history
    job.wall_groups = {"old": {"number": 1, "paths": [info.path]}}
    job.local_grouping_progress = {"phase": "completed", "done": 1}
    assert post({"job_id":job.job_id,"restart":True}).status_code == 200
    assert starts[0]["args"][4] is False  # 不删除缓存、原片或结果
    assert job.restart_requested
    assert job.wall_groups == {} and job.local_grouping_progress == {}


def test_new_photos_do_not_change_original_task_manifest(setup_job,tmp_path):
    job, _, _, _ = setup_job
    original = copy.deepcopy(job.input_manifest)
    (tmp_path / "new.jpg").write_bytes(b"new-photo")
    assert post({"job_id":job.job_id}).status_code == 200
    assert job.input_manifest == original and len(job.input_manifest) == 1


def test_missing_original_manifest_does_not_expand_to_new_files(setup_job):
    job, _, _, starts = setup_job
    job.input_manifest=None
    data=server._read_job_checkpoint(job.folder,job.job_id)
    data.pop("inputs")
    server.job_checkpoint_path(job.folder,job.job_id).write_text(json.dumps(data))
    response=post({"job_id":job.job_id,"restart":True})
    assert response.status_code==409 and not starts
    assert "照片清单缺失" in response.json["error"]


def test_reload_restores_manifest_history_progress_without_starting(setup_job,monkeypatch):
    job, _, _, starts = setup_job
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    assert post({"job_id":job.job_id}).status_code == 200
    server.JOBS = {}
    server.JOB = server.ACTIVE_JOB = None
    server.load_jobs_registry()
    restored = server.JOBS[job.job_id]
    assert restored.status == "interrupted" and not restored.worker_active
    assert restored.input_manifest == job.input_manifest
    assert restored.resume_history == job.resume_history
    assert restored.ai_stage == "grouping" and restored.checkpoint_completed == 1
    assert len(starts) == 1  # 读回注册表没有自动启动


def test_legacy_registry_progress_is_hydrated_from_checkpoint(setup_job,monkeypatch):
    job, _, _, starts = setup_job
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    job.checkpoint_unit=""
    job.checkpoint_completed=99  # 历史版本按字段计数导致虚高
    server.save_jobs_registry(force=True)
    server.JOBS={}
    server.JOB=server.ACTIVE_JOB=None
    server.load_jobs_registry()
    restored=server.JOBS[job.job_id]
    assert restored.checkpoint_completed==1 and restored.checkpoint_unit=="项"
    assert not starts


def test_job_specific_checkpoint_survives_another_task_in_same_folder(setup_job):
    job, info, checkpoint, _ = setup_job
    server.save_ai_checkpoint(job.folder, server._checkpoint_config_for_job(job), [info], {}, job_id="another")
    assert server.load_ai_checkpoint(job.folder,server._checkpoint_config_for_job(job),[info],job_id=job.job_id) == checkpoint


def test_saved_manual_review_is_kept_even_when_model_changes(setup_job,monkeypatch):
    job, info, _, starts = setup_job
    group = server.GroupState(images=[info.path],winner=info.path,finished=True,review_status="confirmed")
    saved = server.SessionState(folder=job.folder,dry_run=True,job_id=job.job_id,engine="tycoon",tycoon_ai=True,groups=[group])
    monkeypatch.setattr(server,"load_state",lambda folder, job_id="":saved)
    response = post({"job_id":job.job_id,"model":"new-model"})
    assert response.status_code == 200 and response.json["restored"]
    assert not starts and server.SESSION.groups[0].review_status == "confirmed"


def test_explicit_file_pairs_exclude_new_photos(tmp_path,monkeypatch):
    from PIL import Image
    paths = [tmp_path / "original.jpg",tmp_path / "new.jpg"]
    for path in paths:
        Image.new("RGB",(24,24),"red").save(path)
    infos,_ = grouper.compute_infos(str(tmp_path),engine="tycoon",file_pairs=[(str(paths[0]),[])],face_aware=False)
    assert [info.path for info in infos] == [str(paths[0])]


def test_cancel_wakes_paused_request_without_starting_new_request(setup_job):
    job, _, _, _ = setup_job
    control = llm_runtime.TaskControl("model")
    control.paused = True
    job.status,job.worker_active,job.request_control = "paused",True,control
    assert post({"job_id":job.job_id},"/api/cancel_job").status_code == 200
    with pytest.raises(llm_runtime.TaskStopped):
        control.gate()
    payload = server.app.test_client().get("/api/jobs").json["jobs"][0]
    assert payload["worker_active"] and not payload["deletable"]


def test_worker_reuses_checkpoint_and_forces_save_before_resume_is_allowed(setup_job,monkeypatch):
    job, info, checkpoint, _ = setup_job
    job.worker_active = True
    job.cancel_requested = False
    job.resume_checkpoint_id = job.job_id
    monkeypatch.setattr(server,"setup_logger",lambda folder:None)
    monkeypatch.setattr(server,"_require_engine",lambda engine:None)
    monkeypatch.setattr(server,"_open_job_log",lambda *a:None)
    seen = []
    def compute(*args,**kwargs):
        seen.append(kwargs["file_pairs"])
        return [info],[]
    monkeypatch.setattr(grouper,"compute_infos",compute)
    monkeypatch.setattr(server,"_prepare_photo_items",lambda *a,**kw:[])
    def run(infos,**kwargs):
        assert kwargs["checkpoint"]["groups"] == checkpoint["groups"]
        assert kwargs["checkpoint"]["resume_successful_stages"]
        groups = copy.deepcopy(checkpoint["groups"])
        groups["1"] = {"chunk_paths":[info.path],"result":{"groups":[],"singles":[info.path]}}
        kwargs["checkpoint_cb"]("groups",groups)
        post({"job_id":job.job_id},"/api/cancel_job")
        assert job.worker_active
        raise tycoon_pipeline.TycoonCancel()
    monkeypatch.setattr(tycoon_pipeline,"run_tycoon_pipeline",run)
    server._run_job(job.job_id,job.folder,True,"copy",False,12,24,5,True,"standard",False,
                    "tycoon",job.llm_model,["jpg","hif","raw"])
    assert seen == [[(info.path,[])]]
    assert job.status == "cancelled" and not job.worker_active and job.label == "已取消"
    saved = server._read_job_checkpoint(job.folder,job.job_id)
    assert saved["status"] == "已取消" and len(saved["checkpoint"]["groups"]) == 2
    assert server._resume_plan(job)["can_resume"]


@pytest.mark.parametrize("field,value", [("score_profile", "advanced"), ("raw_relax", False),
    ("genre_hint", "portrait"), ("score_scope", "selected_only")])
def test_score_setting_change_keeps_group_and_pick_progress(setup_job, field, value):
    job, info, checkpoint, _ = setup_job
    checkpoint.update(picks={"1": {"best": info.path}}, scores={info.path: {}},
        score_batches={"0": {}}, v42_stages={info.path: {}}, group_reviews={"review": {}})
    config = server._checkpoint_config_for_job(job)
    if config[field] == value:
        value = "all_images" if field == "score_scope" else not value
    server.save_ai_checkpoint(job.folder, config, [info], checkpoint, job_id=job.job_id)
    diagnostics = []
    loaded = server.load_ai_checkpoint(job.folder, dict(config, **{field: value}), [info],
        job_id=job.job_id, diagnostics=diagnostics)
    assert loaded["groups"] == checkpoint["groups"] and loaded["picks"] == checkpoint["picks"]
    assert loaded["group_reviews"] == checkpoint["group_reviews"]
    assert not any(k in loaded for k in ("scores", "score_batches", "v42_stages"))
    assert "仅重新评分" in diagnostics[-1]
    assert server._read_job_checkpoint(job.folder, job.job_id)["checkpoint"] == checkpoint


@pytest.mark.parametrize("field", ["provider", "base_url", "group_strictness"])
def test_group_or_provider_setting_change_requires_confirmation(setup_job, field):
    job, info, _, _ = setup_job
    config = server._checkpoint_config_for_job(job)
    diagnostics = []
    assert server.load_ai_checkpoint(job.folder, dict(config, **{field: "different"}), [info],
        job_id=job.job_id, diagnostics=diagnostics) is None
    assert "不兼容" in diagnostics[-1]


@pytest.mark.parametrize("damage", ["json", "bucket", "missing"])
def test_previous_checkpoint_recovers_corrupt_or_missing_current(setup_job, damage):
    job, info, checkpoint, _ = setup_job
    config = server._checkpoint_config_for_job(job)
    server.save_ai_checkpoint(job.folder, config, [info], checkpoint, job_id=job.job_id)
    path = server.job_checkpoint_path(job.folder, job.job_id)
    assert json.loads(path.with_suffix(".previous.json").read_text())["checkpoint"] == checkpoint
    if damage == "missing":
        path.unlink()
        # 通用文件已属于另一任务，仍应优先使用专属上一份。
        server.save_ai_checkpoint(job.folder, config, [info], {}, job_id="another")
    elif damage == "bucket":
        data = json.loads(path.read_text())
        data["checkpoint"]["groups"] = []
        path.write_text(json.dumps(data))
    else:
        path.write_text("{broken")
    assert server.load_ai_checkpoint(job.folder, config, [info], job_id=job.job_id) == checkpoint
    assert server._resume_plan(job)["can_resume"]


def test_corrupt_checkpoint_does_not_overwrite_valid_previous(setup_job):
    job, info, checkpoint, _ = setup_job
    config = server._checkpoint_config_for_job(job)
    server.save_ai_checkpoint(job.folder, config, [info], checkpoint, job_id=job.job_id)
    path = server.job_checkpoint_path(job.folder, job.job_id)
    previous_bytes = path.with_suffix(".previous.json").read_bytes()
    path.write_text("{broken")
    server.save_ai_checkpoint(job.folder, config, [info], {}, job_id=job.job_id)
    assert path.with_suffix(".previous.json").read_bytes() == previous_bytes


def test_restart_archives_current_and_previous_before_worker_start(setup_job):
    job, info, checkpoint, starts = setup_job
    server.save_ai_checkpoint(job.folder, server._checkpoint_config_for_job(job), [info], checkpoint,
                              job_id=job.job_id)
    sources = [p for base in (server.job_checkpoint_path(job.folder, job.job_id), server.autosave_path(job.folder))
               for p in (base, base.with_suffix(".previous.json"))]
    original = {p.name: p.read_bytes() for p in sources}
    assert post({"job_id": job.job_id, "restart": True}).status_code == 200
    archives = list((server._work_dir_for(job.folder) / "checkpoints" / "history").iterdir())
    assert len(archives) == 1 and len(starts) == 1
    assert {p.name: p.read_bytes() for p in archives[0].iterdir()} == original
    assert job.resume_history[-1]["action"] == "restart"


def test_restart_archive_failure_leaves_job_stopped(setup_job, monkeypatch):
    job, _, _, starts = setup_job
    def fail(*a, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(server.shutil, "copy2", fail)
    response = post({"job_id": job.job_id, "restart": True})
    assert response.status_code == 503 and not starts
    assert not job.worker_active and not job.resume_history


def test_checkpoint_persisted_config_excludes_credentials(setup_job):
    job, info, checkpoint, _ = setup_job
    config = dict(server._checkpoint_config_for_job(job), api_key="fake-offline-secret")
    server.save_ai_checkpoint(job.folder, config, [info], checkpoint, job_id=job.job_id)
    data = server.job_checkpoint_path(job.folder, job.job_id).read_text()
    assert "fake-offline-secret" not in data and '"api_key"' not in data
