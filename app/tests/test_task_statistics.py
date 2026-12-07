from concurrent.futures import ThreadPoolExecutor
import copy
from types import SimpleNamespace as NS

import pytest

from pic_selecter import task_statistics as stats, llm_judge, llm_runtime


def job():
    return NS(job_id="test-job", folder="/photos", llm_model="vision", worker_active=True, status="grouping")


def result(score=72):
    return dict(score_status="scored", total_score=score, stars=3, genre="风光", reason="左侧主体与背景形成明确关系")


def test_request_usage_unknown_dedup_and_reasoning_details():
    a = dict(attempt_id="one", timestamp=1, job_id="j", usage=dict(prompt_tokens=100, completion_tokens=30,
             total_tokens=130, completion_tokens_details=dict(reasoning_tokens=20), prompt_tokens_details=dict(cached_tokens=40)))
    stats.request_record(a)
    stats.request_record(a)
    with stats.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 1
    out = stats.usage_summary([a, dict(usage={}, error_type="Timeout")])
    assert out["total_tokens"] == 130 and out["reasoning_tokens"] == 20 and out["cached_tokens"] == 40
    assert out["usage_coverage"] == .5 and out["unknown_usage_requests"] == 1
    assert stats.usage_summary([{}])["total_tokens"] is None


def test_reported_queue_wait_is_summed_separately_from_average():
    out = stats.usage_summary([dict(queue_wait_seconds=3), {}, dict(queue_wait_seconds=9)])
    assert out["queue_wait_seconds"] == 12
    assert out["queue_wait_mean_seconds"] == 6
    assert stats.usage_summary([{}])["queue_wait_seconds"] is None


def test_pause_resume_and_restart_preserve_running_time(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(stats.time, "time", lambda: clock[0])
    j = job(); run = stats.begin(j)
    clock[0] = 110; stats.activity(run, False)
    clock[0] = 160; stats.activity(run, True, phase="scoring")
    clock[0] = 180; stats.activity(run, False, end=True)
    clock[0] = 300; second = stats.begin(j)
    clock[0] = 305; stats.activity(second, False, end=True)
    out = stats.read(stats.DATABASE)[0]
    assert out["active_seconds"] == 35 and out["scoring_active_seconds"] == 20
    assert out["elapsed_seconds"] == 205 and len(out["runs"]) == 2


def test_failed_and_retry_tokens_keep_unknown_and_support_split_usage():
    out = stats.usage_summary([dict(error_type="Timeout", retry_attempt=1)])
    assert out["failed_total_tokens"] is None and out["retry_total_tokens"] is None
    out = stats.usage_summary([dict(error_type="BadOutput", retry_attempt=1,
        usage=dict(prompt_tokens=12, completion_tokens=3))])
    assert out["failed_total_tokens"] == 15 and out["retry_total_tokens"] == 15
    assert out["estimated_unknown_tokens"] == 0
    assert stats.usage_summary([{}])["failed_total_tokens"] == 0


def test_history_partial_cohorts_and_identical_names_not_matched(tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "_identity", lambda p: p)
    j = job(); stats.begin(j)
    stats.photo(j.job_id, "/a/old.jpg", result(), baseline=True)
    stats.photo(j.job_id, "/a/partial.jpg", {}, baseline=True, partial=True)
    stats.photo(j.job_id, "/a/partial.jpg", result(70))
    stats.photo(j.job_id, "/a/new.jpg", result(75))
    stats.photo(j.job_id, "/a/new.jpg", result(76))
    out = stats.read(stats.DATABASE)[0]
    assert out["baseline_scored"] == 1 and out["new_scored"] == 2 and out["new_completed"] == 2
    assert out["full_new_scored"] == 1 and out["continued_samples"] == 1
    other = copy.deepcopy(out)
    other["photos"][0]["identity"] = "/b/old.jpg"
    comparison = stats.compare(out, other)
    assert comparison["paired"] == 2 and comparison["scored_pairs"] == 2


def test_concurrent_attempts_do_not_overwrite():
    def record(i):
        stats.request_record(dict(attempt_id=str(i), timestamp=i, job_id="j", usage=dict(total_tokens=10)))
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(record, range(30)))
    with stats.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 30


def test_parameter_fallback_is_two_physical_attempts(monkeypatch):
    j = job(); run = stats.begin(j)
    control = llm_runtime.TaskControl("vision"); stats.attach(control, j)
    monkeypatch.setattr(llm_runtime.LOCAL, "control", control, raising=False)
    monkeypatch.setattr(llm_runtime.LOCAL, "statistics_context", {"task_type":"scoring"}, raising=False)
    monkeypatch.setattr(llm_judge, "active_config", lambda: dict(provider="custom", base_url="https://example.test"))
    monkeypatch.setattr(llm_judge, "supports_thinking_flag", lambda cfg: False)
    monkeypatch.setattr(llm_judge, "_structured_output_format", lambda *a: (("test",), {"type":"json_schema"}) if not llm_judge._STRUCTURED_OUTPUT_REJECTED else (("test",), None))
    monkeypatch.setattr(llm_judge, "_is_output_format_unsupported", lambda e: True)
    monkeypatch.setattr(llm_judge, "_STRUCTURED_OUTPUT_REJECTED", set())
    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1: raise ValueError("unsupported response format")
        return NS(usage=dict(prompt_tokens=12, completion_tokens=3, total_tokens=15), id="response")
    llm_judge._chat_once_raw(NS(chat=NS(completions=NS(create=create))), "vision", [])
    report = stats.read(stats.DATABASE)[0]
    assert report["usage"]["requests"] == 2
    assert report["usage"]["total_tokens"] == 15 and report["usage"]["unknown_usage_requests"] == 1


