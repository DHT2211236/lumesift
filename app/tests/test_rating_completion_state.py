"""Completion follows durable current-version receipts, never just analysis or registry status."""
import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

import app as server
from pic_selecter import rating_decisions_v2 as ratings, selection
from test_rating_preferences import score
from test_task_parts import isolated, post
from test_merged_tasks import project, activate


@pytest.fixture
def task(isolated, monkeypatch):
    folder = isolated / "photos"
    folder.mkdir()
    paths = []
    for n in range(2):
        path = folder / f"{n}.jpg"
        Image.new("RGB", (32, 24), (40 * n, 20, 30)).save(path)
        paths.append(str(path))
    group = server.GroupState(images=paths, ai_scores={p: score(0) for p in paths})
    config = {"archive_layout": "levels_0123"}
    job = server.JobState(folder=str(folder), job_id="receipt-test", mode="rate", dry_run=False,
                          engine="tycoon", status="done", pipeline_version=selection.VERSION,
                          selection_config=copy.deepcopy(config))
    state = server.SessionState(folder=str(folder), job_id=job.job_id, mode="rate", dry_run=False,
                                engine="tycoon", tycoon_ai=True, groups=[group],
                                pipeline_version=selection.VERSION, selection_config=config)
    server.JOBS[job.job_id] = job
    server.SESSIONS[job.job_id] = state
    monkeypatch.setattr(server, "JOB", job)
    monkeypatch.setattr(server, "SESSION", state)
    monkeypatch.setattr(server, "ACTIVE_JOB", job.job_id)
    monkeypatch.setattr(ratings, "DATA", isolated / "data")
    monkeypatch.setattr(server, "_release_idle_memory", lambda: [])
    server.save_state(state)
    return job, state, group, paths


def versions(state):
    return {ratings.photo_id(p): d["version"] for g in state.groups for p, d in g.rating_decisions.items()}


def listed(job_id):
    response = server.app.test_client().get("/api/jobs")
    assert response.status_code == 200
    return next(j for j in response.json["jobs"] if j["job_id"] == job_id)


