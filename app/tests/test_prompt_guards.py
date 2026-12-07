"""捕获实际发送文本，验证约束覆盖单图、拼图、合并分类和重试。"""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from pic_selecter import scoring_pipeline_v42 as wire, scoring_v42 as scoring
from pic_selecter import scoring_contracts_v42 as contract
from test_v42 import PROFILE, classification, observation


@pytest.fixture
def captured_request(monkeypatch, tmp_path):
    monkeypatch.setattr(wire, "DATA", tmp_path / "audit")
    monkeypatch.setattr(wire.judge, "_client", lambda: None)
    captured = {}

    def transport(client, model, messages, **kwargs):
        captured.update(messages=messages, kwargs=kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps(captured["response"])), finish_reason="stop")])

    monkeypatch.setattr(wire.judge, "_chat_once_request", transport)
    return captured


def make_photos(tmp_path, count):
    infos = []
    for index in range(count):
        path = tmp_path / f"{index}.jpg"
        Image.new("RGB", (240, 160), (index * 20, 80, 90)).save(path)
        infos.append(SimpleNamespace(path=str(path), companions=[]))
    return infos


@pytest.mark.parametrize("layout,count", [("single", 1), ("grid_2x2", 4), ("grid_3x3", 9)])
@pytest.mark.parametrize("dimension", ["D1", "D8", "D12"])
def test_guards_in_actual_art_requests(tmp_path, captured_request, layout, count, dimension):
    infos = make_photos(tmp_path, count)
    values = [observation(scoring.photo_id(i.path), PROFILE["profile_id"], dimension=dimension) for i in infos]
    if dimension == "D1":
        for value in values:
            value["classification"] = classification(value["photo_id"])
    captured_request["response"] = {"results": values}
    results, meta = wire.request_batch(infos, "mock", "observe", [PROFILE] * count,
        side=384, granularity=layout, dimension=dimension, artistic=True,
        hybrid_start=dimension == "D1", output_attempt=1, retry_reason="缺少必填字段")
    assert all(not isinstance(v, Exception) for v in results.values())
    system = captured_request["messages"][0]["content"]
    prompt = captured_request["messages"][1]["content"][0]["text"]
    assert wire.SCORING_GUARD_SYSTEM in system
    assert prompt.startswith(wire.SCORING_GUARD_OPEN)
    assert wire.SCORING_GUARD_CLOSE in prompt
    for text in (system, prompt):
        assert text.count("逐张独立；不比较、不排名、不拉分。") >= 2
        assert "约60/100" not in text
    assert prompt.index("上次具体格式错误") < prompt.index(wire.SCORING_GUARD_CLOSE)
    assert prompt.endswith("本次仅观察艺术；技术执行由本地检测，不得在艺术维度再次扣技术分，也不能改写成other重复扣分。")
    schema = captured_request["kwargs"]["response_schema"]["properties"]["results"]["items"]
    assert schema["properties"]["dimensions"]["items"]["properties"]["id"]["enum"] == [dimension]
    assert ("classification" in schema["required"]) == (dimension == "D1")
    if dimension == "D1":
        assert prompt.index("题材D1解释") < prompt.index(wire.SCORING_GUARD_CLOSE)
        assert all(v["_classification"]["photo_id"] == pid for pid, v in results.items())
    audit = json.loads(Path(meta["contract_audit_path"]).read_text())
    assert len(audit["manifest"]) == count
    for info, item in zip(infos, audit["manifest"]):
        assert item["photo_id"] == scoring.photo_id(info.path)
        assert item["rubric_id"] == PROFILE["profile_id"]
    expected_hash = hashlib.sha256((system + "\n" + prompt).encode()).hexdigest()
    assert meta["prompt_text_sha256"] == audit["response_meta"]["prompt_text_sha256"] == expected_hash
    assert meta["prompt_guard_version"] == audit["response_meta"]["prompt_guard_version"] == wire.PROMPT_GUARD_VERSION


@pytest.mark.parametrize("stage,dimension", [("observe", None), ("review", "D4")])
def test_guards_also_cover_legacy_and_review(tmp_path, captured_request, stage, dimension):
    infos = make_photos(tmp_path, 1)
    pid = scoring.photo_id(infos[0].path)
    captured_request["response"] = {"results": [observation(pid, PROFILE["profile_id"], dimension=dimension)]}
    results, _ = wire.request_batch(infos, "mock", stage, [PROFILE], side=512, dimension=dimension)
    assert not isinstance(results[pid], Exception)
    assert wire.SCORING_GUARD_SYSTEM in captured_request["messages"][0]["content"]
    assert captured_request["messages"][1]["content"][0]["text"].endswith(wire.SCORING_GUARD_CLOSE)


def test_standalone_classification_keeps_its_own_contract(tmp_path, captured_request):
    infos = make_photos(tmp_path, 1)
    pid = scoring.photo_id(infos[0].path)
    captured_request["response"] = {"results": [classification(pid)]}
    results, meta = wire.request_batch(infos, "mock", "classify", [None], side=512)
    assert not isinstance(results[pid], Exception)
    assert wire.SCORING_GUARD_SYSTEM not in captured_request["messages"][0]["content"]
    assert wire.SCORING_GUARD_CLOSE not in captured_request["messages"][1]["content"][0]["text"]
    assert "response_schema" not in captured_request["kwargs"]
    assert "prompt_guard_version" not in meta


@pytest.mark.parametrize("bad_field", ["winner", "ranking", "missing_evidence"])
def test_invalid_output_still_rejected_without_losing_other_photo(tmp_path, captured_request, bad_field):
    infos = make_photos(tmp_path, 2)
    values = [observation(scoring.photo_id(i.path), PROFILE["profile_id"], dimension="D4") for i in infos]
    if bad_field == "missing_evidence":
        values[0]["dimensions"][0]["Q1"].update(state="y", evidence_ids=[])
    else:
        values[0][bad_field] = True
    captured_request["response"] = {"results": values}
    results, _ = wire.request_batch(infos, "mock", "observe", [PROFILE] * 2,
        side=384, dimension="D4", granularity="grid_2x2", artistic=True)
    assert isinstance(results[values[0]["photo_id"]], contract.ContractError)
    assert not isinstance(results[values[1]["photo_id"]], Exception)
