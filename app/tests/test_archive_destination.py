"""Selected Mac roots are task data; all photos, journals and API configuration are isolated."""
import copy
import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import app as server
from pic_selecter import edition, file_transfers, rating_decisions_v2 as ratings, selection, storage
from pic_selecter.grouper import ImageInfo
from test_rating_preferences import score
from test_merged_tasks import project, activate, readiness
from test_task_parts import isolated


def post(path, data):
    return server.app.test_client().post(path, json=data, headers={"Origin": "http://localhost"})


@pytest.fixture
def env(tmp_path, monkeypatch):
    for key in ("JOBS", "SESSIONS", "INFOS_BY_JOB", "_JOB_LOGS", "_WORK_DIR_CACHE", "_MERGE_CHECKS"):
        monkeypatch.setattr(server, key, {})
    for key in ("SESSION", "JOB", "ACTIVE_JOB", "LAST_INFOS"):
        monkeypatch.setattr(server, key, None)
    monkeypatch.setattr(server, "DATA", tmp_path / "data")
    monkeypatch.setattr(ratings, "DATA", tmp_path / "data")
    monkeypatch.setattr(edition, "LEGACY_REGISTRY", tmp_path / "no-legacy-registry")
    monkeypatch.setattr(server, "_release_idle_memory", lambda: [])
    server._bind_thread_job(None)
    folder, root = tmp_path / "photos", tmp_path / "chosen"
    folder.mkdir(); root.mkdir()
    return folder, root


def picture(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (40, 30), (60, 80, 90)).save(path)
    return str(path)


def local_state(env, mode="copy", engine="fast"):
    folder, root = env
    p = picture(folder / "day" / "same.jpg")
    raw = Path(p).with_suffix(".ARW"); raw.write_bytes(b"mock-raw")
    xmp = raw.with_suffix(".xmp"); xmp.write_bytes(b"<x:xmpmeta>original</x:xmpmeta>")
    loser = picture(folder / "day" / "other.jpg")
    group = server.GroupState(images=[p, loser], winner=p, losers=[loser], finished=True)
    state = server.SessionState(folder=str(folder), dry_run=False, mode=mode, engine=engine, job_id="local",
        archive_root=str(root), archive_layout="selected_root_v1", groups=[group], companions={p:[str(raw)]})
    return state, group, p


def deep_state(env, mode="copy", mapping="123", *, legacy=False):
    folder, root = env
    paths = [picture(folder / "day" / f"{n}.jpg") for n in range(6)]
    group = server.GroupState(images=paths, ai_scores={p:score(n, mapping) for n,p in enumerate(paths[:3])},
        finished=True, review_status="confirmed", losers=[paths[3]], decision_source="manual_confirm")
    state = server.SessionState(folder=str(folder), dry_run=False, mode=mode, engine="tycoon", tycoon_ai=True,
        job_id="deep", pipeline_version=selection.VERSION, groups=[group], archive_root=str(root),
        archive_layout="" if legacy else "selected_root_v1",
        selection_config=dict(archive_layout="levels_0123", star_mapping=mapping))
    return state, group, paths