def restart(monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY", raising=False)
    server.save_jobs_registry(force=True, strict=True)
    server.JOBS.clear()
    server.SESSIONS.clear()
    for name in ("JOB", "SESSION", "ACTIVE_JOB", "LAST_INFOS"):
        monkeypatch.setattr(server, name, None)
    server.load_jobs_registry()


def test_success_refresh_restart_and_undo_use_same_receipts(task, monkeypatch):
    job, state, group, paths = task
    assert listed(job.job_id)["session_phase"] == "ai-review"
    assert post("/api/ai_review/scores/accept", dict(job_id=job.job_id, policy="use_ai")).status_code == 200
    assert listed(job.job_id)["session_phase"] == "write"
    response = post("/api/ai_review/ratings/write", dict(job_id=job.job_id, versions=versions(state)))
    assert len(response.json["written"]) == 2 and not response.json["failed"]
    assert listed(job.job_id)["session_phase"] == "complete"
    restart(monkeypatch)
    row = listed(job.job_id)
    assert (row["mode"], row["status"], row["session_phase"]) == ("rate", "done", "complete")
    assert post("/api/activate", dict(job_id=job.job_id)).status_code == 200
    assert server.app.test_client().get("/api/job").json["session_phase"] == "complete"
    assert post("/api/ai_review/ratings/undo", dict(job_id=job.job_id)).status_code == 200
    assert listed(job.job_id)["session_phase"] == "write"
    assert all(ratings.read_rating(p) is None for p in paths)


def test_partial_write_failure_survives_restart(task, monkeypatch):
    job, state, group, paths = task
    ratings.accept(state, "use_ai", [])
    real_write = ratings.write_rating
    monkeypatch.setattr(ratings, "write_rating", lambda p, n: ("simulated failure", None)
                        if p == paths[1] else real_write(p, n))
    result = ratings.write(state, server.save_state, versions(state))
    assert len(result["written"]) == len(result["failed"]) == 1
    assert result["summary"]["written"] == result["summary"]["failed"] == 1
    assert result["failed"][0]["code"] == "write_failed"
    assert listed(job.job_id)["session_phase"] == "write"
    restart(monkeypatch)
    assert listed(job.job_id)["session_phase"] == "write"
    saved = server.load_state(state.folder, job.job_id)
    assert saved.groups[0].rating_writes[paths[0]]["status"] == "written"
    assert saved.groups[0].rating_writes[paths[1]]["status"] == "failed"
    again = ratings.write(saved, server.save_state, versions(saved))
    assert again["summary"]["completed"] == again["summary"]["blocked"] == 1
    assert again["summary"]["failed"] == 0
    assert again["blocked"][0]["code"] == "recovery_required"


def test_merged_offline_write_separates_729_pending_from_71_unconfirmed(tmp_path, monkeypatch):
    folder = "/Volumes/pinake-regression-unmounted/photos"
    assert not Path(folder).exists()
    parent = server.SessionState(folder=folder, mode="rate", dry_run=False)
    children = {}
    for part in range(8):
        paths = [f"{folder}/{part}-{n}.HIF" for n in range(100)]
        decisions = {
            path: {"photo_id": ratings.photo_id(path), "version": f"{part}-{n}",
                   "manual_stars": 2, "effective_stars": 2}
            for n, path in enumerate(paths) if part < 7 or n < 29
        }
        group = server.GroupState(images=paths, rating_decisions=decisions)
        children[str(part)] = server.SessionState(folder=folder, mode="rate", dry_run=False, groups=[group])
    parent._part_sessions = children
    requested = {d["photo_id"]: d["version"] for child in children.values()
                 for group in child.groups for d in group.rating_decisions.values()}

    def unexpected(*_):
        pytest.fail("an offline task must not read/write source bytes or persist a write receipt")

    monkeypatch.setattr(ratings, "write_rating", unexpected)
    monkeypatch.setattr(ratings, "verified_identities", unexpected)
    result = ratings.write(parent, unexpected, requested)
    assert result["summary"]["reasons"] == {"source_offline": 729, "unconfirmed": 71}
    assert result["summary"]["pending"] == result["summary"]["blocked"] == 729
    assert result["summary"]["unconfirmed"] == 71
    assert not result["written"] and not result["failed"]
    status = ratings.write_source_status(parent)
    assert status["sources"] == [{"folder": folder, "code": "source_offline"}]
    assert status["summary"]["pending"] == status["summary"]["blocked"] == 729


def test_source_recheck_does_not_rebind_or_write_and_same_name_is_not_identity(task):
    job, state, group, paths = task
    ratings.accept(state, "use_ai", [])
    requested = versions(state)
    folder = Path(state.folder)
    detached = folder.with_name("detached")
    folder.rename(detached)
    route = "/api/ai_review/ratings/source"
    args = dict(job_id=job.job_id)
    report = post(route, args).json
    assert report["summary"]["reasons"] == {"source_missing": 2}
    assert post(route, {**args, "folder": str(detached)}).status_code == 409
    assert state.folder == str(folder) and not group.rating_writes

    folder.mkdir()
    for path in paths:
        Image.new("RGB", (32, 24), "green").save(path)
    report = post(route, {**args, "folder": str(folder)}).json
    assert report["summary"]["ready"] == 2 and report["identity_verified"] is False
    assert not group.rating_writes and not any(ratings.read_rating(p) for p in paths)
    result = post("/api/ai_review/ratings/write", {**args, "versions": requested}).json
    assert result["summary"]["reasons"] == {"identity_conflict": 2}
    assert not result["written"] and result["summary"]["failed"] == 0
    assert not any(ratings.read_rating(p) for p in paths)

    for path in paths:
        Path(path).unlink()
    folder.rmdir()
    folder.symlink_to(detached, target_is_directory=True)
    result = post("/api/ai_review/ratings/write", {**args, "versions": requested}).json
    assert result["summary"]["reasons"] == {"identity_conflict": 2}
    assert not group.rating_writes and not any(ratings.read_rating(p) for p in paths)
    folder.unlink()
    detached.rename(folder)
    assert post(route, args).json["summary"]["ready"] == 2
    assert not group.rating_writes and not any(ratings.read_rating(p) for p in paths)
    result = post("/api/ai_review/ratings/write", {**args, "versions": requested}).json
    assert result["summary"]["written"] == 2
    repeat = post("/api/ai_review/ratings/write", {**args, "versions": requested}).json
    assert repeat["summary"]["completed"] == 2 and not repeat["written"]


def test_source_preflight_keeps_missing_pairs_unmodified(task):
    job, state, group, paths = task
    companion = Path(paths[0]).with_suffix(".ARW")
    companion.write_bytes(b"raw fixture")
    state.companions[paths[0]] = [str(companion)]
    ratings.accept(state, "use_ai", [])
    companion.unlink()
    Path(paths[1]).unlink()
    report = post("/api/ai_review/ratings/source", dict(job_id=job.job_id)).json
    assert report["summary"]["reasons"] == {"companion_missing": 1, "primary_missing": 1}
    result = ratings.write(state, server.save_state, versions(state))
    assert result["summary"]["reasons"] == report["summary"]["reasons"]
    assert not group.rating_writes and ratings.read_rating(paths[0]) is None


def test_merged_preflight_uses_each_child_folder_and_never_rewrites_moved_sources(task):
    job, child, group, paths = task
    ratings.accept(child, "use_ai", [])
    child.mode = "move"
    moved = Path(child.folder).parent / "moved.jpg"
    Path(paths[0]).rename(moved)
    group.move_log.append(dict(kind="score", src=paths[0], dst=str(moved)))
    expected = moved.read_bytes()

    offline = str(Path(child.folder).with_name("detached"))
    missing = str(Path(offline) / "missing.jpg")
    pid = ratings.photo_id(missing)
    offline_group = server.GroupState(images=[missing], rating_decisions={missing: {
        "photo_id": pid, "version": "detached-child-version", "manual_stars": 2, "effective_stars": 2}})
    other = server.SessionState(folder=offline, mode="rate", dry_run=False, groups=[offline_group])
    merged = server.SessionState(folder=offline, mode="rate", dry_run=False, groups=[offline_group, group])
    merged._part_sessions = {"offline": other, child.job_id: child}
    report = ratings.write_source_status(merged)
    assert report["summary"]["ready"] == 1
    assert report["summary"]["reasons"] == {"source_missing": 1, "already_moved": 1}
    result = ratings.write(merged, server.save_state, versions(merged))
    assert result["summary"]["written"] == 1
    assert result["summary"]["reasons"] == report["summary"]["reasons"]
    assert ratings.read_rating(paths[1]) == group.rating_decisions[paths[1]]["effective_stars"]
    assert moved.read_bytes() == expected and not Path(paths[0]).exists()


@pytest.mark.parametrize("fault", ["new_version", "new_evaluation", "missing_receipt", "missing_versions"])
def test_old_applied_flag_cannot_override_invalid_receipts(task, monkeypatch, fault):
    job, state, group, paths = task
    ratings.accept(state, "use_ai", [])
    assert not ratings.write(state, server.save_state, versions(state))["failed"]
    group.applied = group.finished = state.ai_reviewed = True
    group.review_status = "confirmed"
    if fault == "new_version":
        group.rating_decisions[paths[0]]["version"] = "a-new-decision"
    elif fault == "new_evaluation":
        group.ai_scores[paths[0]]["evaluation_id"] = "a-new-evaluation"
    elif fault == "missing_receipt":
        group.rating_writes.clear()
    else:
        for p in paths:
            group.rating_decisions[p].pop("version")
            group.rating_writes[p].pop("version")
    server.save_state(state)
    expected = "ai-review" if fault == "new_evaluation" else "write"
    assert listed(job.job_id)["session_phase"] == expected
    # A stale registry complete must not override the durable changed decision.
    job.session_phase = "complete"
    restart(monkeypatch)
    assert listed(job.job_id)["session_phase"] == expected


def test_new_receipts_override_registry_still_waiting_to_write(task, monkeypatch):
    job, state, group, paths = task
    ratings.accept(state, "use_ai", [])
    assert not ratings.write(state, server.save_state, versions(state))["failed"]
    job.session_phase = "write"
    restart(monkeypatch)
    assert listed(job.job_id)["session_phase"] == "complete"


def test_interrupted_snapshot_save_cannot_restore_old_completed_decision(task, monkeypatch):
    job, state, group, paths = task
    ratings.accept(state, "use_ai", [])
    assert not ratings.write(state, server.save_state, versions(state))["failed"]
    server._save_session_memory(state)
    group.rating_decisions[paths[0]]["version"] = "changed-after-last-snapshot"
    with monkeypatch.context() as patch:
        def fail_snapshot(*args):
            raise OSError("simulated snapshot save interruption")
        patch.setattr(server, "_save_session_memory", fail_snapshot)
        with pytest.raises(OSError, match="snapshot save interruption"):
            server.save_state(state)
    # The primary state committed, but the older session snapshot still says complete.
    primary = server.state_path(state.folder, job.job_id)
    memory = server._session_memory_path(state.folder, job.job_id)
    old = primary.stat().st_mtime_ns - 1_000_000
    os.utime(memory, ns=(old, old))
    job.session_phase = "complete"
    restart(monkeypatch)
    assert listed(job.job_id)["session_phase"] == "write"
    assert post("/api/activate", dict(job_id=job.job_id)).status_code == 200
    assert server.SESSION.groups[0].rating_decisions[paths[0]]["version"] == "changed-after-last-snapshot"


def test_missing_saved_result_never_trusts_registry_complete(task, monkeypatch):
    job, state, group, paths = task
    job.session_phase = "complete"
    restart(monkeypatch)
    monkeypatch.setattr(server, "load_state", lambda *args: None)
    monkeypatch.setattr(server, "_load_session_memory", lambda *args: None)
    assert listed(job.job_id)["session_phase"] != "complete"


def test_dry_run_does_not_finish_write_step(task):
    job, state, group, paths = task
    ratings.accept(state, "use_ai", [])
    state.dry_run = True
    result = ratings.write(state, server.save_state, versions(state))
    assert not result["written"] and len(result["skipped"]) == 2
    server.save_state(state)
    assert listed(job.job_id)["session_phase"] == "write"


@pytest.mark.parametrize("changed", [False, True])
def test_fresh_python_process_rederives_phase_from_disk(task, monkeypatch, changed):
    job, state, group, paths = task
    ratings.accept(state, "use_ai", [])
    assert not ratings.write(state, server.save_state, versions(state))["failed"]
    if changed:
        group.rating_decisions[paths[0]]["version"] = "changed-before-restart"
        server.save_state(state)
    expected = "write" if changed else "complete"
    job.session_phase = "complete" if changed else "write"
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY", raising=False)
    server.save_jobs_registry(force=True, strict=True)
    env = {**os.environ, "SHIGUANG_DATA_DIR": str(server.DATA), "PIC_SELECTER_NO_REGISTRY": "0"}
    script = """
import json
import app
app.load_jobs_registry()
row = app.app.test_client().get('/api/jobs').json['jobs'][0]
print(json.dumps({key: row[key] for key in ('mode', 'status', 'session_phase')}))
"""
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"mode": "rate", "status": "done", "session_phase": expected}


