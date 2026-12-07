"""Processing display contracts; never use the live task store or a paid API."""
import json

import app


def test_cache_progress_is_not_completed_scan():
    job = app.JobState(folder="/not-used", dry_run=True, status="hashing", scan_done=100, scan_total=100,
                       cache_active=True, thumb_done=16, thumb_failed=1, thumb_total=100)
    p = app._processing_progress(job)
    assert (p["stage"], p["done"], p["total"]) == ("cache", 17, 100)
    job.status = "paused"
    assert app._processing_progress(job)["paused"]


def test_error_display_is_distinct_from_manual_pause():
    job = app.JobState(folder='/not-used', dry_run=True, status='error',
                       preparation_progress={'halt_reason': 'storage'})
    progress = app._processing_progress(job)
    assert progress['failed'] and progress['halt_reason'] == 'storage'
    job.status = 'part-paused'
    assert not app._processing_progress(job)['failed']


def test_group_units_and_finished_part():
    job = app.JobState(folder="/not-used", dry_run=True, status="grouping", ai_stage="grouping", ai_done=3, ai_total=100,
                       part_index=2, part_count=10, local_grouping_progress={"phase": "geometry", "done": 3, "total": 19, "unit": "对"})
    assert app._processing_progress(job)["unit"] == "对"
    job.status = "done(ai-review)"
    p = app._processing_progress(job)
    assert (p["stage"], p["done"], p["total"], p["part_count"]) == ("done", 1, 1, 10)


def test_local_grouping_without_a_counter_is_indeterminate():
    job = app.JobState(folder="/not-used", dry_run=True, status="grouping", done=100, total=100,
                       label="构建分组...", photo_items=[{"path": "/photo/a"}])
    p = app._processing_progress(job)
    assert p["stage"] == "local" and p["total"] == 0
    job.label="本地技术与推荐测量"
    job.done=16
    assert app._processing_progress(job)["done"] == 16


def test_paging_is_bounded_locates_last_photo_and_keeps_original_metadata(monkeypatch):
    items = [{"path": f"/photo/{i}.hif", "name": f"{i}.hif", "thumb_ready": True,
              "metadata": {"aperture": "f/4.5", "width": 6000, "height": 4000}} for i in range(100000)]
    job = app.JobState(folder="/not-used", dry_run=True, job_id="large", photo_items=items)
    job.wall_groups = {"g": {"id": "g", "number": 7, "paths": [items[0]["path"], items[1]["path"]], "selected": [items[1]["path"]]}}
    monkeypatch.setattr(app, "JOBS", {"large": job})
    client = app.app.test_client()
    response = client.get("/api/job/photos?job_id=large&limit=999999")
    assert response.status_code == 200
    page = response.get_json()
    assert page["total"] == 100000 and len(page["items"]) == 200
    assert not page["items"][0]["group"]["recommended"] and page["items"][1]["group"]["recommended"]
    assert page["items"][0]["metadata"]["width"] == 6000
    last = client.get("/api/job/photos?job_id=large&path=/photo/99999.hif").get_json()
    assert last["position"] == 99999 and last["items"][-1]["index"] == 99999
    assert len(json.dumps(last)) < 50000
    assert client.get("/api/job/photos?job_id=large&offset=oops").status_code == 400
    assert client.get("/api/job/photos?job_id=missing").status_code == 404


def test_compact_poll_omits_full_manifest_and_score_snapshot(monkeypatch):
    job = app.JobState(folder="/not-used", dry_run=True, job_id="large", status="hashing",
                       photo_items=[{"path": f"/photo/{i}", "metadata": {}} for i in range(100000)])
    job.score_events = {str(i): {"path": str(i)} for i in range(100000)}
    monkeypatch.setattr(app, "JOB", job)
    monkeypatch.setattr(app, "JOBS", {job.job_id:job})
    monkeypatch.setattr(app, "ACTIVE_JOB", job.job_id)
    monkeypatch.setattr(app, "_repair_terminal_job", lambda _: None)
    client = app.app.test_client()
    small = client.get("/api/job?compact=1").get_json()
    assert small["photo_count"] == 100000
    assert small["photo_items"] == small["score_events"] == small["wall_groups"] == []
    assert len(json.dumps(small)) < 10000


def test_cache_active_clears_on_cancel_and_failure(monkeypatch):
    job = app.JobState(folder="/not-used", dry_run=True)
    def fail(*args):
        assert job.cache_active
        raise OSError("test")
    monkeypatch.setattr(app, "_prepare_photo_items_impl", fail)
    import pytest
    with pytest.raises(OSError):
        app._prepare_photo_items("/not-used", [], job)
    assert not job.cache_active and job.cache_current == ""


def test_waiting_is_not_a_paused_running_stage_and_manifest_is_not_modified(monkeypatch):
    manifest = [{"path": "/photo/a.jpg", "companions": [], "source_stat": {"size": 12}}]
    job = app.JobState(folder="/not-used", dry_run=True, job_id="queued", status="queued", input_manifest=manifest)
    monkeypatch.setattr(app, "JOBS", {"queued": job})
    assert app._processing_progress(job)["stage"] == "queued"
    response = app.app.test_client().get("/api/job/photos?job_id=queued").get_json()
    assert response["items"][0]["name"] == "a.jpg"
    assert "metadata" not in manifest[0]


def test_recommendation_roles_keep_runner_distinct_from_api_selection(monkeypatch):
    paths = [f"/photo/{i}.jpg" for i in range(6)]
    job = app.JobState(folder="/not-used", dry_run=True, job_id="roles",
                       photo_items=[dict(path=p) for p in paths])
    app._remember_grouping_display(job, "picking", 1, 1, "组内推荐",
        dict(group_paths=paths[:4], best=paths[1], runner_up=paths[2], selected=[paths[1]]))
    job.wall_groups["single"] = dict(id="single", number=2, paths=[paths[4]], selected=[paths[4]])
    monkeypatch.setattr(app, "JOBS", {"roles": job})
    items = app.app.test_client().get("/api/job/photos?job_id=roles").get_json()["items"]
    assert [i["group"]["rank"] for i in items[:4]] == [None, 1, 2, None]
    assert items[2]["group"]["recommended"] is False
    assert items[4]["group"]["count"] == 1 and items[5]["group"] is None
    # Older checkpoints stored selected only; their first two selections are restored.
    job.wall_groups = {"old": dict(id="old", number=1, paths=paths[:3], selected=paths[:2])}
    old = app.app.test_client().get("/api/job/photos?job_id=roles").get_json()["items"]
    assert [i["group"]["rank"] for i in old[:3]] == [1, 2, None]
