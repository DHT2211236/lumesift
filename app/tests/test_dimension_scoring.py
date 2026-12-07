"""逐维输出、持久化、独立复核与旧结果复用；仅使用本地图片及模拟API。"""
import copy
import json
from types import SimpleNamespace

import pytest
from PIL import Image

import app
from pic_selecter import scoring_pipeline_v42 as pipeline, scoring_contracts_v42 as contract, scoring_v42 as scoring
from pic_selecter.llm_runtime import TaskStopped, TaskControl
from test_v42 import observation, classification, PROFILE, issue


@pytest.fixture
def photo(tmp_path, monkeypatch):
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (40, 30), "red").save(path)
    info = SimpleNamespace(path=str(path), companions=[])
    monkeypatch.setattr(pipeline, "DATA", tmp_path / "audit")
    return info


def offline_request(info, model, stage, profile=None, **kwargs):
    pid = scoring.photo_id(info.path)
    value = classification(pid) if stage == "classify" else observation(pid, profile["profile_id"], dimension=kwargs["dimension"])
    return value, {"request_id": f"{model}-{stage}-{kwargs.get('dimension')}"}


def test_cancel_after_nine_dimensions_resumes_last_three_then_blind_review(photo, monkeypatch, tmp_path):
    checkpoint, calls, progress = {}, [], []
    def request(info, model, stage, profile=None, **kwargs):
        dimension = kwargs.get("dimension")
        if stage == "observe" and dimension == "D10":
            raise TaskStopped("用户终止")
        calls.append((stage, dimension))
        return offline_request(info, model, stage, profile, **kwargs)
    monkeypatch.setattr(pipeline, "request", request)
    save = lambda key, value: checkpoint.update({key: copy.deepcopy(value)})
    with pytest.raises(TaskStopped):
        pipeline.score_paths([photo], [photo.path], "offline", checkpoint_cb=save, cache_dir=tmp_path/"cache", workers=1)
    state = checkpoint["v42_stages"][photo.path]
    assert list(state["dimension_round"]["dimensions"]) == list(contract.DIMENSIONS[:9])
    assert not state["rounds"] and not state.get("result")
    job = app.JobState(folder=str(tmp_path), dry_run=True, job_id="offline")
    assert app._restore_scoring_progress(job, checkpoint)
    assert job.ai_done == 0 and job.score_events[photo.path]["ai"]["dimension_progress"]["completed"] == 9
    calls.clear()
    def continued(info, model, stage, profile=None, **kwargs):
        calls.append((stage, kwargs.get("dimension")))
        assert "rounds" not in profile and "score" not in profile and "reason" not in kwargs
        return offline_request(info, model, stage, profile, **kwargs)
    monkeypatch.setattr(pipeline, "request", continued)
    records = pipeline.score_paths([photo], [photo.path], "offline", checkpoint=checkpoint, checkpoint_cb=save,
        cache_dir=tmp_path/"cache", workers=1, progress_cb=lambda *event: progress.append(event))
    assert calls == [("observe", d) for d in contract.DIMENSIONS[9:]] + [("observe", d) for d in contract.DIMENSIONS]
    record = records[photo.path]
    assert record["total_score"] == 60 and len(record["rounds"]) == 2
    assert progress[0][4]["restored_scores"][0]["dimension_progress"]["completed"] == 9
    assert all("reason" in d[k] for r in record["rounds"] for d in r["dimensions"] for k in ("Q1", "Q2", "R"))
    calls.clear()
    pipeline.score_paths([photo], [photo.path], "offline", checkpoint=checkpoint, cache_dir=tmp_path/"cache")
    assert not calls


def test_failed_dimension_is_deferred_then_filled_without_repeating_saved_dimensions(photo, monkeypatch, tmp_path):
    checkpoint, calls = {}, []
    monkeypatch.setattr(pipeline.judge, "retry_delay", lambda *a, **kw: 0)
    def request(info, model, stage, profile=None, **kwargs):
        if stage != "classify":
            calls.append((kwargs["dimension"], kwargs["output_attempt"]))
            if kwargs["dimension"] == "D4" and kwargs["output_attempt"] == 0 and len(calls) < 13:
                raise contract.ContractError("判断原因缺失")
        return offline_request(info, model, stage, profile, **kwargs)
    monkeypatch.setattr(pipeline, "request", request)
    save = lambda k,v: checkpoint.update({k:copy.deepcopy(v)})
    result = pipeline.score_paths([photo], [photo.path], "offline", checkpoint_cb=save, cache_dir=tmp_path/"cache")[photo.path]
    assert calls == [(d, 0) for d in contract.DIMENSIONS] + [("D4", 1)] + [(d, 0) for d in contract.DIMENSIONS]
    assert not checkpoint["v42_stages"][photo.path]["auto_retry"]
    assert result["total_score"] == 60


def test_partial_round_from_old_model_never_combines_with_new_model(photo, monkeypatch, tmp_path):
    checkpoint = {}
    def request(info, model, stage, profile=None, **kwargs):
        if kwargs.get("dimension") == "D4":
            raise TaskStopped("取消")
        return offline_request(info, model, stage, profile, **kwargs)
    monkeypatch.setattr(pipeline, "request", request)
    with pytest.raises(TaskStopped):
        pipeline.score_paths([photo], [photo.path], "old", checkpoint_cb=lambda k,v:checkpoint.update({k:copy.deepcopy(v)}), cache_dir=tmp_path/"cache")
    calls = []
    def continued(info, model, stage, profile=None, **kwargs):
        calls.append((stage, kwargs.get("dimension")))
        return offline_request(info, model, stage, profile, **kwargs)
    monkeypatch.setattr(pipeline, "request", continued)
    checkpoint["resume_successful_stages"] = True
    result = pipeline.score_paths([photo], [photo.path], "new", checkpoint=checkpoint, cache_dir=tmp_path/"cache")[photo.path]
    assert calls == [("observe", d) for d in contract.DIMENSIONS] * 2
    assert result["model"] == "new" and result["total_score"] == 60


