import json
from datetime import datetime
from types import SimpleNamespace as NS

from pic_selecter import task_statistics as stats


def seed(identifier, stamp, **settings):
    with stats.connect() as db:
        db.execute("INSERT INTO jobs VALUES(?,?,?)", (identifier, stamp, json.dumps(settings)))
    stats.request_record(dict(attempt_id="request-"+identifier, job_id=identifier, timestamp=stamp or 0,
                              duration_seconds=2, usage=dict(total_tokens=11)))


def client(monkeypatch):
    from flask import Flask
    app = Flask("statistics-tree")
    stats.install(app, {}, {}, "2.3")
    return app.test_client()


def test_catalog_project_children_across_midnight_keep_creation_date():
    first = datetime(2026, 11, 2, 23, 59).timestamp()
    seed("p1", first, folder="/a/same", project_id="p", part_index=1, part_count=2)
    seed("p2", first+120, folder="/a/same", project_id="p", part_index=2, part_count=2)
    seed("independent", first+120, folder="/a/same")
    with stats.connect(readonly=True) as db:
        catalog = {r["job_id"]:r for r in stats.task_catalog(db, {})}
    assert catalog["p2"]["date_key"] == "2026-11-02"
    assert catalog["independent"]["date_key"] == "2026-11-03"
    assert catalog["date:2026-11-02"]["members"] == ["p2", "p1"]
    assert len(catalog["all"]["members"]) == 3
    assert catalog["project:p"]["task_state"]["status"] is None
    assert catalog["project:p"]["task_state"]["pending_ratings"] is None


def test_api_all_date_project_and_part_do_not_double_count(monkeypatch):
    stamp = datetime(2026, 11, 3, 12).timestamp()
    seed("tree-1", stamp, folder="/a", project_id="tree", part_index=1, part_count=2)
    seed("tree-2", stamp+1, folder="/a", project_id="tree", part_index=2, part_count=2)
    seed("tree-3", stamp+2, folder="/a")
    api = client(monkeypatch)
    for scope, count in [("all", 3), ("date:2026-11-03", 3), ("month:2026-11", 3), ("project:tree", 2), ("tree-1", 1)]:
        report = api.get("/api/statistics", query_string={"v2_3":scope}).json["editions"]["2.3"]
        selected = report["selected"]
        assert selected["job_id"] == scope
        assert selected["usage"]["total_tokens"] == count*11
        assert selected["usage"]["requests"] == count
        assert selected["scope_count"] == count
        assert selected["providers"][0]["usage"]["requests"] == count
        assert all("members" not in row for row in report["jobs"])
    exported = api.get("/api/statistics", query_string={"v2_3":"tree-1", "export":1}).json
    assert exported["editions"]["2.3"]["selected"]["usage"]["requests"] == 1


def test_one_summary_per_request_and_empty_unknown_history(monkeypatch):
    api = client(monkeypatch)
    assert api.get("/api/statistics").json["editions"]["2.3"]["selected"] is None
    for i in range(1100):
        with stats.connect() as db:
            db.execute("INSERT INTO jobs VALUES(?,?,?)", (f"tree-{i}", None, '{}'))
    original = stats._summarize
    calls = []
    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(stats, "_summarize", counted)
    report = api.get("/api/statistics?v2_3=tree-5").json["editions"]["2.3"]
    assert len(calls) == 1 and len(report["jobs"]) == 1103
    assert report["selected"]["active_seconds"] is None
    assert report["selected"]["usage"]["total_tokens"] is None
    assert any(row.get("date_key") == "unknown" for row in report["jobs"])


def test_month_scope_counts_photos_once_and_uses_project_start_month():
    first = datetime(2026, 11, 30, 23, 59).timestamp()
    seed("nov-part", first, project_id="night", part_index=1)
    seed("dec-part", first + 120, project_id="night", part_index=2)
    seed("dec-solo", first + 120)
    live = {"nov-part": NS(photo_count=7), "dec-part": NS(total=3), "dec-solo": NS()}
    with stats.connect(readonly=True) as db:
        catalog = {r["job_id"]: r for r in stats.task_catalog(db, live)}
    assert set(catalog["month:2026-11"]["members"]) == {"nov-part", "dec-part"}
    assert catalog["month:2026-11"]["photo_count"] == 10
    assert catalog["month:2026-12"]["members"] == ["dec-solo"]
    assert catalog["all"]["photo_count"] is None


def test_aggregate_pending_unknown_is_not_zero():
    seed("a", 10, project_id="p")
    seed("b", 20, project_id="p")
    live = {"a":NS(status="scoring", scoring_progress={"targets":10, "scored":4})}
    with stats.connect(readonly=True) as db:
        parent = next(r for r in stats.task_catalog(db, live) if r["job_id"] == "project:p")
    assert parent["task_state"] == {"status":"scoring", "pending_ratings":None}


def test_live_scoring_stage_is_displayed_without_changing_business_status():
    seed("a", 10, project_id="p")
    job = NS(status="grouping", ai_stage="scoring", scoring_progress={"targets":10, "scored":4})
    with stats.connect(readonly=True) as db:
        catalog = {r["job_id"]:r for r in stats.task_catalog(db, {"a":job})}
    assert catalog["a"]["task_state"] == {"status":"scoring", "pending_ratings":6}
    assert catalog["project:p"]["task_state"]["status"] == "scoring"
    assert job.status == "grouping"
    job.status = "paused"
    with stats.connect(readonly=True) as db:
        paused = next(r for r in stats.task_catalog(db, {"a":job}) if r["job_id"] == "a")
    assert paused["task_state"]["status"] == "paused"
