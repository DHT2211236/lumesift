import json
from types import SimpleNamespace

import app
from pic_selecter import provider_pool, selection, task_statistics


def completed(job_id, engine, *, count=100, check_mode="filename", side=512, resume=False):
    return app.JobState(folder="/fixture", dry_run=False, job_id=job_id,
                        started_at=1, finished_at=60, status="done",
                        engine=engine, scan_total=count, file_types=["jpg", "raw"],
                        pipeline_version=selection.VERSION, score_image_side=side,
                        selection_config={"file_check_mode": check_mode},
                        resume_history=[{}] if resume else [])


def test_front_page_estimates_use_completed_compatible_runs_and_reported_usage(monkeypatch):
    jobs = [
        completed("fast", "fast"),
        completed("expert", "expert", check_mode="content"),
        completed("deep-a", "tycoon"),
        completed("deep-b", "tycoon"),
        completed("deep-older-size", "tycoon", side=384),
        completed("deep-missing-usage", "tycoon"),
        completed("resume", "fast", resume=True),
    ]
    monkeypatch.setattr(app, "JOBS", {j.job_id:j for j in jobs})
    config = dict(connection_id="mock", revision=2, model="local-fixture", provider="custom", base_url="http://127.0.0.1")
    monkeypatch.setattr(provider_pool, "path", lambda: SimpleNamespace(is_file=lambda: True))
    monkeypatch.setattr(provider_pool, "configs", lambda: [config])
    with task_statistics.connect() as db:
        for job in jobs:
            active = 240 if job.engine == "tycoon" else 60
            if job.job_id == "resume":
                active = 1
            db.execute("INSERT INTO runs (id,job,ended,active,kind) VALUES(?,?,?,?,?)",
                       (job.job_id, job.job_id, 120, active, "analysis"))
        for job_id, total in (("deep-a", 80000), ("deep-b", 88000),
                              ("deep-older-size", 1), ("deep-missing-usage", None)):
            usage = {"total_tokens": total} if total is not None else {}
            db.execute("INSERT INTO requests VALUES (?,?,?,?,?)",
                       (job_id, job_id, job_id, 1, json.dumps({**config, "usage": usage})))
    client = app.app.test_client()
    options = dict(count=250, file_types=["jpg", "raw"], file_check_mode="filename",
                   profile="auto", score_side=512, experiment="baseline")
    headers = {"Origin": "http://localhost"}
    response = client.post("/api/home_estimates", json=options, headers=headers)
    assert response.json == {"estimates": {"fast": {"seconds": 150},
                              "tycoon": {"seconds": 600, "token_range": [200000, 220000]}}}
    assert client.post("/api/home_estimates", json={**options, "count": 0}, headers=headers).json == {"estimates": {}}
    monkeypatch.setattr(provider_pool, "configs", lambda: [{**config, "revision": 3}])
    assert client.post("/api/home_estimates", json=options, headers=headers).json == {"estimates": {"fast":{"seconds":150}}}


def test_folder_estimate_respects_format_scope_and_filename_pairs(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "state_path", lambda _: tmp_path / "unused")
    for name in ["paired.jpg", "paired.raf", "same.jpg", "SAME.raf", "multi.jpg", "multi.jpeg", "multi.raf", "unlisted.png"]:
        (tmp_path / name).touch()
    (tmp_path / "visible").mkdir()
    (tmp_path / "visible" / "more.jpg").touch()
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "more.jpg").touch()
    options = dict(folder=str(tmp_path), file_check_mode="filename", recursive=False)
    client = app.app.test_client()
    headers = {"Origin": "http://localhost"}
    response = client.post("/api/peek_folder", json=options, headers=headers).json
    assert (response["count"], response["primary_estimate"]) == (8, 7)
    response = client.post("/api/peek_folder", json={**options, "file_types": ["jpg"], "recursive": True}, headers=headers).json
    assert (response["count"], response["primary_estimate"]) == (6, 6)
    assert response["type_count"] == {"jpg": 5, "hif": 0, "raw": 0, "other": 1}
