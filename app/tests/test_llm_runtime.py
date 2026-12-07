import json
import functools
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from PIL import Image, ImageFilter

from pic_selecter import llm_judge as judge, llm_runtime as runtime, tycoon_pipeline as pipeline


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch, tmp_path):
    from pic_selecter import scheduler_v2
    scheduler_v2._SCOPES.clear()
    monkeypatch.setattr(pipeline, "run_tycoon_pipeline", functools.partial(pipeline.run_tycoon_pipeline, scoring_version="legacy"))
    monkeypatch.setenv("ARK_API_KEY", "offline-test-only")
    monkeypatch.setenv("ARK_BASE_URL", "https://offline.invalid/v1")
    monkeypatch.setenv("ARK_MAX_WORKERS", "3")
    monkeypatch.setenv("PIC_SELECTER_CONCURRENCY_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("PIC_SELECTER_REQUEST_LOG", str(tmp_path / "requests.jsonl"))
    monkeypatch.setattr(runtime, "_LIMITERS", {})
    monkeypatch.setattr(judge, "_client", lambda: pytest.fail("离线测试不能创建真实客户端"))


def response():
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="{}"))],
                           usage={"prompt_tokens": 12, "completion_tokens": 2})


class APIError(Exception):
    def __init__(self, status, message, body=None):
        super().__init__(message)
        self.status_code = status
        self.body = body


@pytest.mark.parametrize("error,kind", [
    (APIError(429, "余额不足或无可用资源包", {"error": {"code": "1113"}}), judge.BalanceInsufficientError),
    (APIError(429, "exhausted", {"code": "1113"}), judge.BalanceInsufficientError),
    (APIError(429, "insufficient_quota"), judge.BalanceInsufficientError),
    (APIError(401, "quota denied"), judge.AuthenticationError),
    (APIError(403, "too many requests"), judge.RateLimitError),
    (APIError(429, "当前访问量过大"), judge.RateLimitError),
])
def test_error_classification_precedes_throttling(monkeypatch, error, kind):
    monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: (_ for _ in ()).throw(error))
    value = runtime.limiter("free", "scoring")
    with pytest.raises(kind):
        judge._chat_once(None, "free", [])
    assert value.current_limit == (1 if kind is judge.RateLimitError else 2)
    assert judge._is_rate_limit_exc(error) is (kind is judge.RateLimitError)
    assert value._in_flight == 0


def test_retry_after_seconds_http_date_and_cap(monkeypatch):
    from email.utils import formatdate
    error = RuntimeError("rate limit")
    error.headers = {"Retry-After": "999"}
    assert judge.parse_retry_after(error, now=1000) == 999
    error.headers = {"retry-after": formatdate(1012, usegmt=True)}
    assert judge.parse_retry_after(error, now=1000) == 12
    error.headers = {"Retry-After": "invalid"}
    assert judge.parse_retry_after(error) is None


def test_retry_delay_applies_bounded_jitter(monkeypatch):
    monkeypatch.setattr("random.uniform", lambda low, high: high)
    error = RuntimeError()
    error.retry_after = 8
    assert judge.retry_delay(0, error, base=4) == 8
    assert judge.retry_delay(0, base=4) == 5


def test_transport_reports_rate_wait_and_clears_after_success(monkeypatch):
    control = runtime.TaskControl("free")
    monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: (_ for _ in ()).throw(APIError(429, "当前访问量过大")))
    with runtime.worker_scope(control):
        with pytest.raises(judge.RateLimitError):
            judge._chat_once_request(None, "free", [], defer_rate_limit=True)
        assert control.retry_status()["reason"] == "模型限流"
        # 准入等待在独立用例验证，这里直接解除冷却来验证成功后的提示清理。
        from pic_selecter import scheduler_v2
        for scope in scheduler_v2._SCOPES.values():
            scope.cooldown = 0
        monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: response())
        judge._chat_once_request(None, "free", [], defer_rate_limit=True)
    assert control.retry_status() == {}


def test_identity_separates_scoring_contexts(monkeypatch):
    a = runtime.identity("free", "scoring", {"image_side": 512, "granularity": "single"})
    b = runtime.identity("free", "scoring", {"image_side": 512, "granularity": "grid_2x2"})
    c = runtime.identity("free", "scoring", {"image_side": 384, "granularity": "grid_2x2"})
    assert len({a, b, c}) == 3


def test_probe_concurrency_decreases_by_two_and_verifies_each_level():
    calls = []

    def probe(limit):
        calls.append(limit)
        return limit <= 5

    assert runtime.probe_concurrency_decreasing(9, probe, verify_rounds=2) == 5
    assert calls == [9, 7, 5, 5]