@pytest.mark.parametrize("engine", ["fast", "expert", "tycoon"])
@pytest.mark.parametrize("mode", ["copy", "move"])
def test_start_requires_explicit_mac_root_but_other_platform_keeps_contract(env, monkeypatch, engine, mode):
    folder, root = env
    monkeypatch.setattr(server.sys, "platform", "darwin")
    monkeypatch.setattr(server.threading.Thread, "start", lambda _: None)
    from pic_selecter import provider_pool, llm_judge
    monkeypatch.setattr(provider_pool, "path", lambda: folder / "no-pool")
    monkeypatch.setattr(llm_judge, "active_config", lambda: dict(provider="mock", base_url="https://mock.invalid", api_key=""))
    data = dict(folder=str(folder), engine=engine, mode=mode, llm_model="mock", history_choice="restart",
                selection_config=dict(archive_layout="levels_0123", star_mapping="345"))
    for empty in (None, "", "  "):
        response = post("/api/start", dict(data, archive_root=empty))
        assert response.status_code == 400 and not server.JOBS
    response = post("/api/start", dict(data, archive_root=str(root), archive_layout="selected_root_v1"))
    assert response.status_code == 200, response.json
    job = server.JOBS[response.json["job_id"]]
    assert (job.archive_root, job.archive_layout) == (str(root), "selected_root_v1")
    assert job.selection_config["star_mapping"] == "345"
    monkeypatch.setattr(server.sys, "platform", "win32")
    response = post("/api/start", data)
    assert response.status_code == 200, response.json
    legacy = server.JOBS[response.json["job_id"]]
    assert (legacy.archive_root, legacy.archive_layout) == ("", "")


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_reanalysis_reverses_only_its_own_archives(env, tmp_path, monkeypatch, mode):
    state, group, original = local_state(env, mode)
    folder, root = env
    monkeypatch.setattr(file_transfers, "ROOT", tmp_path / "transfers")
    monkeypatch.setattr(server._ARCHIVE_OPERATIONS, "root", tmp_path / "operations")
    monkeypatch.setattr(server.sys, "platform", "darwin")
    old_job = server.JobState(job_id=state.job_id, folder=state.folder, mode=mode, dry_run=False,
                              prefer_preview=True, score_image_side=384)
    monkeypatch.setattr(server, "JOB", old_job)
    monkeypatch.setattr(server, "SESSION", state)
    monkeypatch.setattr(server, "ACTIVE_JOB", state.job_id)
    server.JOBS[state.job_id] = old_job
    server.SESSIONS[state.job_id] = state
    snapshots = {p: Path(p).read_bytes() for p in [*group.images, *state.companions[original],
                                                   str(Path(original).with_suffix(".xmp"))]}
    unrelated = root / "winners" / "day" / "unrelated.jpg"
    picture(unrelated)
    watermark = root / "相机水印" / "export.jpg"
    picture(watermark)
    assert not server.apply_group(group, str(folder), False, mode, state)["failed"]
    monkeypatch.setattr(server.threading.Thread, "start", lambda _: None)
    output_paths = [Path(item["dst"]) for item in group.move_log]
    if mode == "copy":
        conflict_path = Path(group.move_log[-1]["src"])
        original_mtime = conflict_path.stat().st_mtime_ns
        conflict_path.write_bytes(b"changed")
    else:
        conflict_path = Path(group.move_log[-1]["src"])
        conflict_path.write_bytes(b"existing")
    request = {"redo_job_id": state.job_id, "folder": str(tmp_path), "wipe_cache": True}
    rejected = post("/api/start", request)
    assert rejected.status_code == 409, rejected.json
    assert all(path.is_file() for path in output_paths)
    if mode == "copy":
        conflict_path.write_bytes(snapshots[str(conflict_path)])
        os.utime(conflict_path, ns=(original_mtime, original_mtime))
    else:
        conflict_path.unlink()
    saved = []
    monkeypatch.setattr(server, "save_state", lambda value: saved.append(copy.deepcopy(value)))
    response = post("/api/start", request)
    assert response.status_code == 200, response.json
    assert response.json["job_id"] != state.job_id
    new = server.JOBS[response.json["job_id"]]
    assert new.folder == state.folder and new.archive_root == str(root) and new.score_image_side == 384
    assert new.prefer_preview and new.restart_requested
    assert {p: Path(p).read_bytes() for p in snapshots} == snapshots
    assert unrelated.is_file() and watermark.is_file()
    assert not any(p.exists() for p in output_paths)
    assert any(g.move_log and g.move_log[0].get("undo_status") in {"deleting", "moving"}
               for value in saved for g in value.groups)
    assert not group.move_log and group.winner == original and not group.applied


