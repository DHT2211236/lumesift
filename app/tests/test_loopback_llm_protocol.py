"""CP15：回环服务回包与应用 v42 协议的离线一致性（无需 openai SDK／torch，沙箱可运行）。
真实 scoring_pipeline_v42.score_paths 与 llm_judge 的 Chat／Responses 转换代码；只把 SDK 客户端换成 FakeOpenAIClient。"""
import sys
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

sys.path.insert(0, str(Path(__file__).with_name("helpers")))
from loopback_llm import LoopbackLLM, FakeOpenAIClient  # noqa: E402
from pic_selecter import scoring_pipeline_v42 as pipeline, scoring_v42 as scoring  # noqa: E402


def test_loopback_replies_satisfy_v42_protocol(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "DATA", tmp_path / "audit")
    paths = []
    for i in range(3):
        p = tmp_path / f"syn-{i}.jpg"; Image.new("RGB", (96, 64), (30 * i, 120, 200)).save(p); paths.append(str(p))
    llm = LoopbackLLM({scoring.photo_id(p) for p in paths})
    client = FakeOpenAIClient(llm)
    monkeypatch.setattr(pipeline.judge, "_client", lambda: client)
    monkeypatch.setattr(pipeline.judge, "retry_delay", lambda *a, **k: 0)
    infos = [SimpleNamespace(path=p, companions=[]) for p in paths]
    out = pipeline.score_paths(infos, paths, "fixture-vision-1", cache_dir=tmp_path / "cache", progress_cb=lambda *a: None)
    assert {Path(k).name: v.get("score_status") for k, v in out.items()} == {Path(p).name: "scored" for p in paths}
    assert llm.log, "未发出任何请求"
    assert all(e["error"] is None for e in llm.log), [e for e in llm.log if e["error"]][:3]
    assert "classify" in {e["stage"] for e in llm.log}
    counts = llm.excess_requests()
    assert counts["excess"] == 0 and counts["invalid"] == 0, counts
