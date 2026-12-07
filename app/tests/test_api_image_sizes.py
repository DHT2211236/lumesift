"""Verify the encoded API payload, retry/resume identity and unchanged source/cache."""
import base64
import copy
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from pic_selecter import scoring_ordinal as ordinal, selection, photo_cache
from pic_selecter.grouper import ImageInfo


@pytest.mark.parametrize("side", [256, 384, 512])
@pytest.mark.parametrize("experiment", ["baseline", "bilingual_reason"])
def test_encoded_api_size_retry_resume_and_cache_isolation(tmp_path, monkeypatch, side, experiment):
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (3200, 1800), "green").save(path)
    info = ImageInfo(path=str(path), phash="0")
    monkeypatch.setattr(photo_cache, "ROOT", tmp_path / "cache")
    monkeypatch.setattr(ordinal.wire, "DATA", tmp_path / "audit")
    monkeypatch.setattr(ordinal.wire.judge, "_client", lambda: None)
    monkeypatch.setattr(ordinal.wire.judge, "retry_delay", lambda *a, **kw: 0)
    monkeypatch.setattr(ordinal.wire, "request_batch", lambda *a, **kw: pytest.fail("No extra classification"))
    photo_cache.ensure(str(path))
    cached_path = Path(photo_cache.lookup(str(path))["image_path"])
    source_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    cache_hash = hashlib.sha256(cached_path.read_bytes()).hexdigest()
    calls = []

    def send(client, model, messages, **kwargs):
        image_parts = [c for c in messages[1]["content"] if c["type"] == "image_url"]
        assert len(image_parts) == 1
        with Image.open(io.BytesIO(base64.b64decode(image_parts[0]["image_url"]["url"].split(",", 1)[1]))) as image:
            calls.append(image.size)
        assert messages[0]["content"] == ordinal.SYSTEM
        expected = ordinal.QUESTION + (ordinal.CHINESE_APPENDIX if experiment == "bilingual_reason" else "")
        assert messages[1]["content"][-1]["text"] == expected
        payload = dict(reason="Visible subject and light.", prediction=1, confidence=.8)
        if experiment == "bilingual_reason":
            payload["reason_zh"] = "可见的主体和光线。"
        # A malformed first response exercises the real request retry path.
        raw = "{}" if len(calls) == 1 else json.dumps(payload)
        return NS(choices=[NS(finish_reason="stop", message=NS(content=raw))])

    monkeypatch.setattr(ordinal.wire.judge, "_chat_once_request", send)
    cfg = selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL, experiment_id=experiment))
    checkpoint = {}
    result = ordinal.score_paths([info], [info.path], "mock", config=cfg, image_side=side,
        checkpoint_cb=lambda k, v: checkpoint.update({k: copy.deepcopy(v)}))
    assert len(calls) == 2 and all(max(size) == side for size in calls)
    assert all(abs(width / height - 16 / 9) < .02 for width, height in calls)
    assert result[info.path]["image_side"] == side
    assert result[info.path]["stars"] == 2 and ordinal.valid_record(result[info.path])
    restored = ordinal.score_paths([info], [info.path], "mock", config=cfg,
                                   image_side=side, checkpoint=copy.deepcopy(checkpoint))
    assert restored == result and len(calls) == 2
    other_side = 512 if side != 512 else 256
    changed = ordinal.score_paths([info], [info.path], "mock", config=cfg,
                                 image_side=other_side, checkpoint=copy.deepcopy(checkpoint))
    assert len(calls) == 3 and max(calls[-1]) == other_side
    assert changed[info.path]["evaluation_id"] != result[info.path]["evaluation_id"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == source_hash
    assert hashlib.sha256(cached_path.read_bytes()).hexdigest() == cache_hash
    with Image.open(cached_path) as image:
        assert max(image.size) == 2048


@pytest.mark.parametrize("side", [True, 256.0, "256", None, 0, 128, 1024])
def test_invalid_api_size_rejected_before_request(monkeypatch, side):
    monkeypatch.setattr(ordinal.wire.judge, "_client", lambda: pytest.fail("Invalid input reached transport"))
    with pytest.raises(ValueError, match="评分尺寸"):
        ordinal.score_paths([], [], "mock", config={}, image_side=side)
    with pytest.raises(ValueError, match="评分尺寸"):
        ordinal.request([], "mock", [], side=side)