def test_reanalysis_resumes_when_copy_was_deleted_before_checkpoint(env, tmp_path, monkeypatch):
    from pic_selecter import archive_undo
    state, group, original = local_state(env)
    monkeypatch.setattr(file_transfers, "ROOT", tmp_path / "transfers")
    assert not server.apply_group(group, state.folder, False, "copy", state)["failed"]
    target = Path(group.move_log[0]["dst"])
    sync = file_transfers._sync_directory

    def fail_after_unlink(parent):
        if parent == target.parent:
            raise OSError("simulation: network unavailable after unlink")
        return sync(parent)

    with monkeypatch.context() as fault:
        fault.setattr(file_transfers, "_sync_directory", fail_after_unlink)
        first = archive_undo.undo_for_reanalysis(state, save=server.save_state, transfer=server._do_transfer)
    assert not first["ok"] and not target.exists() and Path(original).is_file()
    resumed = server.load_state(state.folder, state.job_id)
    assert resumed.groups[0].move_log[0]["undo_status"] == "deleting"
    assert archive_undo.undo_for_reanalysis(resumed, save=server.save_state, transfer=server._do_transfer)["ok"]
    assert not resumed.groups[0].move_log and Path(original).is_file()


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("engine", ["fast", "expert"])
def test_local_destination_pair_collision_preview_and_restart(env, monkeypatch, mode, engine):
    state, group, p = local_state(env, mode, engine)
    folder, root = env
    target = root / "winners" / "day"
    target.mkdir(parents=True)
    (target / "same.ARW").write_bytes(b"existing-user-file")
    before = Path(p).read_bytes()
    result = server.apply_group(group, state.folder, False, mode, state)
    assert not result["failed"], result
    assert (target / "same.ARW").read_bytes() == b"existing-user-file"
    assert (target / "same_1.jpg").read_bytes() == before
    assert (target / "same_1.ARW").read_bytes() == b"mock-raw"
    assert (target / "same_1.xmp").is_file()
    assert (root / "losers/day/other.jpg").is_file()
    assert Path(p).exists() == (mode == "copy")
    server.save_state(state)
    restored = server.load_state(state.folder)
    assert (restored.archive_root, restored.archive_layout) == (str(root), "selected_root_v1")
    monkeypatch.setattr(server, "SESSION", restored)
    assert server._validate_path_under_folder(str(target / "same_1.jpg")) == target / "same_1.jpg"
    assert server._validate_path_under_folder(str(target / "same.ARW")) is None
    if mode == "move":
        assert server._validate_path_under_folder(p) == target / "same_1.jpg"
    assert not server.apply_group(restored.groups[0], restored.folder, False, mode, restored).get("failed")
    assert not server.reopen_group(restored.groups[0], restored.folder, mode, restored)["failed"]
    assert Path(p).read_bytes() == before


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("mapping", ["123", "345"])
def test_deep_semantics_mapping_preserve_original_backup_and_unaccepted(env, mode, mapping):
    state, group, paths = deep_state(env, mode, mapping)
    root = env[1]
    ratings.write_rating(paths[0], 5)
    originals = {p:Path(p).read_bytes() for p in paths}
    ratings.accept(state, "preserve_manual", [])
    ratings.accept(state, "selected_backup", [ratings.photo_id(paths[1])])
    result = server._apply_scored_group(group, state)
    assert not result["failed"], result
    assert set(result["skipped_paths"]) == set(paths[4:])
    assert not (root / "按评分归档").exists()
    for index,p in enumerate(paths[:4]):
        stars = (index + (3 if mapping == "345" else 1)) if index < 3 else 0
        target = root / f"{stars}星" / "day" / Path(p).name
        assert target.is_file()
        assert ratings.read_rating(target) == (5 if index == 0 else stars)
        assert Path(p).exists() == (mode == "copy")
        if mode == "copy":
            assert Path(p).read_bytes() == originals[p]
    assert all(Path(p).read_bytes() == originals[p] for p in paths[4:])
    assert not any("备选" in p.name for p in root.iterdir())
    server.save_state(state)
    restored = server.load_state(state.folder)
    assert restored.selection_config["star_mapping"] == mapping
    assert not server._apply_scored_group(restored.groups[0], restored)["failed"]
    assert len(list(root.rglob("*.jpg"))) == 4


