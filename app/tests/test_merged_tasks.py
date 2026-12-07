"""Project result views use real child records, without scoring or copying inputs."""
import copy
import json
from pathlib import Path

import pytest
from PIL import Image

import app as server
from pic_selecter import rating_decisions_v2 as ratings, selection
from test_rating_preferences import score
from test_task_parts import isolated, post


@pytest.fixture
def project(isolated, monkeypatch):
    monkeypatch.setattr(server, "_MERGE_CHECKS", {})
    monkeypatch.setattr(ratings, "DATA", isolated / "data")
    folder = isolated / "photos"
    folder.mkdir()
    for n in range(2):
        path = folder / f"part{n}.jpg"
        Image.new("RGB", (40, 30), (80 * n, 20, 30)).save(path)
        raw = path.with_suffix(".ARW")
        raw.write_bytes(b"test-raw")
        jid = f"part-{n}"
        job = server.JobState(folder=str(folder), job_id=jid, dry_run=False, engine="tycoon",
                              project_id="p", part_index=n+1, part_count=2, status="done(ai-review)",
                              input_manifest=[server._input_record(str(path), [str(raw)])])
        server.JOBS[jid] = job
        group = server.GroupState(images=[str(path)], ai_scores={str(path):score(n)}, ai_picked=True)
        state = server.SessionState(folder=str(folder), job_id=jid, dry_run=False, engine="tycoon",
            mode="rate", tycoon_ai=True, prescreen_reviewed=True, groups=[group],
            pipeline_version=selection.VERSION, selection_config={"archive_layout":"levels_0123"},
            companions={str(path):[str(raw)]}, photo_items=[dict(path=str(path), name=path.name)])
        server.save_state(state)
    monkeypatch.setattr(server, "_release_idle_memory", lambda: [])
    return folder


def activate(jid="project:p"):
    response = post("/api/activate", dict(job_id=jid))
    assert response.status_code == 200, response.json
    return server.SESSION


def readiness():
    return server.app.test_client().get("/api/task_parts/merge?project_id=p").json


def test_missing_cancelled_or_unsaved_parts_cannot_merge(project):
    assert readiness()["ready"]
    job = server.JOBS["part-1"]
    job.status = "cancelled"
    assert not readiness()["ready"]
    assert "第 2 部分" in readiness()["problems"][0]
    job.status = "done"
    memory = server._session_memory_path(job.folder, job.job_id)
    memory.unlink()
    server.state_path(job.folder, job.job_id).unlink()
    assert not readiness()["ready"]
    assert post("/api/activate", dict(job_id="project:p")).status_code == 409
    server.JOBS.pop("part-1")
    assert not readiness()["ready"]