def test_statistics_api_read_and_export(monkeypatch):
    import app
    j = job(); stats.begin(j); stats.photo(j.job_id, "/a.jpg", result())
    monkeypatch.setattr(app, "SCRIPT_TOKEN", None)
    with app.app.test_client() as client:
        response = client.get("/api/statistics")
        assert response.status_code == 200 and response.json["notes"]
        assert response.json["comparison_versions"] == ["2.3"]
        assert set(response.json["editions"]) == {"2.3"}
        assert "comparison" not in response.json
        exported = client.get("/api/statistics?export=1")
        assert exported.status_code == 200 and "attachment" in exported.headers["Content-Disposition"]


def test_content_filter_usage_still_counted():
    j = job(); stats.begin(j)
    control = llm_runtime.TaskControl("vision"); stats.attach(control, j)
    client = NS(chat=NS(completions=NS(create=lambda **kw: NS(id="blocked", usage={"total_tokens":17}, choices=[NS(finish_reason="content_filter")]))))
    stats.create(client, {"model":"vision"}, {"task_type":"scoring"}, control)
    assert stats.read(stats.DATABASE)[0]["usage"]["total_tokens"] == 17


def test_statistics_not_in_cache_cleanup_inventory(tmp_path):
    from pic_selecter import cache_cleanup
    stats.begin(job())
    plan = cache_cleanup.inventory(stats.DATABASE.parent, tmp_path)
    assert str(stats.DATABASE) not in {r["path"] for r in plan["entries"]}


def test_unmeasured_history_has_no_fabricated_time():
    import json
    with stats.connect() as db:
        db.execute("INSERT INTO jobs VALUES(?,?,?)", ("history", 100, json.dumps({})))
    out = stats.read(stats.DATABASE)[0]
    assert out["elapsed_seconds"] is None and out["active_seconds"] is None
    assert out["usage"]["total_tokens"] is None
    assert stats.usage_summary([dict(usage=dict(total_tokens=-3))])["total_tokens"] is None


def test_completed_totals_include_history_but_speed_excludes_provisional(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(stats.time, "time", lambda: clock[0])
    j = job(); stats.begin(j)
    stats.photo(j.job_id, "/old.jpg", result(), baseline=True)
    stats.photo(j.job_id, "/new.jpg", {**result(), "connection_id":"a", "model":"vision"})
    stats.photo(j.job_id, "/pending.jpg", dict(score_status="review", provisional_score=70, connection_id="a", model="vision"))
    stats.request_record(dict(attempt_id="a", timestamp=100, job_id=j.job_id, connection_id="a", model="vision"))
    clock[0] = 160
    report = stats.read(stats.DATABASE)[0]
    assert report["completed_count"] == 2
    assert report["new_scored"] == 2 and report["new_completed"] == 1
    assert report["photos_per_minute"] == 1
    assert report["providers"][0]["completed"] == 1


@pytest.mark.parametrize("progress,pending", [({}, None), ({"targets":0,"scored":0}, None),
    ({"targets":10,"scored":4}, 6), ({"targets":10,"scored":11}, 0)])
def test_statistics_live_state_uses_api_targets_not_folder_size(progress, pending):
    from flask import Flask
    j = job(); j.scoring_progress = progress; j.total = 1000; stats.begin(j)
    app = Flask(__name__)
    stats.install(app, {j.job_id:j}, {}, "2.3")
    payload = app.test_client().get("/api/statistics").json["editions"]["2.3"]
    assert payload["selected"]["task_state"] == dict(status="grouping", pending_ratings=pending)
    assert payload["jobs"][0]["task_state"] == payload["selected"]["task_state"]


def test_identity_requires_same_file_not_same_basename(tmp_path, monkeypatch):
    from pic_selecter import photo_cache
    monkeypatch.setattr(photo_cache, "lookup", lambda p: None)
    left, right = tmp_path/"a/photo.jpg", tmp_path/"b/photo.jpg"
    left.parent.mkdir(); right.parent.mkdir()
    left.touch(); right.touch()
    assert stats._identity(str(left)) != stats._identity(str(right))
    assert stats._identity(str(left)) == stats._identity(str(left))


def test_model_probe_not_charged_to_task(monkeypatch):
    import app
    j = job(); stats.begin(j)
    stats.request_record(dict(attempt_id="probe", timestamp=1, job_id=None, task_type="model_probe", usage=dict(total_tokens=42)))
    assert stats.read(stats.DATABASE)[0]["usage"]["total_tokens"] is None
    monkeypatch.setattr(app, "SCRIPT_TOKEN", None)
    with app.app.test_client() as client:
        payload = client.get("/api/statistics").json
    assert payload["image_probes"]["total_tokens"] == 42