def test_probe_concurrency_decreasing_rejects_all_failed_limits():
    with pytest.raises(RuntimeError, match="没有通过验证"):
        runtime.probe_concurrency_decreasing(4, lambda _limit: False)


def test_score_request_context_is_stable_across_single_fallback():
    expected = runtime.score_request_context(512, "grid_2x2", batch_size=4)
    assert runtime.score_request_context(512, "grid_2x2", batch_size=4) == expected
    assert expected == {
        "image_side": 512,
        "granularity": "grid_2x2",
        "context_version": runtime.SCORE_RUNTIME_CONTEXT_VERSION,
        "batch_size": 4,
    }
    assert runtime.identity("free", "scoring", expected) == runtime.identity(
        "free", "scoring", dict(expected))


def test_parallel_calls_bounds_submission_and_retries_only_failures(monkeypatch):
    monkeypatch.setenv("ARK_MAX_WORKERS", "2")
    submitted = []
    calls = {}
    control = runtime.TaskControl("offline")
    control.on_pause = lambda _reason: control.decide("retry")

    def work(index):
        submitted.append(index)
        calls[index] = calls.get(index, 0) + 1
        if index == 1 and calls[index] == 1:
            raise judge.LLMJudgeError("offline failure")
        return index

    result = list(pipeline._parallel_calls(work, [(i,) for i in range(5)], control, workers=2))
    assert len(submitted) <= 7
    assert calls[1] == 2
    assert all(calls[i] == 1 for i in (0, 2, 3, 4))
    assert sorted(value for _, value in result) == list(range(5))


def test_pipeline_runs_real_overlap_decrement_probe_and_reuses_probe_scores(monkeypatch, tmp_path):
    monkeypatch.setenv("ARK_MAX_WORKERS", "5")
    paths = [tmp_path / f"probe-{index}.jpg" for index in range(5)]
    infos = []
    for index, path in enumerate(paths):
        Image.new("RGB", (64, 48), (index * 30, 80, 120)).save(path)
        infos.append(SimpleNamespace(path=str(path), companions=[], timestamp=index, mtime=index))
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {
        "multi": [], "singles": [info.path for info in infos]})

    def load(info, *args, **kwargs):
        image = Image.new("RGB", (32, 24), "blue")
        image.info["source_path"] = info.path
        return image

    monkeypatch.setattr(pipeline, "_load", load)
    lock = threading.Lock()
    active = 0
    max_active = 0
    calls = []
    fail_at_three = True

    def score(image, model, **kwargs):
        nonlocal active, max_active, fail_at_three
        with lock:
            active += 1
            max_active = max(max_active, active)
            calls.append((image.info["source_path"], kwargs["runtime_context"]))
            if fail_at_three and active >= 3:
                fail_at_three = False
                fail = True
            else:
                fail = False
        try:
            threading.Event().wait(0.02)
            if fail:
                raise judge.RateLimitError("模拟并发阈值")
            return {"score_status": "scored", "scores": {key: 6 for key in judge.SCORE_DIMS},
                    "dimension_evidence": {key: "画面证据" for key in judge.SCORE_DIMS},
                    "total_score": 60, "stars": 1, "verdict": "reject",
                    "review_required": False, "genre": "风光"}
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(judge, "score_image", score)
    result = pipeline.run_tycoon_pipeline(
        infos, "free", score_granularity="single", cache_dir=tmp_path / "cache")
    context = runtime.score_request_context(512, "single", batch_size=1)
    record = json.loads(runtime.history_path().read_text())[runtime.identity(
        "free", "scoring", context)]
    assert max_active == 5
    assert record["version"] == 4
    assert record["probe_limit"] == 3
    assert record["observed_limit"] == 2
    assert record["safety_ratio"] == 0.8
    assert runtime.limiter("free", "scoring", context).current_limit == 2
    assert all(group["scores"][info.path]["score_status"] == "scored"
               for group, info in zip(result, infos))
    assert all(call_context == context for _, call_context in calls)


def test_fresh_probe_history_skips_repeated_probe(monkeypatch, tmp_path):
    context = runtime.score_request_context(512, "single", batch_size=1)
    value = runtime.limiter("free", "scoring", context)
    assert runtime.store_probe_result(value, 2, configured_ceiling=3) == 1
    runtime._LIMITERS.clear()
    loaded = runtime.limiter("free", "scoring", context)
    assert runtime.probe_is_fresh(loaded, ceiling=3)
    assert loaded.current_limit == 1


