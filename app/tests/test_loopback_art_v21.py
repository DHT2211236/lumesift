"""CP17：回环服务对默认 Hybrid 一次性多维合同（scoring_art_v21.request_all，Chat Completions）的回包，
经应用自身 request_all 校验（逐张逐维）后完整可用。无需 openai SDK／torch，沙箱可运行。"""
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).with_name("helpers")))
from loopback_llm import LoopbackLLM, FakeOpenAIClient  # noqa: E402
from pic_selecter import scoring_art_v21 as art, scoring_pipeline_v42 as wire, scoring_v42 as scoring  # noqa: E402
from pic_selecter import hybrid_pipeline as hybrid, grouper  # noqa: E402


def _infos(tmp_path, n):
    out = []
    for i in range(n):
        p = tmp_path / f"art-{i}.jpg"; Image.new("RGB", (100, 80), (40 * i, 120, 90)).save(p)
        out.append(grouper.ImageInfo(str(p), "0", quality=dict(local_measurement=dict(laplacian_variance=500, needs_review=False,
                   highlight_clip_fraction=.01, shadow_clip_fraction=.01, noise_residual_mad=1))))
    return out


def test_loopback_art_all_contract_validates_through_request_all(tmp_path, monkeypatch):
    monkeypatch.setattr(wire, "DATA", tmp_path / "audit")
    infos = _infos(tmp_path, 2)
    llm = LoopbackLLM({scoring.photo_id(i.path) for i in infos})
    monkeypatch.setattr(wire.judge, "_client", lambda: FakeOpenAIClient(llm))
    values, meta = art.request_all(infos, "fixture-vision-1", [hybrid.GENERAL] * 2)
    assert len(llm.log) == 1 and llm.log[0]["stage"] == "art_all" and llm.log[0]["status"] == 200, llm.log
    assert set(llm.log[0]["dims"]) == set(art.RUBRIC)
    for info in infos:
        got = values[scoring.photo_id(info.path)]
        assert set(got) >= set(art.RUBRIC), (sorted(got), meta)