def test_empty_task_cannot_claim_all_ratings_written(task):
    job, state, group, paths = task
    state.groups.clear()
    server.save_state(state)
    assert listed(job.job_id)["session_phase"] != "complete"


@pytest.mark.parametrize("status", ["cancelled", "interrupted", "error"])
def test_nonterminal_success_status_is_not_invented(task, status):
    job, state, group, paths = task
    ratings.accept(state, "use_ai", [])
    assert not ratings.write(state, server.save_state, versions(state))["failed"]
    job.status = status
    row = listed(job.job_id)
    assert row["status"] == status  # Frontends also require status == done.


def test_parts_and_merged_view_restore_receipts_not_stale_registry(project, monkeypatch):
    # The shared project fixture defaults job.mode to copy although saved states rate photos.
    for job in server.JOBS.values():
        job.mode = "rate"
    merged = activate()
    assert post("/api/ai_review/scores/accept", dict(job_id=merged.job_id, policy="use_ai")).status_code == 200
    first = merged.groups[0].images[0]
    chosen = versions(merged)
    response = post("/api/ai_review/ratings/write", dict(job_id=merged.job_id,
                    versions={ratings.photo_id(first): chosen[ratings.photo_id(first)]}))
    assert len(response.json["written"]) == 1
    first_row, second_row = listed("part-0"), listed("part-1")
    assert (first_row["mode"], first_row["status"], first_row["session_phase"]) == ("rate", "done", "complete")
    assert (second_row["mode"], second_row["status"], second_row["session_phase"]) == ("rate", "done", "write")
    assert server.app.test_client().get("/api/job").json["session_phase"] == "write"
    assert server.app.test_client().get("/api/task_parts/merge?project_id=p").json["ready"]
    for job in server.JOBS.values():
        job.session_phase = "complete"
    restart(monkeypatch)
    assert listed("part-0")["session_phase"] == "complete"
    assert listed("part-1")["session_phase"] == "write"
    merged = activate()
    assert server.app.test_client().get("/api/job").json["session_phase"] == "write"
    assert post("/api/ai_review/ratings/write", dict(job_id=merged.job_id, versions=versions(merged))).status_code == 200
    assert all(listed(jid)["session_phase"] == "complete" for jid in server.JOBS)
    restart(monkeypatch)
    merged = activate()
    result = server.app.test_client().get("/api/job").json
    assert (result["mode"], result["status"], result["session_phase"]) == ("rate", "done", "complete")
    assert post("/api/ai_review/ratings/undo", dict(job_id=merged.job_id)).status_code == 200
    # Undo reverses the latest write batch; the earlier first-photo write remains complete.
    assert listed("part-0")["session_phase"] == "complete"
    assert listed("part-1")["session_phase"] == "write"
