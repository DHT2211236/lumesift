"""B2 adds only a trailing translation instruction; English ratings remain intact."""
import copy
import json
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from pic_selecter import scoring_ordinal as ordinal, selection
from pic_selecter.grouper import ImageInfo


@pytest.fixture
def transport(tmp_path, monkeypatch):
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (120, 80), "green").save(path)
    info = ImageInfo(path=str(path), phash="0")
    calls = []
    response = dict(reason="The light draws attention to the subject.", prediction=1, confidence=.7,
                    reason_zh="光线将注意力引向主体。")
    monkeypatch.setattr(ordinal.wire.judge, "_client", lambda: None)

    def send(client, model, messages, **kwargs):
        calls.append(messages)
        result = dict(response)
        if messages[1]["content"][-1]["text"] == ordinal.QUESTION:
            result.pop("reason_zh", None)
        return NS(choices=[NS(finish_reason="stop", message=NS(content=json.dumps(result)))])

    monkeypatch.setattr(ordinal.wire.judge, "_chat_once_request", send)
    monkeypatch.setattr(ordinal.wire, "request_batch", lambda *a, **kw: pytest.fail("B2 must not classify images"))
    return info, calls, response


def test_b2_preserves_complete_original_prompt_and_one_image(transport):
    info, calls, response = transport
    profile = dict(primary="general", profile_id="general")
    _, baseline = ordinal.request([info], "mock", [profile])
    values, bilingual = ordinal.request([info], "mock", [profile], "bilingual_reason")
    assert calls[0][0] == calls[1][0] == dict(role="system", content=ordinal.SYSTEM)
    assert calls[0][1]["content"][:-1] == calls[1][1]["content"][:-1]
    assert calls[1][1]["content"][-1]["text"] == calls[0][1]["content"][-1]["text"] + ordinal.CHINESE_APPENDIX
    assert [part["type"] for part in calls[1][1]["content"]] == ["image_url", "text"]
    assert bilingual["image_payload_count"] == bilingual["image_count"] == 1
    assert bilingual["image_detail"] == baseline["image_detail"] == "low"
    assert bilingual["prompt_hash"] == ordinal.BILINGUAL_PROMPT_HASH != baseline["prompt_hash"]
    assert list(values.values()) == [response]


@pytest.mark.parametrize("translation", ["光线将注意力引向主体。", None, "", "   ", 12, []])
def test_translation_never_changes_rating_or_triggers_retry(transport, translation):
    import app
    info, calls, response = transport
    response["reason_zh"] = translation
    cfg = selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL, experiment_id="bilingual_reason"))
    checkpoint = {}
    result = ordinal.score_paths([info], [info.path], "mock", config=cfg, image_side=384,
        checkpoint_cb=lambda key, value: checkpoint.update({key: copy.deepcopy(value)}))
    record = result[info.path]
    assert len(calls) == 1 and record["image_side"] == 384
    assert ordinal.valid_record(record) and record["stars"] == 2
    assert record["reason"] == response["reason"] and record["confidence"] == .7
    assert not app._score_requires_review(record)
    expected = translation if isinstance(translation, str) and translation.strip() else ""
    assert record.get("reason_zh", "") == expected
    assert app._serialize_ai_score(record)["reason_zh"] == expected
    restored = ordinal.score_paths([info], [info.path], "mock", config=cfg, checkpoint=json.loads(json.dumps(checkpoint)), image_side=384)
    assert restored == result and len(calls) == 1


def test_b0_cache_does_not_impersonate_b2_translation(transport):
    info, calls, response = transport
    checkpoint = {}
    save = lambda key, value: checkpoint.update({key: copy.deepcopy(value)})
    baseline = ordinal.score_paths([info], [info.path], "mock",
        config=selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL, experiment_id="baseline")), checkpoint_cb=save)
    bilingual = ordinal.score_paths([info], [info.path], "mock",
        config=selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL, experiment_id="bilingual_reason")),
        checkpoint=checkpoint)
    assert len(calls) == 2
    assert baseline[info.path]["evaluation_id"] != bilingual[info.path]["evaluation_id"]
    assert "reason_zh" not in baseline[info.path]
    assert bilingual[info.path]["reason_zh"] == response["reason_zh"]


def test_b0_contract_stays_strict_and_b2_still_rejects_bad_ratings():
    value = dict(reason="English", prediction=1, confidence=.7, reason_zh="中文")
    with pytest.raises(ValueError):
        ordinal.validate(value)
    for change in (dict(prediction=True), dict(confidence=2), dict(reason=""), dict(extra="unexpected")):
        with pytest.raises(ValueError):
            ordinal.validate(value | change, bilingual=True)