def test_top_level_version_not_selection_layout_controls_legacy_paths(env):
    state, group, paths = deep_state(env, mapping="345", legacy=True)
    ratings.accept(state, "use_ai", [])
    result = server._apply_scored_group(group, state)
    assert not result["failed"]
    assert not list(env[1].iterdir())  # Even a stray archive_root cannot reinterpret a legacy task.
    assert {Path(e["dst"]).parent.parent.name for e in group.move_log if e["kind"] == "score"} == {"0", "1", "2", "3"}
    assert all("按评分归档" in e["dst"] for e in group.move_log)


def test_root_validation_links_permissions_space_and_offline(env, monkeypatch):
    folder, root = env
    child = folder / "nested"; child.mkdir()
    alias = root / "source-link"; alias.symlink_to(folder, target_is_directory=True)
    for path in (folder, child, alias):
        assert Path(server._validate_archive_root(str(folder), str(path))) == path.resolve()
    for path in ("relative/path", root / "missing"):
        with pytest.raises((ValueError, OSError)):
            server._validate_archive_root(str(folder), str(path))
    assert server._validate_archive_root(str(folder), str(root)) == str(root)
    with monkeypatch.context() as patch:
        patch.setattr(server.os, "access", lambda *a:False)
        with pytest.raises(PermissionError): server._validate_archive_root(str(folder), str(root))
    with monkeypatch.context() as patch:
        patch.setattr(storage.shutil, "disk_usage", lambda _:SimpleNamespace(free=0))
        with pytest.raises(OSError) as error: server._validate_archive_root(str(folder), str(root))
        assert error.value.errno == errno.ENOSPC
    state, group, p = local_state(env)
    state.archive_root = str(root / "offline")
    assert server.apply_group(group, state.folder, False, "copy", state)["failed"]
    assert Path(p).is_file() and not group.move_log


def test_nested_destination_link_escape_is_rejected_before_transfer(env):
    state, group, p = local_state(env, "move")
    root = env[1]
    outside = root.parent / "outside"; outside.mkdir()
    (root / "winners").symlink_to(outside, target_is_directory=True)
    result = server.apply_group(group, state.folder, False, "move", state)
    assert result["failed"] and Path(p).is_file() and not list(outside.iterdir())


def test_rate_ignores_destination_in_api_and_writes_in_place(env, monkeypatch):
    folder, root = env
    monkeypatch.setattr(server.threading.Thread, "start", lambda _:None)
    response = post("/api/start", dict(folder=str(folder), mode="rate", archive_root={"bad":True}, archive_layout="bad"))
    assert response.status_code == 200, response.json
    job = server.JOBS[response.json["job_id"]]
    assert (job.archive_root, job.archive_layout) == ("", "")
    state, group, paths = deep_state(env, "rate")
    state.archive_root = str(root / "offline")
    ratings.accept(state, "use_ai", [])
    result = server._apply_scored_group(group, state)
    assert not result["failed"] and all(Path(p).is_file() for p in paths)
    assert ratings.read_rating(paths[0]) == 1 and not list(root.iterdir())