def test_wire_schema_only_requests_current_dimension_and_validates_reasons(photo, monkeypatch):
    seen = []
    monkeypatch.setattr(pipeline.judge, "_client", lambda: object())
    def transport(client, model, messages, **kwargs):
        seen.append((messages, kwargs))
        pipeline.llm_runtime.LOCAL.last_response = {"finish_reason": "stop"}
        raw = observation(scoring.photo_id(photo.path), "general", dimension="D9")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"results": [raw]})), finish_reason="stop")])
    monkeypatch.setattr(pipeline.judge, "_chat_once_request", transport)
    for attempt in (0, 1):
        value, _ = pipeline.request(photo, "offline", "observe", PROFILE, dimension="D9", output_attempt=attempt)
        assert value["dimensions"][0]["id"] == "D9"
    for messages, kwargs in seen:
        prompt = messages[1]["content"][0]["text"]
        assert "D9 对焦" in prompt and "D1 视觉重心与层级" not in prompt and "D10 色彩/灰阶" not in prompt
        assert "D1看" not in prompt and "D9" in messages[0]["content"]
        schema = kwargs["response_schema"]["properties"]["results"]["items"]["properties"]["dimensions"]
        assert schema["minItems"] == schema["maxItems"] == 1
        assert schema["items"]["properties"]["id"]["enum"] == ["D9"]
        assert "reason" in schema["items"]["properties"]["Q1"]["required"]
        assert messages[1]["content"][2]["type"] == "image_url"
    assert [kwargs["base_max_tokens"] for _,kwargs in seen] == [2400,4800]


@pytest.mark.parametrize("mutate", [lambda x:x["dimensions"][0]["Q1"].pop("reason"),
    lambda x:x["dimensions"][0]["Q1"].update(reason=""),
    lambda x:x["dimensions"][0].update(id="D2"),
    lambda x:x["dimensions"].append(copy.deepcopy(x["dimensions"][0])),
    lambda x:x["dimensions"][0]["Q1"].update(state="y",evidence_ids=["wrong-photo"]),
    lambda x:x.update(issues=[issue("D1",kind="focus",correction=False)])])
def test_per_dimension_contract_rejects_invalid_parameters(mutate):
    raw = observation(dimension="D1")
    mutate(raw)
    with pytest.raises(contract.ContractError):
        contract.observations({"results": [raw]}, {"p":"general"}, "D1")


def test_duplicate_json_fields_are_rejected():
    with pytest.raises(contract.ContractError, match="JSON字段重复"):
        pipeline.strict_json('{"results":[],"results":[1]}')


def test_unknown_retains_no_formal_score_and_is_not_zero(photo, monkeypatch, tmp_path):
    def request(info, model, stage, profile=None, **kwargs):
        value, meta = offline_request(info, model, stage, profile, **kwargs)
        if kwargs.get("dimension") == "D9":
            value["dimensions"][0]["Q1"].update(state="u", limitation="远处眼睛细节不足")
        return value, meta
    monkeypatch.setattr(pipeline, "request", request)
    result = pipeline.score_paths([photo], [photo.path], "offline", cache_dir=tmp_path/"cache")[photo.path]
    assert result["total_score"] is result["provisional_score"] is result["stars"] is None
    assert len(result["rounds"]) == 3 and result["score_status"] == "unresolved"
    assert result["scores"]["D9"] != 0 and result["score_range"]


def test_completed_legacy_observations_are_reused_without_twelve_new_requests(photo, monkeypatch, tmp_path):
    checkpoint = {}
    def request(info, model, stage, profile=None, **kwargs):
        if stage != "classify":
            raise TaskStopped("旧任务已分类")
        return offline_request(info, model, stage, profile, **kwargs)
    monkeypatch.setattr(pipeline, "request", request)
    with pytest.raises(TaskStopped):
        pipeline.score_paths([photo],[photo.path],"offline",checkpoint_cb=lambda k,v:checkpoint.update({k:copy.deepcopy(v)}),cache_dir=tmp_path/"cache")
    state = checkpoint["v42_stages"][photo.path]
    state.pop("dimension_round", None)
    state["rounds"] = [observation(scoring.photo_id(photo.path), state["profile"]["profile_id"])]
    calls = []
    def continued(*args, **kwargs):
        calls.append(kwargs.get("dimension"))
        return offline_request(*args, **kwargs)
    monkeypatch.setattr(pipeline, "request", continued)
    result = pipeline.score_paths([photo],[photo.path],"offline",checkpoint=checkpoint,cache_dir=tmp_path/"cache")[photo.path]
    assert calls == list(contract.DIMENSIONS) and result["total_score"] == 60


def test_image_preview_is_reused_between_dimension_requests(photo, monkeypatch):
    pipeline.image_preview.cache_clear()
    from pic_selecter import grouper
    original = grouper._load_image_for_analysis
    calls = []
    def load(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)
    monkeypatch.setattr(grouper, "_load_image_for_analysis", load)
    identity = ((1,1),)
    first = pipeline.image_preview(photo.path, (), identity, 1280)
    assert pipeline.image_preview(photo.path, (), identity, 1280) == first and len(calls) == 1
    pipeline.image_preview(photo.path, (), ((2,1),), 1280)
    assert len(calls) == 2 and pipeline.image_preview.cache_info().maxsize == 8