def test_real_request_overlap_and_history(monkeypatch):
    barrier = threading.Barrier(2)
    def transport(*args, **kwargs):
        barrier.wait(timeout=3)
        return response()
    monkeypatch.setattr(judge, "_chat_once_raw", transport)
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda _: judge._chat_once(None, "free", []), range(4)))
    record = json.loads(runtime.history_path().read_text())[runtime.identity("free", "scoring")]
    assert record["observed_limit"] == 2
    assert record["successes"] == 4
    runtime._LIMITERS.clear()
    assert runtime.limiter("free", "scoring").current_limit == 2
    log = [json.loads(line) for line in __import__("pathlib").Path(__import__("os").environ["PIC_SELECTER_REQUEST_LOG"]).read_text().splitlines()]
    assert max(r["in_flight_at_start"] for r in log) == 2
    assert all("offline-test-only" not in json.dumps(r) for r in log)


def test_serial_history_does_not_claim_configured_parallelism(monkeypatch):
    monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: response())
    for _ in range(3):
        judge._chat_once(None, "free", [])
    runtime._LIMITERS.clear()
    assert runtime.limiter("free", "scoring").current_limit == 1
    assert runtime.limiter("other", "scoring").current_limit == 2
    assert runtime.limiter("free", "grouping").current_limit == 2
    monkeypatch.setenv("ARK_API_KEY", "different-offline-key")
    assert runtime.limiter("free", "scoring").current_limit == 2


@pytest.mark.parametrize("record", [
    {"limit": 1, "successes": 100, "updated_at": 9999999999},
    {"version": 3, "observed_limit": 1, "successes": 2, "updated_at": 0},
    {"version": 3, "observed_limit": "1", "successes": 20, "updated_at": 0},
    [],
])
def test_unreliable_history_starts_at_configured_ceiling(record):
    runtime.history_path().write_text(json.dumps({runtime.identity(
        "free", "scoring", {"image_side": 512, "granularity": "single"}): record}))
    assert runtime.limiter("free", "scoring").current_limit == 2


def test_throttling_invalidates_previous_successes(monkeypatch):
    monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: response())
    for _ in range(3):
        judge._chat_once(None, "free", [])
    monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: (_ for _ in ()).throw(APIError(429, "rate limit")))
    with pytest.raises(judge.RateLimitError):
        judge._chat_once(None, "free", [])
    runtime._LIMITERS.clear()
    assert runtime.limiter("free", "scoring").current_limit == 2


def test_one_task_pause_blocks_queued_requests_and_requires_explicit_model(monkeypatch):
    monkeypatch.setenv("ARK_MAX_WORKERS", "1")
    paused = threading.Event()
    calls = []
    def transport(client, model, *args, **kwargs):
        calls.append(model)
        if model == "free":
            raise APIError(401, "invalid API key")
        return response()
    monkeypatch.setattr(judge, "_chat_once_raw", transport)
    control = runtime.TaskControl("free", on_pause=lambda error: paused.set())
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(control.invoke, lambda m: judge._chat_once(None, m, [])) for _ in range(2)]
        try:
            assert paused.wait(3)
            assert calls == ["free"]
            assert not any(f.done() for f in futures)
            with pytest.raises(ValueError):
                control.decide("model", "")
            assert calls == ["free"]
            control.decide("model", "user-selected")
            [f.result(timeout=15) for f in futures]
        finally:
            control.cancel()
    assert calls == ["free", "user-selected", "user-selected"]
    assert runtime.limiter("user-selected", "scoring")._history_successes == 2


def test_auth_balance_is_rechecked_twice_then_stops(monkeypatch):
    for kind in (judge.AuthenticationError, judge.BalanceInsufficientError):
        calls = []
        monkeypatch.setattr(judge, "_chat_once_raw", lambda *a, **kw: (
            calls.append(1) or (_ for _ in ()).throw(APIError(401 if kind is judge.AuthenticationError else 429,
                                                               "quota denied" if kind is judge.AuthenticationError else "insufficient_quota"))))
        control = runtime.TaskControl("offline")
        monkeypatch.setattr(judge, "retry_wait", lambda *a, **kw: None)
        with pytest.raises(kind):
            control.invoke(lambda model: judge._chat_once(None, model, [], task_type="grouping"))
        assert len(calls) == 3
        with pytest.raises(kind):
            control.invoke(lambda model: pytest.fail("认证/余额耗尽后不得继续请求"))