def test_first_local_apply_and_prescreen_rebuild_use_frozen_task_root(env):
    folder, root = env
    p = picture(folder / "single.jpg")
    job = server.JobState(folder=str(folder), dry_run=False, job_id="part", archive_root=str(root),
                          archive_layout="selected_root_v1", selection_config={"star_mapping":"345"})
    server.JOBS[job.job_id] = job
    info = ImageInfo(path=p, phash="0")
    pre = server.build_prescreen_session_from_infos(str(folder), False, "copy", [info], 8, 16, 3, False, "standard", job_id="part")
    assert pre.archive_root == str(root)
    snapshot = dict(archive_root=pre.archive_root, archive_layout=pre.archive_layout, selection_config=pre.selection_config)
    job.archive_root = "/unrelated-homepage-setting"
    rebuilt = server.build_session_from_groups(str(folder), False, "copy", [[info]], [info], 8, 16, 3,
        prescreen_enabled=False, job_id="part", archive_source=snapshot)
    assert rebuilt.groups[0].applied
    assert (root / "winners/single.jpg").is_file()
    assert rebuilt.archive_root == str(root) and rebuilt.selection_config["star_mapping"] == "345"


def test_registry_memory_install_and_checkpoint_keep_root(env, monkeypatch):
    state, group, paths = deep_state(env, mapping="345")
    job = server.JobState(folder=state.folder, dry_run=False, job_id=state.job_id,
        archive_root=state.archive_root, archive_layout=state.archive_layout, selection_config=copy.deepcopy(state.selection_config))
    server.JOBS[job.job_id] = job
    monkeypatch.setenv("PIC_SELECTER_NO_REGISTRY", "0")
    monkeypatch.setattr(server, "_jobs_registry_path", lambda: env[0].parent / "registry.json")
    server.save_state(state)
    server._save_session_memory(state)
    server.save_ai_checkpoint(state.folder, {}, [], {}, job_id=job.job_id)
    checkpoint = json.loads(server.autosave_path(state.folder, job.job_id).read_text())
    assert checkpoint["archive_root"] == state.archive_root
    assert checkpoint["archive_layout"] == "selected_root_v1"
    server.save_jobs_registry(force=True, strict=True)
    server.JOBS.clear();server.load_jobs_registry()
    restored_job = server.JOBS[job.job_id]
    assert (restored_job.archive_root, restored_job.archive_layout) == (state.archive_root, state.archive_layout)
    restored, _ = server._load_session_memory(restored_job)
    restored_job.archive_root = "/homepage-new-root"
    server._install_saved_session(restored_job, restored)
    assert restored_job.archive_root == state.archive_root
    assert restored_job.selection_config["star_mapping"] == "345"


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_cross_volume_corrupt_copy_retains_source_then_retries(env, monkeypatch, mode):
    state, group, p = local_state(env, mode)
    monkeypatch.setattr(file_transfers, "_same_volume", lambda *a:False)
    copyfile = file_transfers.shutil.copyfileobj
    with monkeypatch.context() as patch:
        patch.setattr(file_transfers.shutil, "copyfileobj", lambda src,dst,*a:dst.write(b"corrupt"))
        result = server.apply_group(group, state.folder, False, mode, state)
        assert result["failed"] and Path(p).is_file() and not group.applied
    result = server.apply_group(group, state.folder, False, mode, state)
    assert not result["failed"], result
    assert Path(p).exists() == (mode == "copy")


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_merged_selected_roots_survive_reload_and_reject_mismatch(project, monkeypatch, mode):
    root = project.parent / "chosen";root.mkdir()
    for job in server.JOBS.values():
        state = server.load_state(job.folder, job.job_id)
        state.mode = job.mode = mode
        state.archive_root = job.archive_root = str(root)
        state.archive_layout = job.archive_layout = "selected_root_v1"
        state.selection_config["star_mapping"] = "345"
        server.save_state(state)
    other = server.load_state(str(project), "part-1")
    other.archive_root = str(root.parent / "different")
    server.save_state(other)
    assert not readiness()["ready"]
    other.archive_root = str(root);server.save_state(other)
    merged = activate()
    assert merged.archive_root == str(root)
    assert post("/api/ai_review/scores/accept", dict(job_id=merged.job_id, policy="use_ai")).status_code == 200
    response = post("/api/ai_review/apply", {})
    assert response.status_code == 200 and not response.json["failed"], response.json
    assert {p.name for p in root.iterdir()} == {"0星", "3星", "4星", "5星"}
    server.SESSIONS.clear()
    merged = activate()
    for group in merged.groups:
        entry = next(e for e in group.move_log if e["kind"] == "score")
        assert Path(entry["dst"]).is_relative_to(root)
        assert server._validate_path_under_folder(entry["src"])
    response = post("/api/ai_review/archive/undo", dict(job_id=merged.job_id))
    assert response.status_code == 200 and not response.json["failed"], response.json


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_partial_pair_failure_restarts_at_same_names_without_losing_companion(env, monkeypatch, mode):
    state, group, p = local_state(env, mode)
    transfer = server._do_transfer
    raw = str(Path(p).with_suffix(".ARW"))
    with monkeypatch.context() as patch:
        patch.setattr(server, "_do_transfer", lambda src,dst,mode: (False,"mock raw failure") if src == raw else transfer(src,dst,mode))
        result = server.apply_group(group, state.folder, False, mode, state)
        assert result["failed"] and not group.applied
    server.save_state(state)
    restored = server.load_state(state.folder)
    result = server.apply_group(restored.groups[0], restored.folder, False, mode, restored)
    assert not result["failed"], result
    root = env[1]
    assert (root / "winners/day/same.jpg").is_file()
    assert (root / "winners/day/same.ARW").is_file()
    assert not list(root.rglob("*_1.*"))
    assert len(restored.groups[0].move_log) == len({(e["src"],e["dst"],e["kind"]) for e in restored.groups[0].move_log})
    assert not server.reopen_group(restored.groups[0], restored.folder, mode, restored)["failed"]