def test_skipped_file_survives_restart_and_merge_still_rejects_unaccounted_input(project, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    monkeypatch.setattr(server, "_jobs_registry_path", lambda: project.parent / "registry.json")
    job = server.JOBS["part-0"]
    missing = str(project / "empty.DNG")
    job.input_manifest.append(dict(path=missing, size=0, mtime_ns=1, companions=[]))
    assert not readiness()["ready"]
    assert readiness()["problem_parts"] == [1]
    job.skipped = [(missing, "文件为空，无法解码")]
    assert readiness()["ready"]
    server.save_jobs_registry(force=True, strict=True)
    server.JOBS.clear()
    server.load_jobs_registry()
    assert server.JOBS[job.job_id].skipped == [(missing, "文件为空，无法解码")]
    assert readiness()["ready"]
    assert readiness()["summary"]["skipped_count"] == 1
    activate()
    assert len(server.SESSION.groups) == 2
    assert server.app.test_client().get('/api/job').json['skipped_count'] == 1


def test_legacy_skip_recovery_is_bound_to_manifest_and_run(project, monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY")
    registry = project.parent / "registry.json"
    monkeypatch.setattr(server, "_jobs_registry_path", lambda: registry)
    job = server.JOBS["part-0"]
    names = [str(project / name) for name in ["empty.DNG", "old.DNG", "future.DNG"]]
    job.input_manifest.extend(dict(path=path, size=0, mtime_ns=1, companions=[]) for path in names)
    job.started_at, job.finished_at = 100.5, 200.5
    logfile = server.skipped_log_path(job.folder)
    logfile.parent.mkdir(parents=True, exist_ok=True)
    logfile.write_text(f"bad\t{names[0]}\tmalformed\n99\t{names[1]}\told run\n"
                       f"150\t{names[0]}\tzero-byte\n201\t{names[2]}\tnext run\n150\t/other.jpg\tother input\n")
    server.save_jobs_registry(force=True, strict=True)
    saved = json.loads(registry.read_text())
    for row in saved["jobs"]:
        row.pop("skipped")
    registry.write_text(json.dumps(saved))
    server.JOBS.clear()
    server.load_jobs_registry()
    loaded = server.JOBS[job.job_id]
    assert loaded.skipped == [(names[0], "zero-byte")]
    assert not readiness()["ready"]  # unrelated log lines cannot hide actually missing inputs
    assert server._restore_skipped(loaded, []) == []  # modern empty records never resurrect old skips


def test_one_project_only_and_repeated_open_does_not_create_job(project):
    other = copy.copy(server.JOBS["part-1"])
    other.job_id, other.project_id = "other", "unrelated"
    server.JOBS[other.job_id] = other
    first = activate()
    assert len(first.groups) == len(first.photo_items) == 2
    assert set(server.JOBS) == {"part-0", "part-1", "other"}
    again = activate()
    assert again.groups[0] is first.groups[0]
    assert server.app.test_client().get("/api/job").json["merged"]
    assert server.app.test_client().get("/api/jobs").json["projects"]["p"]["ready"]


def test_accept_write_undo_round_trip_and_reload(project):
    merged = activate()
    result = post("/api/ai_review/scores/accept", dict(job_id=merged.job_id, policy="use_ai"))
    assert result.status_code == 200, result.json
    assert len(result.json["accepted"]) == 2
    versions = {ratings.photo_id(p): d["version"] for g in merged.groups for p,d in g.rating_decisions.items()}
    result = post("/api/ai_review/ratings/write", dict(job_id=merged.job_id, versions=versions))
    assert result.status_code == 200 and not result.json["failed"], result.json
    assert len(result.json["written"]) == 2
    for index, group in enumerate(merged.groups):
        path = group.images[0]
        assert ratings.read_rating(path) == index+3
        assert ratings.read_rating(Path(path).with_suffix(".ARW")) == index+3
        child = server.load_state(str(project), f"part-{index}")
        assert child.groups[0].rating_writes[path]["status"] == "written"
    assert not post("/api/ai_review/ratings/write", dict(job_id=merged.job_id, versions=versions)).json["written"]
    activate("part-0")
    assert server.SESSION.groups[0].rating_decisions
    server.SESSIONS.clear()  # Process restart reloads the same children, not a merged copy.
    merged = activate()
    assert post("/api/ai_review/ratings/undo", dict(job_id=merged.job_id)).status_code == 200
    assert all(ratings.read_rating(g.images[0]) is None for g in merged.groups)
    assert all(ratings.read_rating(Path(g.images[0]).with_suffix(".ARW")) is None for g in merged.groups)


def test_child_change_is_visible_after_opening_merge_again(project):
    merged = activate()
    child = activate("part-1")
    path = child.groups[0].images[0]
    ratings.accept(child, "selected_backup", [ratings.photo_id(path)])
    server.save_state(child)
    merged = activate()
    assert merged.groups[1].rating_decisions[path]["is_backup"]
    assert post("/api/ai_review/rerate", dict(job_id=merged.job_id)).status_code == 409


def test_accept_save_failure_rolls_back_saved_parts(project, monkeypatch):
    merged = activate()
    before = {jid: server.load_state(str(project), jid).groups[0].rating_decisions for jid in server.JOBS}
    original = server._atomic_json_write
    failed = []
    target = server.state_path(str(project), "part-1")
    def fail_once(path, payload, **kwargs):
        if path == target and not failed:
            failed.append(True)
            raise OSError("test disk write failure")
        return original(path, payload, **kwargs)
    monkeypatch.setattr(server, "_atomic_json_write", fail_once)
    result = post("/api/ai_review/scores/accept", dict(job_id=merged.job_id, policy="use_ai"))
    assert result.status_code == 409
    for jid in server.JOBS:
        assert server.load_state(str(project), jid).groups[0].rating_decisions == before[jid]
        assert server._load_session_memory(server.JOBS[jid])[0].groups[0].rating_decisions == before[jid]


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_archive_uses_each_child_directory_and_survives_reopen(project, mode):
    for job in server.JOBS.values():
        state = server.load_state(job.folder, job.job_id)
        state.mode = job.mode = mode
        server.save_state(state)
    merged = activate()
    assert post("/api/ai_review/scores/accept", dict(job_id=merged.job_id, policy="use_ai")).status_code == 200
    result = post("/api/ai_review/apply", {})
    assert result.status_code == 200 and not result.json["failed"], result.json
    for index, group in enumerate(merged.groups):
        entry = next(e for e in group.move_log if e["kind"] == "score")
        root = server._task_dir(str(project), f"part-{index}")
        assert Path(entry["dst"]).is_relative_to(root)
        assert ratings.read_rating(entry["dst"]) == index+3
        assert server._validate_path_under_folder(entry["src"]) is not None
        assert Path(entry["dst"]).with_suffix(".ARW").exists()
    again = post("/api/ai_review/apply", {})
    assert again.status_code == 200 and not again.json["failed"], again.json
    server.SESSIONS.clear()
    merged = activate()
    result = post("/api/ai_review/archive/undo", dict(job_id=merged.job_id))
    assert result.status_code == 200 and not result.json["failed"], result.json
    assert all(Path(g.images[0]).exists() for g in merged.groups)


def test_first_part_moved_then_mixed_checks_merge_and_resume(project):
    from pic_selecter import file_checks
    for job in server.JOBS.values():
        state = server.load_state(job.folder, job.job_id)
        state.mode = job.mode = "move"
        server.save_state(state)
    child = activate("part-0")
    changed = post("/api/ai_review/operation_check_mode", dict(job_id=child.job_id, operation_check_mode="filename"))
    assert changed.status_code == 200, changed.json
    assert post("/api/ai_review/scores/accept", dict(job_id=child.job_id, policy="use_ai")).status_code == 200
    first = post("/api/ai_review/apply", {})
    assert first.status_code == 200 and not first.json["failed"], first.json
    saved = server.load_state(str(project), "part-0")
    entries = copy.deepcopy(saved.groups[0].move_log)
    moved = next(e for e in entries if e["kind"] == "score")
    assert not Path(moved["src"]).exists() and Path(moved["dst"]).exists()
    assert Path(moved["dst"]).with_suffix(".ARW").exists()

    server.SESSIONS.clear()
    assert readiness()["ready"], readiness()
    merged = activate()
    review = server.app.test_client().get("/api/ai_review", query_string={"job_id":merged.job_id})
    assert review.json["operation_check_mode"] == "mixed", review.json
    assert post("/api/ai_review/scores/accept", dict(job_id=merged.job_id, policy="use_ai")).status_code == 200
    assert merged.groups[0].move_log == entries
    statuses = post("/api/ai_review/ratings/source", dict(job_id=merged.job_id)).json
    assert statuses["summary"]["completed"] == statuses["summary"]["ready"] == 1
    assert not statuses["blocked"] and merged.groups[0].move_log == entries
    assert not Path(moved["src"]).exists() and Path(moved["dst"]).exists()
    applied = post("/api/ai_review/apply", {})
    assert applied.status_code == 200 and not applied.json["failed"], applied.json
    assert merged.groups[0].move_log == entries
    assert Path(moved["dst"]).exists()
    assert not (project / "part1.jpg").exists()
    assert [file_checks.operation(server.load_state(str(project), f"part-{index}")) for index in range(2)] == ["filename", "content"]


@pytest.mark.parametrize("engine", ["fast", "expert"])
def test_local_modes_decisions_save_back_to_part(project, engine):
    for job in server.JOBS.values():
        state = server.load_state(job.folder, job.job_id)
        state.engine = job.engine = engine
        state.tycoon_ai = False
        state.pipeline_version = ""
        state.mode = job.mode = "copy"
        for group in state.groups:
            group.ai_picked = False
            group.finished = True
            group.winner = group.images[0]
            group.review_status = "confirmed"
        server.save_state(state)
    merged = activate()
    for group in merged.groups:
        result = server.apply_group(group, merged.folder, False, "copy", merged)
        assert not result["failed"], result
    server.save_state(merged)
    for index in range(2):
        child = server.load_state(str(project), f"part-{index}")
        assert child.groups[0].applied
        assert Path(child.groups[0].move_log[0]["dst"]).is_relative_to(server._task_dir(str(project), f"part-{index}"))


def test_unstarted_part_does_not_inherit_active_parts_checkpoint(project):
    active = server.JOBS["part-0"]
    active_state = server.load_state(active.folder, active.job_id)
    server.JOB = active
    server._atomic_json_write(server.autosave_path(active.folder, active.job_id), {"job_id": active.job_id})
    pending = copy.copy(server.JOBS["part-1"])
    pending.job_id, pending.status = "unstarted", "cancelled"
    server.JOBS[pending.job_id] = pending
    plan = server._resume_plan(pending)
    assert plan["can_resume"], plan
    assert "尚未开始" in plan["reason"]


def test_opening_saved_results_does_not_require_writing_the_result(project, monkeypatch):
    job = server.JOBS["part-0"]
    server._session_memory_path(job.folder, job.job_id).unlink()
    server.SESSIONS.clear()
    def read_only(_):
        raise OSError("No space left on device")
    monkeypatch.setattr(server, "save_state", read_only)
    response = post("/api/activate", dict(job_id=job.job_id))
    assert response.status_code == 200, response.json
    assert server.SESSION.job_id == job.job_id


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_restore_rejected_stays_in_owning_part(project, mode):
    for job in server.JOBS.values():
        state = server.load_state(job.folder, job.job_id)
        state.mode = job.mode = mode
        group = state.groups[0]
        group.finished = True
        group.auto_rejected = group.losers = list(group.images)
        group.winner = None
        server.save_state(state)
    merged = activate()
    for index, group in enumerate(merged.groups):
        path = group.images[0]
        merged.meta[path] = {"datetime": "2026-11-02T12:00:00"}
        result = post("/api/restore_rejected", dict(group_id=group.id, path=path))
        assert result.status_code == 200, result.json
        child = server.load_state(str(project), f"part-{index}")
        restored = child.groups[0]
        assert restored.manual_restored == [path]
        assert len(child.groups) == 1
        target = next(e["dst"] for e in restored.move_log if e["kind"] == "restored")
        assert Path(target).is_relative_to(server._task_dir(str(project), child.job_id))
        assert Path(target).exists() and Path(target).with_suffix(".ARW").exists()
        if mode == "move":
            assert child.companions[target] == [str(Path(target).with_suffix(".ARW"))]
            memory = server._load_session_memory(server.JOBS[child.job_id])[0]
            assert memory.meta[target]["datetime"] == "2026-11-02T12:00:00"