def test_task_control_cancel_wakes_and_blocks_future_calls():
    control = runtime.TaskControl("offline")
    control.cancel()
    with pytest.raises(runtime.TaskStopped):
        control.gate()


@pytest.mark.parametrize("kind", [judge.AuthenticationError, judge.BalanceInsufficientError])
def test_fatal_task_error_stops_all_queued_work(kind):
    control = runtime.TaskControl("free")
    with pytest.raises(kind):
        control.invoke(lambda m: (_ for _ in ()).throw(kind("停止")))
    with pytest.raises(kind):
        control.invoke(lambda m: pytest.fail("停止后不能调用"))


def test_explicit_fallback_list_never_authorizes_switch(monkeypatch):
    calls = []
    def fail(*args, **kwargs):
        calls.append(args[1])
        raise judge.RateLimitError("免费模型拥挤")
    monkeypatch.setattr(judge, "judge_image", fail)
    with pytest.raises(judge.RateLimitError):
        judge.judge_image_with_fallback(None, "free", fallback_models=["paid"])
    assert calls == ["free"]


def test_local_highres_analysis_does_not_mutate_image():
    import numpy as np
    from pic_selecter.local_technical import analyze
    image = Image.fromarray(np.random.default_rng(1).integers(0, 256, (768, 1024, 3), dtype=np.uint8))
    before = image.tobytes()
    sharp = analyze(image)
    blurred = analyze(image.filter(ImageFilter.GaussianBlur(5)))
    assert image.size == (1024, 768) and image.tobytes() == before
    assert sharp["laplacian_variance"] > blurred["laplacian_variance"]
    assert sharp["source_size"] == [1024, 768]
    assert sharp["accurate_focus_confirmed"] is False
    assert sharp["needs_review"] is False
    assert blurred["needs_review"] is True
    assert 0 <= sharp["highlight_clip_fraction"] <= 1
    assert analyze(Image.new("RGB", (1, 1)))["needs_review"] is True


def test_scoring_pipeline_uses_same_context_for_worker_and_requests(monkeypatch, tmp_path):
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (1200, 900), "gray").save(path)
    info = SimpleNamespace(path=str(path), companions=[], timestamp=0, mtime=0)
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": [], "singles": [str(path)]})
    calls = []

    def score(image, model, **kwargs):
        calls.append(kwargs["runtime_context"])
        return {"score_status": "scored", "scores": {k: 6 for k in judge.SCORE_DIMS},
                "dimension_evidence": {k: "画面证据" for k in judge.SCORE_DIMS},
                "total_score": 60, "stars": 1, "review_required": False}

    monkeypatch.setattr(judge, "score_image", score)
    result = pipeline.run_tycoon_pipeline(
        [info], "free", score_granularity="grid_2x2", cache_dir=tmp_path / "cache")
    expected = runtime.score_request_context(512, "grid_2x2", batch_size=4)
    assert calls == [expected]
    assert runtime.identity("free", "scoring", calls[0]) == runtime.identity(
        "free", "scoring", expected)
    assert result[0]["scores"][str(path)]["score_status"] == "scored"


def test_384_pipeline_sends_local_evidence_without_512_request(monkeypatch, tmp_path):
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (1200, 900), "gray").save(path)
    info = SimpleNamespace(path=str(path), companions=[], timestamp=0, mtime=0)
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": [], "singles": [str(path)]})
    calls = []
    def score(image, model, **kwargs):
        calls.append(kwargs)
        return {"score_status": "scored", "scores": {k: 6 for k in judge.SCORE_DIMS},
                "dimension_evidence": {k: "画面证据" for k in judge.SCORE_DIMS},
                "total_score": 60, "stars": 1, "review_required": False}
    monkeypatch.setattr(judge, "score_image", score)
    result = pipeline.run_tycoon_pipeline([info], "free", score_image_side=384, cache_dir=tmp_path / "cache")
    assert len(calls) == 1 and calls[0]["image_side"] == 384
    assert calls[0]["local_technical"]["source_size"] == [1200, 900]
    actual = result[0]["scores"][str(path)]
    assert actual["review_required"] is True
    assert actual["image_side"] == 384
    assert "review_image_side" not in actual
    pipeline.run_tycoon_pipeline([info], "free", score_image_side=384, cache_dir=tmp_path / "cache")
    assert len(calls) == 1