def test_source_named_winners_cannot_be_its_own_destination(env):
    folder, root = env
    root = folder.parent
    folder = root / "winners";folder.mkdir()
    p = picture(folder / "one.jpg")
    state = server.SessionState(folder=str(folder), dry_run=False, archive_root=str(root), archive_layout="selected_root_v1")
    group = server.GroupState(images=[p], winner=p, finished=True)
    assert server.apply_group(group, state.folder, False, "copy", state)["failed"]
    assert Path(p).is_file()


def test_mac_parts_share_frozen_destination_and_api_echoes(env, monkeypatch):
    folder, root = env
    rows = [dict(path=picture(folder / f"{i}.jpg"), companions=[]) for i in range(2)]
    monkeypatch.setattr(server, "_validated_part_plan", lambda *a: dict(parts=[[rows[0]],[rows[1]]], part_size=100))
    queued=[]
    monkeypatch.setattr(server.PART_QUEUE, "enqueue", queued.append)
    response = post("/api/start", dict(folder=str(folder), engine="fast", part_plan_id="mock", mode="copy",
        archive_root=str(root), archive_layout="selected_root_v1", selection_config=dict(star_mapping="345", file_check_mode="content")))
    assert response.status_code == 200, response.json
    assert len(queued) == 2 and len({j.archive_root for j in queued}) == 1
    assert all(j.archive_layout == "selected_root_v1" and j.selection_config["star_mapping"] == "345" for j in queued)
    assert server.app.test_client().get("/api/job").json["archive_root"] == str(root)
    for job in queued:
        infos = [ImageInfo(path=job.input_manifest[0]["path"], phash="0")]
        state = server.build_session_from_groups(job.folder, False, "copy", [infos], infos, 8, 16, 3, prescreen_enabled=False, job_id=job.job_id)
        assert state.archive_root == str(root) and state.groups[0].applied


@pytest.mark.parametrize("experiment", ["five_grade", "four_gates", "dimensions"])
def test_other_existing_rating_scales_do_not_become_three_levels(env, monkeypatch, experiment):
    folder, root = env
    from pic_selecter import provider_pool, llm_judge
    monkeypatch.setattr(provider_pool, "path", lambda:folder / "no-pool")
    monkeypatch.setattr(llm_judge, "active_config", lambda:dict(provider="mock",base_url="https://mock.invalid",api_key=""))
    monkeypatch.setattr(server.threading.Thread, "start", lambda _:None)
    response = post("/api/start", dict(folder=str(folder), engine="tycoon", mode="copy", llm_model="mock",
        archive_root=str(root), archive_layout="selected_root_v1", selection_config=dict(experiment_id=experiment)))
    assert response.status_code == 200, response.json
    job = server.JOBS[response.json["job_id"]]
    assert "archive_layout" not in job.selection_config
    assert job.archive_layout == "selected_root_v1"


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("legacy", [False, True])
def test_restore_rejected_uses_own_root_and_preserves_pair_xmp(env, monkeypatch, mode, legacy):
    state, group, original = local_state(env, mode)
    group.winner = None
    group.losers = group.auto_rejected = [original]
    if legacy:
        state.archive_layout = ""
    monkeypatch.setattr(server, "SESSION", state)
    result = server.apply_group(group, state.folder, False, mode, state)
    assert not result["failed"]
    root = server._task_dir(state.folder, state.job_id) if legacy else env[1]
    win = root / "winners" / ("" if legacy else "day")
    # A companion-only collision must reserve one common stem for the complete set.
    win.mkdir(parents=True, exist_ok=True)
    if not legacy:
        (win / "same.ARW").write_bytes(b"unrelated-user-file")
    request = dict(group_id=group.id, path=original)
    response = post("/api/restore_rejected", request)
    assert response.status_code == 200, response.json
    entry = next(e for e in group.move_log if e["kind"] == "restored")
    target = Path(entry["dst"])
    assert target.parent == win
    assert target.is_file()
    if not legacy:
        assert target.name == "same_1.jpg"
        assert target.with_suffix(".ARW").read_bytes() == b"mock-raw"
        assert target.with_suffix(".xmp").read_bytes().startswith(b"<x:xmpmeta>")
        assert (win / "same.ARW").read_bytes() == b"unrelated-user-file"
        assert server._validate_path_under_folder(str(target)) == target
        assert not (server._task_dir(state.folder, state.job_id) / "winners").exists()
        assert Path(original).exists() == (mode == "copy")
        server.save_state(state)
        restored = server.load_state(state.folder)
        monkeypatch.setattr(server, "SESSION", restored)
        assert post("/api/restore_rejected", request).status_code == 200
        assert len(list(win.glob("*.jpg"))) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_all_five_photo_fallbacks_use_file_names_not_parent_directories(env, monkeypatch, legacy):
    state, group, original = local_state(env)
    if legacy:
        state.archive_layout = ""
    root = server._task_dir(state.folder, state.job_id) if legacy else env[1]
    suffix = Path() if legacy else Path("day")
    loser_dir = root / "losers" / suffix
    winner_dir = root / "winners" / suffix
    loser_dir.mkdir(parents=True);winner_dir.mkdir(parents=True)
    monkeypatch.setattr(server, "SESSION", state)
    state.prescreen_rejected = [original]
    # Existing directory, absent archived photo: list original, and never match the directory.
    response = server.app.test_client().get("/api/auto_rejected")
    assert response.json["items"][0]["path"] == original
    assert server._find_prescreen_rejected(str(loser_dir)) is None
    loser = loser_dir / Path(original).name
    loser.write_bytes(Path(original).read_bytes())
    assert server._find_prescreen_rejected(str(loser)) == original
    assert server.app.test_client().get("/api/auto_rejected").json["items"][0]["path"] == str(loser)
    Path(original).unlink()  # Only generated fixture photos.
    group.auto_rejected = [original]
    assert server._actual_auto_rejected_path(group, original, state.folder) == str(loser)
    state.prescreen_rejected = []
    assert server.app.test_client().get("/api/auto_rejected").json["items"][0]["path"] == str(loser)
    winner = winner_dir / Path(original).name
    winner.write_bytes(loser.read_bytes())
    assert server.app.test_client().get("/api/winners").json["winners"][0]["path"] == str(winner)
    assert server._winner_paths(state) == []
    group.applied = True
    assert server._winner_paths(state) == [str(winner)]


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_selected_restore_receipts_precede_original_and_retry_pair_failure(env, monkeypatch, mode):
    state, group, original = local_state(env, mode)
    group.winner = None
    group.losers = group.auto_rejected = [original]
    monkeypatch.setattr(server, "SESSION", state)
    assert not server.apply_group(group, state.folder, False, mode, state)["failed"]
    main = next(e for e in group.move_log if e["kind"] == "loser")
    archived_bytes = Path(main["dst"]).read_bytes()
    if mode == "copy":
        # A later original edit must not override the task's already archived record.
        Path(original).write_bytes(b"edited original remains untouched")
    do_transfer = server._do_transfer
    with monkeypatch.context() as patch:
        patch.setattr(server, "_do_transfer", lambda src,dst,mode: (False,"simulated pair failure") if str(src).endswith(".ARW") else do_transfer(src,dst,mode))
        response = post("/api/restore_rejected", dict(group_id=group.id, path=original))
        assert response.status_code == 500
        assert not group.manual_restored
        assert (env[1] / "losers/day/same.ARW").read_bytes() == b"mock-raw"
    restored = server.load_state(state.folder)
    monkeypatch.setattr(server, "SESSION", restored)
    response = post("/api/restore_rejected", dict(group_id=group.id, path=original))
    assert response.status_code == 200, response.json
    win = env[1] / "winners/day/same.jpg"
    assert win.read_bytes() == archived_bytes
    assert win.with_suffix(".ARW").read_bytes() == b"mock-raw"
    assert win.with_suffix(".xmp").is_file()
    assert not list(env[1].rglob("*_1.*"))
    assert all(Path(e["dst"]).is_file() for e in restored.groups[0].move_log)
    if mode == "copy": assert Path(original).read_bytes() == b"edited original remains untouched"