def test_scope_exclusion_survives_session_and_review_api(monkeypatch, tmp_path):
    import app as application
    paths = [str(tmp_path / f"{i}.jpg") for i in range(2)]
    score = {"score_status": "scored", "total_score": 80, "stars": 3, "verdict": "pass"}
    infos = [SimpleNamespace(path=p, companions=[], timestamp=0, mtime=0) for p in paths]
    monkeypatch.setattr(application, "_meta_entry", lambda info: {})
    monkeypatch.setattr(application, "save_state", lambda state: None)
    session = application.build_tycoon_ai_session(str(tmp_path), True, "rate", infos,
        [{"images": paths, "best": paths[0], "recommendation_status": "recommended", "scores": {paths[0]: score}}],
        1, 1, 1, "standard", "free", score_scope="selected_only")
    monkeypatch.setattr(application, "SESSION", session)
    monkeypatch.setattr(application, "JOB", None)
    data = application.app.test_client().get("/api/ai_review").get_json()
    second = data["photo_items"][1]
    assert second["score_status"] == "not_requested" and second["needs_review"] is False
    assert second["score"] is None and second["stars"] is None
    group = session.groups[0]
    restored = application._group_from_dict(__import__("dataclasses").asdict(group))
    assert restored.ai_unscored_paths == [paths[1]]
    assert application._ai_candidate_needs_review(restored, paths[1], None) is False
    restored.winner = paths[1]
    assert application._ai_candidate_needs_review(restored, paths[1], None) is True


def test_independent_grouping_batches_overlap_and_progress_is_monotonic(monkeypatch):
    infos = [SimpleNamespace(path=f"p{i}.jpg", timestamp=i, mtime=i, companions=[], phash="invalid") for i in range(23)]
    monkeypatch.setattr(pipeline, "_load", lambda *a, **kw: Image.new("RGB", (32, 32)))
    barrier = threading.Barrier(3)
    def grouping(images, model, **kwargs):
        barrier.wait(timeout=3)
        return {"groups": [], "singles": [item["id"] for item in images]}
    monkeypatch.setattr(judge, "group_batch", grouping)
    events = []
    result = pipeline.group_all(infos, "free", progress_cb=lambda *a: events.append(a))
    assert set(result["singles"]) == {info.path for info in infos}
    assert [e[1] for e in events] == [0, 1, 2, 3]


def test_picking_and_scoring_both_use_real_parallel_workers(monkeypatch, tmp_path):
    paths = [f"p{i}.jpg" for i in range(6)]
    infos = [SimpleNamespace(path=p, timestamp=i, mtime=i, companions=[]) for i, p in enumerate(paths)]
    groups = [paths[i:i+2] for i in range(0, 6, 2)]
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": groups, "singles": []})
    monkeypatch.setattr(pipeline, "_load", lambda *a, **kw: Image.new("RGB", (32, 32)))
    pick_barrier = threading.Barrier(3)
    score_barrier = threading.Barrier(3)
    context = runtime.score_request_context(512, "single", batch_size=1)
    identity = runtime.identity("free", "scoring", context)
    runtime.history_path().write_text(json.dumps({identity: {
        "version": 4, "limit": 3, "observed_limit": 3, "successes": 3,
        "updated_at": __import__("time").time(), "probe_limit": 3,
        "probe_ceiling": 3, "probe_at": __import__("time").time(),
        "safety_ratio": 0.8,
    }}))
    def picking(group, *args, **kwargs):
        pick_barrier.wait(timeout=3)
        return {"best": group[0], "runner_up": group[1], "reason": "构图", "losers": {},
                "recommendation_status": "recommended", "review_reasons": [], "rounds": []}
    def scoring(*args, **kwargs):
        score_barrier.wait(timeout=3)
        return {"score_status": "scored", "total_score": 80, "stars": 3}
    monkeypatch.setattr(pipeline, "_pick_for_group", picking)
    monkeypatch.setattr(judge, "score_image", scoring)
    events = []
    result = pipeline.run_tycoon_pipeline(infos, "free", score_scope="selected_only", progress_cb=lambda *a: events.append(a))
    assert sum(len(g["scores"]) for g in result) == 3
    assert [e[1] for e in events if e[0] == "picking"] == [1, 2, 3]


def test_saved_key_overrides_stale_environment_without_exposing_fragments(monkeypatch, tmp_path):
    import app as application
    saved = tmp_path / "ark_key"
    saved.write_text("saved-offline-key")
    monkeypatch.setattr(application, "ARK_KEY_FILE", saved)
    monkeypatch.setenv("ARK_API_KEY", "stale-offline-key")
    application._load_ark_key_from_file()
    import os
    assert os.environ["ARK_API_KEY"] == "saved-offline-key"
    assert application._mask_key(os.environ["ARK_API_KEY"]) == "已配置"