def test_selected_restore_missing_companion_receipt_uses_root_relative_file_fallback(env, monkeypatch):
    state, group, original = local_state(env, "move")
    group.winner = None
    group.losers = group.auto_rejected = [original]
    monkeypatch.setattr(server, "SESSION", state)
    assert not server.apply_group(group, state.folder, False, "move", state)["failed"]
    group.move_log = [e for e in group.move_log if e["kind"] != "loser_companion"]
    response = post("/api/restore_rejected", dict(group_id=group.id, path=original))
    assert response.status_code == 200, response.json
    win = env[1] / "winners/day/same.jpg"
    assert win.is_file() and win.with_suffix(".ARW").is_file() and win.with_suffix(".xmp").is_file()


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_selected_restore_merged_owner_root_and_pair_are_saved(project, monkeypatch, mode):
    root = project.parent / "chosen";root.mkdir()
    for job in server.JOBS.values():
        state = server.load_state(job.folder, job.job_id)
        state.mode = job.mode = mode
        state.archive_root = job.archive_root = str(root)
        state.archive_layout = job.archive_layout = "selected_root_v1"
        state.tycoon_ai = False;state.pipeline_version = ""
        group = state.groups[0]
        group.winner = None
        group.finished = True
        group.losers = group.auto_rejected = list(group.images)
        assert not server.apply_group(group, state.folder, False, mode, state)["failed"]
        server.save_state(state)
    merged = activate()
    for index,group in enumerate(merged.groups):
        original = group.images[0]
        response = post("/api/restore_rejected", dict(group_id=group.id, path=original))
        assert response.status_code == 200, response.json
        child = server.load_state(str(project), f"part-{index}")
        entry = next(e for e in child.groups[0].move_log if e["kind"] == "restored")
        target = Path(entry["dst"])
        assert target.parent == root / "winners" and target.with_suffix(".ARW").is_file()
        assert child.groups[0].manual_restored == [original]
        if mode == "move": assert child.companions[str(target)] == [str(target.with_suffix(".ARW"))]
