import json
import copy
import functools
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from PIL import Image

from pic_selecter import llm_judge, tycoon_pipeline as pipeline


@pytest.fixture(autouse=True)
def _offline_only(monkeypatch):
    # 本文件保留1.0评分合同回归；2.0评分/调度在test_v42中独立验收。
    monkeypatch.setattr(pipeline, "run_tycoon_pipeline", functools.partial(pipeline.run_tycoon_pipeline, scoring_version="legacy"))
    monkeypatch.setattr(pipeline, "rerate_paths", functools.partial(pipeline.rerate_paths, scoring_version="legacy"))
    monkeypatch.setattr(llm_judge, "_client",
                        lambda: pytest.fail("离线测试禁止创建真实模型客户端"))
    monkeypatch.setattr(llm_judge, "_default_fallback_models", lambda model: [])
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda *args, **kwargs: pytest.fail("测试必须使用内存图片，禁止读照片"))


def _info(path, phash="0000000000000000", timestamp=0):
    return SimpleNamespace(path=path, phash=phash, timestamp=timestamp,
                           mtime=timestamp, companions=[])


def _solid(color, size=(1200, 600)):
    return Image.new("RGB", size, color)


@pytest.mark.parametrize("response", [
    {}, {"groups": []}, {"singles": [1, 2, 3, 4]},
    {"groups": [], "singles": []},
    {"groups": [[1, 2]], "singles": [3]},
    {"groups": [[1, 2]], "singles": [2, 3, 4]},
    {"groups": [[1]], "singles": [2, 3, 4]},
    {"groups": ["1,2"], "singles": [3, 4]},
    *[{"groups": [[1, value]], "singles": [3, 4]}
      for value in (True, False, 2.0, "2", 0, -1, 99, None)],
])
def test_group_batch_rejects_incomplete_or_invalid_partition(monkeypatch, response):
    monkeypatch.setattr(llm_judge, "_grid_chat", lambda *a, **kw: response)
    images = [{"id": name, "img": _solid("red", (20, 20))} for name in "abcd"]
    with pytest.raises(llm_judge.LLMJudgeError):
        llm_judge.group_batch(images, "offline")


@pytest.mark.parametrize("response,expected", [
    ({"groups": [{"members": [1, 2]}], "singles": [3, 4]},
     {"groups": [["a", "b"]], "singles": ["c", "d"]}),
    ({"groups": [], "singles": [1, 2, 3, 4]},
     {"groups": [], "singles": list("abcd")}),
])
def test_group_batch_preserves_complete_partition_including_zero_groups(monkeypatch, response, expected):
    monkeypatch.setattr(llm_judge, "_grid_chat", lambda *a, **kw: response)
    images = [{"id": name, "img": _solid("red", (20, 20))}
              for name in "abcd"]

    result = llm_judge.group_batch(images, "offline")

    assert result == expected
    flattened = [item for group in result["groups"] for item in group]
    flattened.extend(result["singles"])
    assert sorted(flattened) == list("abcd")
    assert len(flattened) == len(set(flattened))


def test_cancel_persist_and_resume_requests_only_missing_batch(monkeypatch, tmp_path):
    import app as server
    monkeypatch.setattr(server, "_work_dir_for", lambda folder: tmp_path / "state")
    monkeypatch.setattr(pipeline, "worker_ceiling", lambda: 1)
    monkeypatch.setattr(pipeline, "_load", lambda *a: _solid("blue", (20, 20)))
    infos = [_info(str(tmp_path / f"{i}.jpg"), "invalid", i) for i in range(16)]
    config = {"engine": "tycoon", "model": "offline"}
    checkpoint, calls, events = {}, [], []

    def save(stage, value):
        checkpoint[stage] = copy.deepcopy(value)
        server.save_ai_checkpoint(str(tmp_path), config, infos, checkpoint, job_id="offline-resume")

    def group(batch, *a, **kw):
        paths = [item["id"] for item in batch]
        calls.append(paths)
        if len(calls) == 2:
            raise pipeline.TycoonCancel()
        return {"groups": [], "singles": paths}

    monkeypatch.setattr(llm_judge, "group_batch", group)
    with pytest.raises(pipeline.TycoonCancel):
        pipeline.group_all(infos, "offline", checkpoint_cb=save)
    checkpoint = server.load_ai_checkpoint(str(tmp_path), config, infos, job_id="offline-resume")
    assert list(checkpoint["groups"]) == ["0"]
    calls.clear()
    result = pipeline.group_all(infos, "offline", checkpoint=checkpoint,
        checkpoint_cb=save, progress_cb=lambda *a: events.append(a))
    assert calls == [[info.path for info in infos[7:]]]
    assert events[0][1:3] == (1, 2) and "已恢复 1/2" in events[0][3]
    assert result["singles"] == [info.path for info in infos]
    checkpoint = server.load_ai_checkpoint(str(tmp_path), config, infos, job_id="offline-resume")
    calls.clear()
    assert pipeline.group_all(infos, "offline", checkpoint=checkpoint) == result
    assert calls == []


@pytest.mark.parametrize("damage", ["paths", "partition"])
def test_group_cache_validates_window_and_partition(monkeypatch, damage):
    infos = [_info(f"{i}.jpg", "invalid", i) for i in range(16)]
    paths = [it.path for it in infos]
    checkpoint = {"groups": {str(i): {"chunk_paths": paths[start:start + 9],
        "result": {"groups": [], "singles": paths[start:start + 9]}}
        for i, start in enumerate((0, 7))}}
    if damage == "paths":
        checkpoint["groups"]["0"]["chunk_paths"] = list(reversed(paths[:9]))
    else:
        checkpoint["groups"]["0"]["result"]["singles"] = paths[:8]
    calls = []
    monkeypatch.setattr(pipeline, "_load", lambda *a: _solid("blue", (20, 20)))
    def group(batch, *a, **kw):
        ids = [it["id"] for it in batch]
        calls.append(ids)
        return {"groups": [], "singles": ids}
    monkeypatch.setattr(llm_judge, "group_batch", group)
    pipeline.group_all(infos, "offline", checkpoint=checkpoint)
    assert calls == [paths[:9]]


def test_completed_grouping_snapshot_reuses_final_partition_without_requests(monkeypatch):
    infos = [_info("a.jpg", "invalid",1), _info("b.jpg","invalid",2)]
    checkpoint, calls = {}, []
    monkeypatch.setattr(pipeline,"_load",lambda *a:_solid("blue",(20,20)))
    def group(batch,*a,**kw):
        calls.append(1)
        return {"groups":[[x["id"] for x in batch]],"singles":[]}
    monkeypatch.setattr(llm_judge,"group_batch",group)
    result = pipeline.group_all(infos,"offline",checkpoint=checkpoint,
        checkpoint_cb=lambda k,v:checkpoint.update({k:copy.deepcopy(v)}))
    assert "grouping_result" in checkpoint and len(calls) == 1
    monkeypatch.setattr(pipeline,"_load",lambda *a:pytest.fail("完整分组恢复不得解码照片"))
    restored = pipeline.group_all(infos,"different-model",checkpoint=checkpoint,
        progress_cb=lambda *a:pytest.fail("完成的分组不能覆盖恢复中的评分阶段"))
    assert restored == result and len(calls) == 1
    restored["multi"][0].clear()
    assert checkpoint["grouping_result"]["multi"][0] == ["a.jpg","b.jpg"]


@pytest.mark.parametrize("damage",["partition","valid_partition","groups","reviews","hash","order","strictness"])
def test_completed_grouping_snapshot_checks_inputs_and_source_records(monkeypatch,damage):
    infos = [_info("a.jpg","invalid",1), _info("b.jpg","invalid",2)]
    checkpoint = {}
    monkeypatch.setattr(pipeline,"_load",lambda *a:_solid("blue",(20,20)))
    monkeypatch.setattr(llm_judge,"group_batch",lambda batch,*a,**kw:{"groups":[],"singles":[x["id"] for x in batch]})
    pipeline.group_all(infos,"offline",checkpoint=checkpoint,
        checkpoint_cb=lambda k,v:checkpoint.update({k:copy.deepcopy(v)}))
    strictness = "standard"
    if damage == "partition":
        checkpoint["grouping_result"]["singles"] = ["a.jpg","a.jpg"]
    elif damage == "valid_partition":
        checkpoint["grouping_result"].update(multi=[["a.jpg","b.jpg"]], singles=[])
    elif damage == "groups":
        checkpoint["groups"]["0"]["result"] = {"groups":[["a.jpg","b.jpg"]],"singles":[]}
    elif damage == "reviews":
        checkpoint["group_reviews"] = {"changed":{}}
    elif damage == "hash":
        infos[0].phash = "changed"
    elif damage == "order":
        infos[0].timestamp = 3
    elif damage == "strictness":
        strictness = "strict"
    events = []
    result = pipeline.group_all(infos,"offline",checkpoint=checkpoint,group_strictness=strictness,
        progress_cb=lambda *a:events.append(a))
    assert events and events[0][0] == "grouping"
    assert sorted([p for grp in result["multi"] for p in grp]+result["singles"]) == ["a.jpg","b.jpg"]


def test_failed_group_batch_is_pending_not_zero_or_cached(monkeypatch):
    infos = [_info(f"{i}.jpg", "invalid", i) for i in range(16)]
    checkpoint, events = {}, []
    monkeypatch.setattr(pipeline, "_load", lambda *a: _solid("blue", (20, 20)))
    def group(batch, *a, **kw):
        return {} if batch[0]["id"] == "0.jpg" else {
            "groups": [], "singles": [it["id"] for it in batch]}
    monkeypatch.setattr(llm_judge, "group_batch", group)
    with pytest.raises(llm_judge.LLMJudgeError, match="已保留 1/2"):
        pipeline.group_all(infos, "offline", checkpoint_cb=lambda k, v: checkpoint.update({k: copy.deepcopy(v)}),
            progress_cb=lambda *a: events.append(a))
    assert set(checkpoint["groups"]) == {"1"}
    failed = [e for e in events if len(e) == 5 and e[4].get("group_status") == "pending_retry"]
    assert len(failed) == 1 and "found_groups" not in failed[0][4]
    assert max(e[1] for e in events) == 1


@pytest.mark.parametrize("merge", [False, True])
def test_cross_group_review_is_checkpointed_and_reused(monkeypatch, merge):
    infos = [_info("a.jpg"), _info("b.jpg")]
    checkpoint, calls = {}, []
    monkeypatch.setattr(pipeline, "_load", lambda *a: _solid("blue", (20, 20)))
    def group(batch, *a, **kw):
        ids = [it["id"] for it in batch]
        calls.append(ids)
        return {"groups": [ids], "singles": []} if merge and len(calls) == 2 else {
            "groups": [], "singles": ids}
    monkeypatch.setattr(llm_judge, "group_batch", group)
    result = pipeline.group_all(infos, "offline", checkpoint=checkpoint,
        checkpoint_cb=lambda k, v: checkpoint.update({k: copy.deepcopy(v)}))
    assert len(calls) == 2 and len(checkpoint["group_reviews"]) == 1
    calls.clear()
    monkeypatch.setattr(pipeline, "_load", lambda *a: pytest.fail("有效复核缓存应跳过读图"))
    assert pipeline.group_all(infos, "offline", checkpoint=checkpoint) == result
    assert calls == []


@pytest.mark.parametrize("changed_members", [False, True])
def test_cached_pick_is_bound_to_group_members(monkeypatch, changed_members):
    paths = ["a.jpg", "b.jpg", "c.jpg"]
    current = paths[:2] + ([paths[2]] if changed_members else [])
    infos = [_info(p, "invalid", i) for i, p in enumerate(current)]
    cached = {"best": paths[0], "runner_up": paths[1], "losers": {paths[1]: "备选"},
              "recommendation_status": "recommended"}
    checkpoint = {"picks": {"1": cached}}
    calls = []
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": [current], "singles": []})
    def pick(grp, *a, **kw):
        calls.append(list(grp))
        return dict(cached, losers={p: "备选" for p in grp[1:]})
    monkeypatch.setattr(pipeline, "_pick_for_group", pick)
    # 只隔离下游评分；分组缓存后的真实推荐调度仍执行。
    monkeypatch.setattr(pipeline, "_legacy_scoring", lambda *a: a[-2])
    picks = pipeline.run_tycoon_pipeline(infos, "offline", checkpoint=checkpoint)
    assert calls == ([current] if changed_members else [])
    assert set(picks[tuple(current)]["losers"]) == set(current[1:])


def test_group_batch_rejects_duplicate_input_ids(monkeypatch):
    monkeypatch.setattr(llm_judge, "_grid_chat", lambda *args, **kwargs: {})
    images = [{"id": "same", "img": _solid("red", (20, 20))} for _ in range(2)]
    with pytest.raises(llm_judge.LLMJudgeError, match="输入 id 重复"):
        llm_judge.group_batch(images, "offline")


def test_group_batch_rejects_malformed_sections_and_oversized_batches(monkeypatch):
    monkeypatch.setattr(llm_judge, "_grid_chat", lambda *args, **kwargs: {
        "groups": None, "singles": []})
    images = [{"id": str(i), "img": _solid("red", (20, 20))} for i in range(2)]
    with pytest.raises(llm_judge.LLMJudgeError, match="必须是数组"):
        llm_judge.group_batch(images, "offline")
    with pytest.raises(llm_judge.LLMJudgeError, match="超过 9 张"):
        llm_judge.group_batch(images * 5, "offline")


def test_group_all_checks_cancel_before_decoding(monkeypatch):
    infos = [_info("a.jpg"), _info("b.jpg")]
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda *args, **kwargs: pytest.fail("取消后不应读图"))

    with pytest.raises(pipeline.TycoonCancel):
        pipeline.group_all(infos, "offline", cancel_check=lambda: True)


def test_group_all_does_not_swallow_cancel_from_group_batch(monkeypatch):
    infos = [_info("a.jpg"), _info("b.jpg")]
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda *args, **kwargs: _solid("red", (20, 20)))
    monkeypatch.setattr(llm_judge, "group_batch",
                        lambda *args, **kwargs: (_ for _ in ()).throw(pipeline.TycoonCancel()))

    with pytest.raises(pipeline.TycoonCancel):
        pipeline.group_all(infos, "offline")


@pytest.mark.parametrize(("granularity", "batch_size", "cols"), [
    ("single", 1, None), ("grid_2x2", 4, 2), ("grid_3x3", 9, 3),
])
def test_rerate_paths_uses_score_only_granularity_without_cache_or_pick(
        monkeypatch, granularity, batch_size, cols):
    infos = [_info(f"rerate-{i}.jpg") for i in range(10)]
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda *args, **kwargs: _solid("teal", (40, 20)))
    calls = []
    single_calls = []
    def score_batch(images, model, **kwargs):
        calls.append((images, model, kwargs))
        return {"scores": {
            item["id"]: {"total_score": 80, "stars": 3, "verdict": "pass",
                         "score_status": "scored"} for item in images}}
    monkeypatch.setattr(llm_judge, "score_images_batch", score_batch)
    monkeypatch.setattr(llm_judge, "score_image", lambda *a, **kw: (
        single_calls.append(kw) or {"total_score": 80, "stars": 3,
                                    "verdict": "pass", "score_status": "scored"}))
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: pytest.fail("重评不得分组"))
    monkeypatch.setattr(pipeline, "_pick_for_group", lambda *a, **kw: pytest.fail("重评不得推荐"))
    monkeypatch.setattr(pipeline, "ScoreCache", lambda *a, **kw: pytest.fail("重评不得读取缓存"))

    results = pipeline.rerate_paths(
        infos, [info.path for info in infos], "model-original", strength="advanced",
        raw_relax=False, genre_hint="portrait", score_image_side=512,
        score_granularity=granularity)

    assert len(results) == len(infos)
    if batch_size == 1:
        assert not calls
    else:
        assert sum(len(batch[0]) for batch in calls) + len(single_calls) == 10
        assert all(1 < len(batch[0]) <= batch_size for batch in calls)
        assert len(single_calls) == (1 if 10 % batch_size == 1 else 0)
        assert all(batch[1] == "model-original" for batch in calls)
        assert all(batch[2]["strength"] == "advanced" and
                   batch[2]["raw_relax"] is False and
                   batch[2]["genre_hint"] == "portrait" and
                   batch[2]["cols"] == cols for batch in calls)


def test_rerate_384_analyzes_pil_and_marks_uncertain_review(monkeypatch):
    info = _info("technical.jpg")
    monkeypatch.setattr(pipeline, "_load_image_for_analysis", lambda *args, **kwargs: _solid("teal", (80, 40)))
    seen = []
    monkeypatch.setattr("pic_selecter.local_technical.analyze", lambda image: (
        seen.append(isinstance(image, Image.Image)) or {"needs_review": True}))
    monkeypatch.setattr(llm_judge, "score_image", lambda *args, **kwargs: {
        "total_score": 80, "stars": 3, "verdict": "pass", "score_status": "scored"})

    result = pipeline.rerate_paths([info], [info.path], "offline", score_image_side=384)

    assert seen == [True]
    assert result[info.path]["review_required"] is True


def test_score_checks_cancel_before_decoding(monkeypatch):
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda *args, **kwargs: pytest.fail("取消后不应读图"))

    with pytest.raises(pipeline.TycoonCancel):
        pipeline._score_one("cancel.jpg", _info("cancel.jpg"), ["offline"],
                            "standard", cancel_check=lambda: True)


def test_overlapping_batches_return_a_unique_partition(monkeypatch):
    infos = [_info(f"image-{i}.jpg", "invalid", i) for i in range(15)]
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda *args, **kwargs: _solid("blue", (20, 20)))

    def group_window(batch, model, strictness="standard"):
        ids = [item["id"] for item in batch]
        return {"groups": [ids[:2]], "singles": ids[2:]}

    monkeypatch.setattr(llm_judge, "group_batch", group_window)

    result = pipeline.group_all(infos, "offline")
    partition = [path for group in result["multi"] for path in group]
    partition.extend(result["singles"])

    assert sorted(partition) == sorted(info.path for info in infos)
    assert len(partition) == len(set(partition))


def test_cross_batch_hash_candidate_requires_visual_confirmation(monkeypatch, caplog):
    caplog.set_level("INFO", logger="pic_selecter")
    # 这组高楼照的 pHash 距离分别为 8、24、10、6，均须由视觉复核决定。
    hashes = ["invalid"] * 11
    skyline = {
        0: ("7R502530", "0000000000000000"),
        3: ("7R502531", "00000000000000ff"),
        6: ("7R502538", "00000000ffffff00"),
        10: ("7R502539", "0000000f000000fc"),
    }
    for idx, (_, phash) in skyline.items():
        hashes[idx] = phash
    infos = [_info(skyline[i][0] + ".jpg" if i in skyline else f"other-{i}.jpg",
                   phash, i) for i, phash in enumerate(hashes)]
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda *args, **kwargs: _solid("blue", (20, 20)))
    reviewed_pairs = []

    def review(batch, model, strictness="standard"):
        ids = [item["id"] for item in batch]
        if len(ids) == 2:
            reviewed_pairs.append(ids)
        return {"groups": [], "singles": ids}

    monkeypatch.setattr(llm_judge, "group_batch", review)

    result = pipeline.group_all(infos, "offline", group_strictness="strict")

    assert result["multi"] == []
    assert len(result["singles"]) == len(infos)
    expected = [
        ["7R502530.jpg", "7R502531.jpg"],
        ["7R502530.jpg", "7R502538.jpg"],
        ["7R502530.jpg", "7R502539.jpg"],
        ["7R502531.jpg", "7R502539.jpg"],
    ]
    assert all(pair in reviewed_pairs for pair in expected)
    assert "保留独照" in caplog.text


def test_cross_batch_hash_candidate_merges_only_after_visual_confirmation(monkeypatch):
    hashes = ["invalid"] * 11
    hashes[0] = "0000000000000000"
    hashes[10] = "0000000000ffffff"
    infos = [_info(f"img-{i}.jpg", phash, i) for i, phash in enumerate(hashes)]
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda *args, **kwargs: _solid("blue", (20, 20)))

    def review(batch, model, strictness="standard"):
        ids = [item["id"] for item in batch]
        if len(ids) == 2 and set(ids) == {infos[0].path, infos[10].path}:
            return {"groups": [ids], "singles": []}
        return {"groups": [], "singles": ids}

    monkeypatch.setattr(llm_judge, "group_batch", review)

    result = pipeline.group_all(infos, "offline")

    assert [infos[0].path, infos[10].path] in result["multi"]
    assert len(result["singles"]) == len(infos) - 2


def test_thumbnail_cache_decodes_once_and_derives_bounded_sizes(monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda path, companions, **kwargs: calls.append(path) or _solid("green"))
    cache = pipeline._ThumbnailCache()
    info = _info("one.jpg")

    thumb256 = cache.get(info, 256)
    thumb512 = cache.get(info, 512)
    thumb256_again = cache.get(info, 256)

    assert calls == ["one.jpg"]
    assert thumb512.size == (512, 256)
    assert thumb256.size == (256, 128)
    assert thumb256_again is thumb256


def test_thumbnail_cache_serializes_parallel_first_decode(monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda path, companions, **kwargs: calls.append(path) or _solid("green"))
    cache = pipeline._ThumbnailCache()
    info = _info("parallel.jpg")

    with ThreadPoolExecutor(max_workers=8) as executor:
        sizes = list(executor.map(lambda side: cache.get(info, side).size,
                                  [256, 512, 256, 512, 256, 512, 256, 512]))

    assert calls == ["parallel.jpg"]
    assert sizes.count((512, 256)) == 4
    assert sizes.count((256, 128)) == 4


@pytest.mark.parametrize("color", ["black", "white"])
def test_extreme_images_receive_independent_scores_without_local_elimination(monkeypatch, color):
    monkeypatch.setattr(pipeline, "_load_image_for_analysis",
                        lambda *args, **kwargs: _solid(color, (80, 80)))
    calls = []
    expected = llm_judge._normalize_score(_score_payload(1), False, "standard")
    monkeypatch.setattr(llm_judge, "score_image",
                        lambda *args, **kwargs: calls.append(kwargs) or expected)

    path, result = pipeline._score_one(
        f"{color}.jpg", _info(f"{color}.jpg"), ["offline"], "standard",
        thumb_cache=pipeline._ThumbnailCache())

    assert path == f"{color}.jpg"
    assert len(calls) == 1
    assert result == expected
    assert result.get("local_reject", False) is False


def _dimension_evidence(value="画面证据清楚可辨"):
    return {dim: value for dim in llm_judge.SCORE_DIMS}


def _score_payload(index, focus=8, scores=None, **extra):
    canonical = {dim: 8 for dim in llm_judge.SCORE_DIMS}
    canonical["focus_quality"] = focus
    if scores is not None:
        canonical.update(scores)
    return {
        "index": index,
        "genre": "风光",
        "scores": canonical,
        "dimension_evidence": _dimension_evidence(),
        "highlights": [],
        "skeleton_hits": [], "flaws": [], "adjustable": [],
        "reason": "主体纹理与远山呼应", "decision_reason": "技术与构图按统一标尺评估",
        "fixable": [],
        **extra,
    }


def test_score_image_retries_truncated_response_with_identical_request(monkeypatch):
    calls = []
    payload = _score_payload(1)
    responses = [
        SimpleNamespace(choices=[SimpleNamespace(finish_reason="length", message=SimpleNamespace(
            content=json.dumps(payload)))], usage={}),
        SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
            content=json.dumps(payload)))], usage={}),
    ]

    def chat(client, model, messages, **kwargs):
        calls.append((messages, kwargs))
        return responses.pop(0)

    monkeypatch.setattr(llm_judge, "_chat_once", chat)
    monkeypatch.setattr(llm_judge, "_client", lambda: object())
    result = llm_judge.score_image(_solid("red"), "offline")

    assert result["score_status"] == "scored"
    assert len(calls) == 2
    assert calls[0][0] == calls[1][0]
    assert calls[0][1] == calls[1][1]
    assert calls[0][1]["base_max_tokens"] == 3000


def test_score_image_stops_after_three_truncated_responses(monkeypatch):
    calls = []
    response = SimpleNamespace(choices=[SimpleNamespace(finish_reason="max_tokens", message=SimpleNamespace(
        content=json.dumps(_score_payload(1))))], usage={})

    def chat(*args, **kwargs):
        calls.append((args[2], kwargs))
        return response

    monkeypatch.setattr(llm_judge, "_chat_once", chat)
    monkeypatch.setattr(llm_judge, "_client", lambda: object())
    with pytest.raises(llm_judge.LLMJudgeError, match="响应不完整"):
        llm_judge.score_image(_solid("red"), "offline")
    assert len(calls) == 3
    assert all(call == calls[0] for call in calls)


def test_score_image_retries_rate_limit_but_not_auth_or_balance(monkeypatch):
    calls = []
    payload = _score_payload(1)
    response = SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
        content=json.dumps(payload)))], usage={})
    monkeypatch.setattr(llm_judge, "_client", lambda: object())
    monkeypatch.setattr(llm_judge.time, "sleep", lambda delay: None)

    def rate_then_success(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise llm_judge.RateLimitError("1305")
        return response

    monkeypatch.setattr(llm_judge, "_chat_once", rate_then_success)
    assert llm_judge.score_image(_solid("red"), "offline")["score_status"] == "scored"
    assert len(calls) == 2

    for error_type in (llm_judge.AuthenticationError, llm_judge.BalanceInsufficientError):
        calls.clear()
        monkeypatch.setattr(llm_judge, "_chat_once", lambda *a, **k: (
            calls.append(1) or (_ for _ in ()).throw(error_type("停止"))))
        with pytest.raises(error_type):
            llm_judge.score_image(_solid("red"), "offline")
        # 新策略：首次请求后额外复核2次。
        assert len(calls) == 3


def test_score_images_batch_retries_truncation_with_same_prompt_and_budget(monkeypatch):
    payload = {"results": [_score_payload(1), _score_payload(2)]}
    calls = []

    def grid_chat(grid, model, prompt, **kwargs):
        calls.append((prompt, kwargs))
        if len(calls) == 1:
            return {**payload, "_request_meta": {"finish_reason": "length"}}
        return {**payload, "_request_meta": {"finish_reason": "stop"}}

    monkeypatch.setattr(llm_judge, "_grid_chat", grid_chat)
    monkeypatch.setattr(llm_judge.time, "sleep", lambda delay: None)
    images = [{"id": f"p{i}.jpg", "img": _solid("red", (20, 20))} for i in range(1, 3)]
    result = llm_judge.score_images_batch(images, "offline", cols=2)

    assert result["count"] == 2
    assert len(calls) == 2
    assert calls[0] == calls[1]
    assert calls[0][1]["max_tokens"] == max(6000, 2400 * len(images))


def test_score_images_batch_retries_rate_limit_twice_then_raises(monkeypatch):
    calls = []

    def grid_chat(*args, **kwargs):
        calls.append((args[2], kwargs))
        raise llm_judge.RateLimitError("1305")

    monkeypatch.setattr(llm_judge, "_grid_chat", grid_chat)
    monkeypatch.setattr(llm_judge.time, "sleep", lambda delay: None)
    images = [{"id": f"p{i}.jpg", "img": _solid("red", (20, 20))} for i in range(1, 3)]
    with pytest.raises(llm_judge.RateLimitError):
        llm_judge.score_images_batch(images, "offline", cols=2)
    assert len(calls) == llm_judge.RATE_LIMIT_AUTO_RETRIES + 1
    assert all(call == calls[0] for call in calls)


def test_score_images_batch_maps_each_index_and_supports_2x2(monkeypatch):
    payload = {"results": [_score_payload(i, 6 + i) for i in (4, 2, 1, 3)]}
    monkeypatch.setattr(llm_judge, "_grid_chat", lambda *args, **kwargs: payload)
    images = [{"id": f"p{i}.jpg", "img": _solid("red", (20, 20))}
              for i in range(1, 5)]

    result = llm_judge.score_images_batch(images, "offline", cols=2)

    assert result["count"] == 4
    assert list(result["scores"]) == [f"p{i}.jpg" for i in range(1, 5)]
    assert result["scores"]["p4.jpg"]["total_score"] > result["scores"]["p1.jpg"]["total_score"]
    assert result["scores"]["p1.jpg"]["score_status"] == "scored"
    assert result["scores"]["p1.jpg"]["review_required"] is False
    assert result["scores"]["p1.jpg"]["raw_total_score"] is not None


def test_score_images_batch_maps_nine_shuffled_indices_and_uses_512px_cells(monkeypatch):
    payload = {"results": [_score_payload(i, 5 + (i % 5)) for i in (9, 2, 7, 1, 8, 3, 6, 4, 5)]}
    seen = {}

    def grid_chat(grid, model, prompt, **kwargs):
        seen.update(size=grid.size, prompt=prompt, kwargs=kwargs)
        return payload

    monkeypatch.setattr(llm_judge, "_grid_chat", grid_chat)
    images = [{"id": f"p{i}.jpg", "img": _solid("red", (60, 40))}
              for i in range(1, 10)]
    result = llm_judge.score_images_batch(
        images, "offline", raw_available=[True, False, True] + [False] * 6,
        cols=3)
    assert list(result["scores"]) == [f"p{i}.jpg" for i in range(1, 10)]
    assert seen["size"] == (3 * 512 + 4 * llm_judge.GRID_GAP,
                             3 * (512 + max(32, 512 // 10)) + 4 * llm_judge.GRID_GAP)
    assert "RAW 照片编号：1, 3" in seen["prompt"]
    assert seen["kwargs"]["max_tokens"] >= 8100
    assert seen["kwargs"]["max_side"] == max(seen["size"])


def test_score_batch_tail_single_uses_single_judge(monkeypatch, tmp_path):
    infos = [_info(f"p{i}.jpg", timestamp=i) for i in range(1, 6)]
    monkeypatch.setattr(pipeline, "group_all", lambda *args, **kwargs: {
        "multi": [], "singles": [x.path for x in infos]})
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("blue", (40, 20)))
    batch_calls, single_calls = [], []
    monkeypatch.setenv("ARK_MAX_WORKERS", "3")
    context = __import__("pic_selecter.llm_runtime", fromlist=["score_request_context"]).score_request_context(
        512, "grid_2x2", batch_size=4)
    ident = __import__("pic_selecter.llm_runtime", fromlist=["identity"]).identity(
        "offline", "scoring", context)
    __import__("pic_selecter.llm_runtime", fromlist=["history_path"]).history_path().write_text(
        __import__("json").dumps({ident: {"version": 4, "limit": 3,
            "observed_limit": 3, "successes": 3, "updated_at": __import__("time").time(),
            "probe_limit": 3, "probe_ceiling": 3, "probe_at": __import__("time").time(),
            "safety_ratio": 0.8}}))
    monkeypatch.setattr(llm_judge, "score_images_batch",
                        lambda images, *args, **kwargs: batch_calls.append(images) or {
                            "scores": {item["id"]: llm_judge._normalize_score(
                                _score_payload(i), False, "standard")
                                for i, item in enumerate(images, 1)}})
    monkeypatch.setattr(llm_judge, "score_image", lambda *args, **kwargs:
                        single_calls.append(kwargs) or {"total_score": 68, "stars": 2,
                            "genre": "风光", "adjustable": [], "reason": "尾批单张",
                            "verdict": "pass", "skeleton_hits": [], "raw_available": False})
    pipeline.run_tycoon_pipeline(infos, "offline", score_granularity="grid_2x2")
    assert len(batch_calls) == 1
    assert len(single_calls) == 1


@pytest.mark.parametrize("bad_results, message", [
    ([_score_payload(1), _score_payload(1)], "重复"),
    ([_score_payload(1)], "数量不匹配"),
    ([_score_payload(1), _score_payload(3)], "越界"),
])
def test_score_images_batch_rejects_bad_index_mapping(monkeypatch, bad_results, message):
    monkeypatch.setattr(llm_judge, "_grid_chat",
                        lambda *args, **kwargs: {"results": bad_results})
    images = [{"id": f"p{i}.jpg", "img": _solid("red", (20, 20))}
              for i in range(1, 3)]

    with pytest.raises(llm_judge.LLMJudgeError, match=message):
        llm_judge.score_images_batch(images, "offline", cols=2)


@pytest.mark.parametrize("value", [None, True, "7", float("nan"), float("inf"), -0.1, 10.1])
def test_score_images_batch_rejects_invalid_dimension_value(monkeypatch, value):
    bad = _score_payload(1)
    bad["scores"]["focus_quality"] = value
    monkeypatch.setattr(llm_judge, "_grid_chat",
                        lambda *args, **kwargs: {"results": [bad, _score_payload(2)]})
    images = [{"id": f"p{i}.jpg", "img": _solid("red", (20, 20))}
              for i in range(1, 3)]

    with pytest.raises(llm_judge.LLMJudgeError, match="focus_quality"):
        llm_judge.score_images_batch(images, "offline", cols=2)


def test_score_images_batch_rejects_legacy_and_missing_dimensions(monkeypatch):
    payload = _score_payload(1)
    payload["scores"].pop("focus_quality")
    payload["scores"]["focus"] = 8
    monkeypatch.setattr(llm_judge, "_grid_chat",
                        lambda *args, **kwargs: {"results": [payload, _score_payload(2)]})
    images = [{"id": f"p{i}.jpg", "img": _solid("red", (20, 20))}
              for i in range(1, 3)]
    with pytest.raises(llm_judge.LLMJudgeError, match="缺少维度"):
        llm_judge.score_images_batch(images, "offline", cols=2)


def test_dimension_evidence_is_strict_and_preserved():
    payload = _score_payload(1)
    normalized = llm_judge._normalize_score(payload, False, "standard")
    assert normalized["dimension_evidence"] == _dimension_evidence()
    assert set(normalized["dimension_evidence"]) == set(llm_judge.SCORE_DIMS)

    cases = [
        (None, "必须是对象"),
        ({"focus_quality": "证据"}, "缺少维度"),
        ({**_dimension_evidence(), "legacy_focus": "旧字段"}, "非 canonical"),
        ({**_dimension_evidence(), "focus_quality": ""}, "不能为空"),
        ({**_dimension_evidence(), "focus_quality": 8}, "非空短字符串"),
        ({**_dimension_evidence(), "focus_quality": "x" * (llm_judge.SCORE_EVIDENCE_MAX_CHARS + 1)}, "超过"),
    ]
    for evidence, message in cases:
        bad = _score_payload(1)
        bad["dimension_evidence"] = evidence
        with pytest.raises(llm_judge.LLMJudgeError, match=message):
            llm_judge._normalize_score(bad, False, "standard")


def test_pipeline_batch_failure_falls_back_to_single(monkeypatch):
    infos = [_info(f"p{i}.jpg", timestamp=i) for i in range(1, 4)]
    monkeypatch.setattr(pipeline, "group_all", lambda *args, **kwargs: {
        "multi": [], "singles": [x.path for x in infos]})
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("blue", (40, 20)))
    monkeypatch.setattr(llm_judge, "score_images_batch",
                        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("bad json")))
    monkeypatch.setattr(llm_judge, "score_image", lambda *args, **kwargs: {
        "total_score": 80, "stars": 3, "genre": "风光", "adjustable": [],
        "reason": "单张补评", "verdict": "pass", "skeleton_hits": [],
        "raw_available": False})

    result = pipeline.run_tycoon_pipeline(
        infos, "offline", score_granularity="grid_2x2", score_scope="selected_only")

    assert all(group["scores"] for group in result)
    assert all(next(iter(group["scores"].values()))["reason"] == "单张补评"
               for group in result)


def test_build_grid_image_supports_2x2_and_tail_batch():
    images = [_solid("blue", (40, 20)) for _ in range(3)]
    grid = llm_judge.build_grid_image(images, cell=30, cols=2)
    assert grid.size == (2 * 30 + 3 * llm_judge.GRID_GAP,
                         2 * (30 + 32) + 3 * llm_judge.GRID_GAP)
    # 图片区保持完整，编号条独立追加在下方。
    assert grid.getpixel((llm_judge.GRID_GAP + 1, llm_judge.GRID_GAP + 31)) == (28, 28, 28)


def _canonical_scores(value):
    return {dim: value for dim in llm_judge.SCORE_DIMS}


def test_score_calibration_preserves_absolute_score_without_severe_hit():
    scores = _canonical_scores(8)
    for raw in (0, 65, 66.8, 74, 82.4, 100):
        assert llm_judge._calibrate_score(raw, scores, [], [])[0] == raw


def test_score_calibration_is_monotonic_and_preserves_scores_with_severe_hits():
    scores = _canonical_scores(8)
    values = [llm_judge._calibrate_score(raw, scores, [], [])[0]
              for raw in range(101)]
    assert values == sorted(values)
    severe = [llm_judge._calibrate_score(raw, scores, [], ["严重失焦"])[0]
              for raw in range(101)]
    assert severe == sorted(severe)
    assert severe == values
    assert severe[-1] == 100


@pytest.mark.parametrize("hit", ["严重失焦", "一般轻微干扰", "非设计性严重歪斜",
                                     "明确设计意图的闭眼冥想", "没有闭眼"])
def test_skeleton_hits_do_not_cap_score_or_stars(hit):
    scores = _canonical_scores(10)
    for total in (29, 68, 80, 100):
        assert llm_judge._calibrate_score(total, scores, [], [hit])[0] == total
        assert llm_judge.stars_for_score(total, [hit]) == llm_judge.stars_for_score(total, [])


@pytest.mark.parametrize("score, expected", [(49.9, 0), (50, 1), (67.9, 1),
                                               (68, 2), (74.9, 2), (75, 3),
                                               (89.9, 3), (90, 4)])
def test_star_boundaries(score, expected):
    assert llm_judge.stars_for_score(score, []) == expected


def test_pass_line_changes_decision_not_absolute_score():
    obj = _score_payload(1, scores=_canonical_scores(7.2), reason="光影层次清晰")
    standard = llm_judge._normalize_score(obj, False, "standard")
    advanced = llm_judge._normalize_score(obj, False, "advanced")
    assert standard["total_score"] == advanced["total_score"]
    assert standard["pass_line"] == 65
    assert advanced["pass_line"] == 78
    assert standard["verdict"] == "pass"
    assert advanced["verdict"] == "reject"


def test_raw_does_not_remove_severe_hit_or_assume_recoverability():
    raw = llm_judge._normalize_score(_score_payload(
        1, scores=_canonical_scores(10), highlights=["主体与光线形成明确层次"],
        skeleton_hits=["主体大面积死白，细节丢失"]), True, "standard", raw_relax=True)
    assert raw["raw_available"] is True
    assert raw["raw_relax"] is True
    assert raw["total_score"] == 100
    assert raw["stars"] == 4
    assert raw["verdict"] == "pass"
    assert raw["review_required"] is True
    assert raw["review_reasons"] == ["主体大面积死白，细节丢失"]
    assert raw["adjustable"] == []


def test_fallback_and_pipeline_detail_preserve_null_and_metadata(monkeypatch):
    infos = [_info("p.nef", timestamp=1)]
    monkeypatch.setattr(pipeline, "group_all", lambda *args, **kwargs: {
        "multi": [], "singles": ["p.nef"]})
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("blue", (40, 20)))
    monkeypatch.setattr(llm_judge, "score_image",
                        lambda *args, **kwargs: llm_judge.fallback_score_result(True))
    events = []
    result = pipeline.run_tycoon_pipeline(
        infos, "offline", score_granularity="single",
        progress_cb=lambda *args: events.append(args))
    score = result[0]["scores"]["p.nef"]
    assert score["scores"] == {}
    assert score["total_score"] is None and score["stars"] is None
    assert score["verdict"] == "review"
    assert score["score_status"] == "needs_review"
    assert score["review_required"] is True
    assert score["fallback"] is True
    assert score["raw_available"] is True
    detail = [event[4] for event in events if event[0] == "scoring" and event[4]
              and event[4].get("phase") == "completed"][0]
    assert detail["total_score"] is None and detail["stars"] is None
    assert detail["scores"] == {}
    assert detail["raw_available"] is True
    assert detail["phase"] == "completed"
    assert detail["batch_paths"] == ["p.nef"]
    assert detail["review_reasons"] == score["review_reasons"]
    assert detail["cache_version"] == llm_judge.SCORE_CACHE_VERSION
    assert detail["flaws"] == score["flaws"]
    assert detail["fixable"] == []


def test_raw_companion_and_extreme_image_are_independently_scored_at_grid_size(monkeypatch):
    info = _info("render.jpg", timestamp=1)
    info.companions = ["render.nef"]
    infos = [info]
    monkeypatch.setattr(pipeline, "group_all", lambda *args, **kwargs: {
        "multi": [], "singles": ["render.jpg"]})
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("black", (40, 20)))
    monkeypatch.setattr(llm_judge, "score_images_batch",
                        lambda *args, **kwargs: pytest.fail("尾批单张应独立评分"))
    calls = []
    monkeypatch.setattr(llm_judge, "score_image",
                        lambda *args, **kwargs: calls.append(kwargs) or llm_judge._normalize_score(
                            _score_payload(1), kwargs["raw_available"], kwargs["strength"]))
    result = pipeline.run_tycoon_pipeline(
        infos, "offline", score_granularity="grid_2x2")
    score = result[0]["scores"]["render.jpg"]
    assert len(calls) == 1
    assert score.get("local_reject", False) is False
    assert score["raw_available"] is True
    assert score["total_score"] == 80
    assert score["stars"] == 3


def test_score_single_failure_never_uses_fallback_without_confirmation(monkeypatch):
    infos = [_info("p.jpg", timestamp=1)]
    monkeypatch.setattr(pipeline, "group_all", lambda *args, **kwargs: {
        "multi": [], "singles": ["p.jpg"]})
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("blue", (40, 20)))
    monkeypatch.setattr(llm_judge, "_default_fallback_models", lambda model: ["backup"])
    calls = []

    def fail(*args, **kwargs):
        calls.append(kwargs["model"])
        raise llm_judge.LLMJudgeError("offline")

    monkeypatch.setattr(llm_judge, "score_image", fail)
    with pytest.raises(llm_judge.LLMJudgeError, match="offline"):
        pipeline.run_tycoon_pipeline(infos, "primary", score_granularity="single")
    assert calls == ["primary"]


def test_grid_lifecycle_events_include_full_paths_without_failure_labels(monkeypatch):
    infos = [_info(f"p{i}.jpg", timestamp=i) for i in range(1, 4)]
    monkeypatch.setattr(pipeline, "group_all", lambda *args, **kwargs: {
        "multi": [], "singles": [it.path for it in infos]})
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("blue", (40, 20)))
    monkeypatch.setattr(llm_judge, "score_images_batch", lambda images, *args, **kwargs: {
        "scores": {item["id"]: {"total_score": 70, "stars": 2,
            "scores": {}, "genre": "风光", "adjustable": [], "reason": "批量评分",
            "verdict": "pass", "skeleton_hits": [], "raw_available": False}
                  for item in images}})
    events = []
    pipeline.run_tycoon_pipeline(infos, "offline", score_granularity="grid_2x2",
                                 progress_cb=lambda *args: events.append(args))
    phases = [event[4] for event in events if event[0] == "scoring" and event[4]
              and event[4].get("phase") in {"started", "completed", "retrying"}]
    assert phases[0]["phase"] == "started"
    assert phases[0]["batch_paths"] == ["p1.jpg", "p2.jpg", "p3.jpg"]
    assert phases[-1]["phase"] == "completed"
    assert not any(item.get("phase") == "retrying" for item in phases)


@pytest.mark.parametrize("scope", ["selected_only", "all_images", "invalid"])
def test_pipeline_scope_changes_targets_and_preserves_recommendation(monkeypatch, scope):
    expected_ids = {"p2.jpg"} if scope == "selected_only" else {"p1.jpg", "p2.jpg", "p3.jpg"}
    infos = [_info(f"p{i}.jpg", timestamp=i) for i in range(1, 4)]
    monkeypatch.setattr(pipeline, "group_all", lambda *args, **kwargs: {
        "multi": [["p1.jpg", "p2.jpg", "p3.jpg"]], "singles": []})
    monkeypatch.setattr(pipeline, "_pick_for_group", lambda *args, **kwargs: {
        "best": "p2.jpg", "runner_up": "p3.jpg", "reason": "构图层次",
        "recommendation_status": "recommended", "review_reasons": [], "rounds": [],
        "losers": {"p1.jpg": "闭眼"}})
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("blue", (40, 20)))
    monkeypatch.setattr(llm_judge, "score_images_batch", lambda images, *args, **kwargs: {
        "scores": {item["id"]: {"total_score": 68, "stars": 2, "scores": {},
            "genre": "风光", "adjustable": [], "reason": "评分完成",
            "verdict": "pass", "skeleton_hits": [], "raw_available": False}
                  for item in images}})
    monkeypatch.setattr(llm_judge, "score_image", lambda *args, **kwargs: {
        "total_score": 68, "stars": 2, "scores": {}, "genre": "风光",
        "adjustable": [], "reason": "尾批单张", "verdict": "pass",
        "skeleton_hits": [], "raw_available": False})
    if scope == "invalid":
        with pytest.raises(ValueError, match="评分范围无效"):
            pipeline.run_tycoon_pipeline(infos, "offline", score_granularity="grid_2x2", score_scope=scope)
        return
    result = pipeline.run_tycoon_pipeline(
        infos, "offline", score_granularity="grid_2x2", score_scope=scope)
    assert result[0]["best"] == "p2.jpg"
    assert result[0]["runner_up"] == "p3.jpg"
    assert result[0]["recommendation_status"] == "recommended"
    assert result[0]["suggestion_only"] is True
    assert set(result[0]["scores"]) == expected_ids


def test_pipeline_all_images_scores_losers_and_reports_batches(monkeypatch):
    infos = [_info(f"p{i}.jpg", timestamp=i) for i in range(1, 6)]
    monkeypatch.setattr(pipeline, "group_all", lambda *args, **kwargs: {
        "multi": [["p1.jpg", "p2.jpg", "p3.jpg"]], "singles": ["p4.jpg", "p5.jpg"]})
    monkeypatch.setattr(pipeline, "_pick_for_group", lambda *args, **kwargs: {
        "best": "p2.jpg", "runner_up": "p3.jpg", "reason": "清晰",
        "recommendation_status": "recommended", "review_reasons": [], "rounds": [],
        "losers": {"p1.jpg": "闭眼", "p3.jpg": "构图弱"}})
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("blue", (40, 20)))
    monkeypatch.setattr(llm_judge, "score_images_batch", lambda images, *args, **kwargs: {
        "count": len(images), "scores": {x["id"]: {"total_score": 70, "stars": 3,
            "genre": "风光", "adjustable": [], "reason": "清晰", "verdict": "pass",
            "skeleton_hits": [], "raw_available": False} for x in images}})
    monkeypatch.setattr(llm_judge, "score_image", lambda *args, **kwargs: {
        "total_score": 70, "stars": 3, "genre": "风光", "adjustable": [],
        "reason": "尾批单张", "verdict": "pass", "skeleton_hits": [],
        "raw_available": False,
    })
    events = []
    result = pipeline.run_tycoon_pipeline(
        infos, "offline", score_granularity="grid_2x2", score_scope="all_images",
        progress_cb=lambda *args: events.append(args), score_workers=1)

    assert result[0]["scores"].keys() == {"p1.jpg", "p2.jpg", "p3.jpg"}
    assert result[1]["scores"].keys() == {"p4.jpg"}
    assert result[2]["scores"].keys() == {"p5.jpg"}
    scoring = [event for event in events if event[0] == "scoring"]
    assert scoring[-1][1:3] == (5, 5)
    assert scoring[-1][4]["batch"] == 2
    assert scoring[-1][4]["total_batches"] == 2


@pytest.mark.parametrize("field", sorted(llm_judge._SCORE_DECISION_FIELDS))
def test_scoring_rejects_top_level_decisions_in_single_batch_and_wrapper(monkeypatch, field):
    bad = _score_payload(1, **{field: "禁止的决策"})
    with pytest.raises(llm_judge.LLMJudgeError, match="禁止决策字段"):
        llm_judge._normalize_score(bad, False, "standard")
    images = [{"id": p, "img": _solid("blue", (20, 20))} for p in ("a", "b")]
    for payload in ({"results": [bad, _score_payload(2)]},
                    {"results": [_score_payload(1), _score_payload(2)], field: 1}):
        monkeypatch.setattr(llm_judge, "_grid_chat", lambda *a, **kw: payload)
        with pytest.raises(llm_judge.LLMJudgeError, match="禁止决策字段"):
            llm_judge.score_images_batch(images, "offline")


@pytest.mark.parametrize("field, limit", [("flaws", 5), ("fixable", None),
                                         ("highlights", 4), ("adjustable", 4),
                                         ("skeleton_hits", None)])
def test_scoring_arrays_are_strict(field, limit):
    for value in (None, "无", {}, [None], [True], [2], [""], ["  "], [["嵌套"]]):
        with pytest.raises(llm_judge.LLMJudgeError, match=field):
            llm_judge._normalize_score(_score_payload(1, **{field: value}), False, "standard")
    missing = _score_payload(1)
    missing.pop(field)
    with pytest.raises(llm_judge.LLMJudgeError, match=field):
        llm_judge._normalize_score(missing, False, "standard")
    if limit is not None:
        with pytest.raises(llm_judge.LLMJudgeError, match="最多"):
            llm_judge._normalize_score(
                _score_payload(1, **{field: ["可见证据"] * (limit + 1)}), False, "standard")
    value = [" 局部压高光 "]
    result = llm_judge._normalize_score(_score_payload(1, **{field: value}), False, "standard")
    assert result[field] == ["局部压高光"]


@pytest.mark.parametrize("value", [7.11, 9.999999999, 0.01, 10.000000001, 1e-12, 8.00000000001])
def test_score_dimensions_reject_extra_decimal_places(value):
    with pytest.raises(llm_judge.LLMJudgeError, match="focus_quality"):
        llm_judge._normalize_score(_score_payload(1, focus=value), False, "standard")


def test_weighted_score_and_metadata_are_independent_of_review_and_recommendations():
    values = {dim: round((i % 10) + 0.1, 1) for i, dim in enumerate(llm_judge.SCORE_DIMS)}
    payload = _score_payload(1, scores=values, skeleton_hits=["主体严重失焦"],
                             flaws=["背景局部杂乱"], fixable=["清理背景"])
    normalized = llm_judge._normalize_score(payload, False, "standard")
    expected = round(sum(values[d] * w for d, w in llm_judge.SCORE_WEIGHTS.items()) / 10, 1)
    assert normalized["raw_total_score"] == normalized["total_score"] == expected
    assert normalized["stars"] == llm_judge.stars_for_score(expected, [])
    assert normalized["score_status"] == "scored"
    assert normalized["review_reasons"] == ["主体严重失焦"]
    assert normalized["review_required"] is True
    assert normalized["rubric_version"] == normalized["cache_version"] == llm_judge.SCORE_CACHE_VERSION
    assert normalized["rubric_version"] != "20261015-score-v5"
    assert isinstance(normalized["verdict"], str)
    assert "winner" not in normalized


@pytest.mark.parametrize("hit, review", [("没有闭眼", False),
                                        ("明确设计意图的闭眼冥想", False),
                                        ("非设计性严重歪斜", True)])
def test_review_exemptions_never_change_score_or_stars(hit, review):
    result = llm_judge._normalize_score(
        _score_payload(1, scores=_canonical_scores(9), skeleton_hits=[hit]), False, "standard")
    assert result["total_score"] == 90 and result["stars"] == 4
    assert result["review_required"] is review
    assert result["review_reasons"] == ([hit] if review else [])


def test_evidence_accepts_48_char_boundary_and_trims_whitespace():
    payload = _score_payload(1, dimension_evidence=_dimension_evidence("  " + "证" * 48 + "  "))
    result = llm_judge._normalize_score(payload, False, "standard")
    assert result["dimension_evidence"] == _dimension_evidence("证" * 48)


@pytest.mark.parametrize("bad_kind", ["missing_dimension", "bad_evidence", "bad_array", "decision"])
def test_score_image_requires_explicit_retry_after_normalization_error(monkeypatch, bad_kind):
    bad = _score_payload(1)
    if bad_kind == "missing_dimension":
        bad["scores"].pop("focus_quality")
    elif bad_kind == "bad_evidence":
        bad["dimension_evidence"]["focus_quality"] = ""
    elif bad_kind == "bad_array":
        bad["flaws"] = "无"
    else:
        bad["winner"] = 1
    responses = [bad, _score_payload(1)]
    calls, waits = [], []
    monkeypatch.setattr(llm_judge, "_client", lambda: object())
    monkeypatch.setattr(llm_judge.time, "sleep", waits.append)

    def chat(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps(responses.pop(0)), reasoning_content=""))])

    monkeypatch.setattr(llm_judge, "_chat_once", chat)
    with pytest.raises(llm_judge.LLMJudgeError):
        llm_judge.score_image(_solid("blue", (20, 20)), "offline")
    assert len(calls) == 1 and waits == []
    result = llm_judge.score_image(_solid("blue", (20, 20)), "offline")
    assert len(calls) == 2 and waits == []
    assert result["total_score"] == 80
    assert result["score_status"] == "scored"


def test_score_image_exhausts_invalid_response_retries_without_fake_score(monkeypatch):
    calls = []
    monkeypatch.setattr(llm_judge, "_client", lambda: object())
    monkeypatch.setattr(llm_judge.time, "sleep", lambda seconds: None)

    def chat(*args, **kwargs):
        calls.append(1)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"scores":{}}'))])

    monkeypatch.setattr(llm_judge, "_chat_once", chat)
    with pytest.raises(llm_judge.LLMJudgeError, match="缺少维度"):
        llm_judge.score_image(_solid("blue", (20, 20)), "offline")
    assert len(calls) == 1


@pytest.mark.parametrize("field, value", [
    ("best", True), ("best", False), ("best", "1"), ("best", 1.0),
    ("best", 0), ("best", -1), ("best", 3), ("best", None),
    ("runner_up", True), ("runner_up", "2"), ("runner_up", 2.0),
    ("runner_up", 0), ("runner_up", 3), ("runner_up", None), ("runner_up", 1),
    ("losers", {"1": "最佳不应出现"}), ("losers", {"3": "越界"}),
    ("losers", {"2.0": "非整数"}), ("losers", {"02": "非规范编号"}),
    ("losers", {"2": None}), ("losers", []), ("reason", ""),
])
def test_recommendation_rejects_invalid_indices_and_fields(monkeypatch, field, value):
    obj = {"best": 1, "runner_up": 2, "reason": "光线层次好", "losers": {"2": "表情稍弱"}}
    obj[field] = value
    monkeypatch.setattr(llm_judge, "_grid_chat", lambda *args, **kwargs: obj)
    images = [{"id": p, "img": _solid("blue", (20, 20))} for p in ("a", "b")]
    with pytest.raises(llm_judge.LLMJudgeError):
        llm_judge.pick_best_in_group(images, "offline")


def test_recommendation_returns_best_runner_up_and_rounds_without_scores(monkeypatch):
    monkeypatch.setattr(llm_judge, "_grid_chat", lambda *args, **kwargs: {
        "best": 2, "runner_up": 3, "reason": "主体与光线呼应", "losers": {"1": "表情略弱"}})
    images = [{"id": p, "img": _solid("blue", (20, 20))} for p in ("a", "b", "c")]
    result = llm_judge.pick_best_in_group(images, "offline")
    assert result["best"] == "b" and result["runner_up"] == "c"
    assert set(result["losers"]) == {"a", "c"}
    assert result["recommendation_status"] == "recommended"
    assert len(result["rounds"]) == 1
    assert result["rounds"][0]["images"] == ["a", "b", "c"]
    assert "scores" not in result and "total_score" not in result
    json.dumps(result)


@pytest.mark.parametrize("n", [10, 18, 90])
def test_large_group_keeps_best_and_runner_up_then_recommends_again(monkeypatch, n):
    paths = [f"p{i}.jpg" for i in range(n)]
    infos = {p: _info(p) for p in paths}
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("blue", (20, 20)))
    calls = []

    def recommend(images, model):
        ids = [item["id"] for item in images]
        calls.append(ids)
        if len(ids) == 1:
            return {"best": ids[0], "runner_up": None, "reason": "仅一张", "losers": {},
                    "recommendation_status": "single", "review_reasons": [], "rounds": []}
        return llm_judge._normalize_recommendation(
            {"best": 1, "runner_up": 2, "reason": "画面层次好"}, ids)

    monkeypatch.setattr(llm_judge, "pick_best_in_group", recommend)
    result = pipeline._pick_for_group(paths, infos, "offline")
    records = result["rounds"]
    for round_no in range(1, records[-1]["round"]):
        previous = [r for r in records if r["round"] == round_no]
        expected = [p for r in previous for p in (r["best"], r["runner_up"]) if p is not None]
        actual = [p for r in records if r["round"] == round_no + 1 for p in r["images"]]
        assert actual == expected
    assert calls[-1] == records[-1]["images"]
    assert records[-1]["final"] is True
    assert result["best"] == paths[0] and result["runner_up"] == paths[1]
    assert len(result["losers"]) == n - 1
    assert result["recommendation_status"] == "recommended"
    json.dumps(result)


def test_final_recommendation_can_promote_an_earlier_runner_up(monkeypatch):
    paths = [f"p{i}" for i in range(18)]
    monkeypatch.setattr(pipeline, "_load", lambda *args, **kwargs: _solid("blue", (20, 20)))
    calls = []

    def recommend(images, model):
        ids = [item["id"] for item in images]
        calls.append(ids)
        best, runner = (2, 1) if len(calls) == 3 else (1, 2)
        return llm_judge._normalize_recommendation(
            {"best": best, "runner_up": runner, "reason": "瞬间自然"}, ids)

    monkeypatch.setattr(llm_judge, "pick_best_in_group", recommend)
    result = pipeline._pick_for_group(paths, {p: _info(p) for p in paths}, "offline")
    assert result["best"] == "p1" and result["runner_up"] == "p0"
    assert "p1" not in result["losers"]
    assert len(calls) == 3


@pytest.mark.parametrize("failure", ["invalid", "error", "partial_read", "all_unreadable", "final_error"])
def test_recommendation_failures_return_unknown_and_never_select_first(monkeypatch, failure):
    paths = [f"p{i}" for i in range(18)]
    calls = []
    monkeypatch.setattr(pipeline, "_load", lambda info, *args, **kwargs:
                        None if failure == "all_unreadable" or (failure == "partial_read" and info.path == "p1")
                        else _solid("blue", (20, 20)))

    def recommend(images, model):
        calls.append(images)
        if failure == "invalid":
            return {"best": "outside", "runner_up": "p1", "recommendation_status": "recommended"}
        if failure == "error" or (failure == "final_error" and len(calls) == 3):
            raise llm_judge.LLMJudgeError("推荐服务失败")
        return llm_judge._normalize_recommendation(
            {"best": 1, "runner_up": 2, "reason": "构图舒展"}, [im["id"] for im in images])

    monkeypatch.setattr(llm_judge, "pick_best_in_group", recommend)
    result = pipeline._pick_for_group(paths, {p: _info(p) for p in paths}, "offline")
    assert result["best"] is None and result["runner_up"] is None
    assert result["recommendation_status"] == "unknown"
    assert result["losers"] == {} and result["review_reasons"]
    assert result["rounds"][-1]["recommendation_status"] == "unknown"
    json.dumps(result)


def test_unknown_recommendation_does_not_prevent_all_independent_scores(monkeypatch):
    paths = ["a.jpg", "b.jpg", "c.jpg"]
    infos = [_info(p, timestamp=i) for i, p in enumerate(paths)]
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": [paths], "singles": []})
    monkeypatch.setattr(pipeline, "_load", lambda *a, **kw: _solid("blue", (20, 20)))
    monkeypatch.setattr(llm_judge, "_grid_chat", lambda *a, **kw: {
        "best": True, "runner_up": 2, "reason": "非法编号"})
    calls = []
    focus_by_path = {path: 6 + index for index, path in enumerate(paths, 1)}

    def score(image, *args, **kwargs):
        calls.append(kwargs)
        focus = focus_by_path[image.info.get("source_path", "")]
        return llm_judge._normalize_score(_score_payload(1, focus=focus), False, "standard")

    def load(info, *args, **kwargs):
        image = _solid("blue", (20, 20))
        image.info["source_path"] = info.path
        return image

    monkeypatch.setattr(pipeline, "_load", load)
    monkeypatch.setattr(llm_judge, "score_image", score)
    events = []
    groups = pipeline.run_tycoon_pipeline(infos, "offline", score_scope="selected_only",
                                          progress_cb=lambda *args: events.append(args))
    group = groups[0]
    assert group["best"] is None and group["runner_up"] is None
    assert group["recommendation_status"] == "unknown" and group["suggestion_only"] is True
    assert group["losers"] == {} and group["review_reasons"] and group["rounds"]
    assert set(group["scores"]) == set(paths)
    assert [group["scores"][p]["total_score"] for p in paths] == [79.2, 80, 80.8]
    assert [e for e in events if e[0] == "scoring"][-1][2] == 3


def test_pipeline_catches_recommendation_error_without_fake_selection(monkeypatch):
    paths = ["a.jpg", "b.jpg"]
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": [paths], "singles": []})
    monkeypatch.setattr(pipeline, "_pick_for_group", lambda *a, **kw:
                        (_ for _ in ()).throw(llm_judge.LLMJudgeError("服务失败")))
    monkeypatch.setattr(pipeline, "_load", lambda *a, **kw: _solid("blue", (20, 20)))
    monkeypatch.setattr(llm_judge, "score_image", lambda *a, **kw:
                        llm_judge._normalize_score(_score_payload(1), False, "standard"))
    result = pipeline.run_tycoon_pipeline([_info(p) for p in paths], "offline")[0]
    assert result["best"] is None and result["runner_up"] is None
    assert result["recommendation_status"] == "unknown" and result["losers"] == {}
    assert set(result["scores"]) == set(paths)


def test_recommendation_cancel_is_propagated(monkeypatch):
    paths = ["a", "b"]
    monkeypatch.setattr(pipeline, "_load", lambda *a, **kw: _solid("blue", (20, 20)))
    monkeypatch.setattr(llm_judge, "pick_best_in_group", lambda *a, **kw:
                        (_ for _ in ()).throw(pipeline.TycoonCancel()))
    with pytest.raises(pipeline.TycoonCancel):
        pipeline._pick_for_group(paths, {p: _info(p) for p in paths}, "offline")


def test_grid_scores_extreme_images_and_preserves_all_results(monkeypatch):
    paths = ["black.jpg", "white.jpg"]
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": [], "singles": paths})
    monkeypatch.setattr(pipeline, "_load", lambda info, *a, **kw:
                        _solid("black" if info.path == paths[0] else "white", (20, 20)))
    calls = []

    def score_grid(images, *args, **kwargs):
        calls.append([item["id"] for item in images])
        return {"scores": {item["id"]: llm_judge._normalize_score(
            _score_payload(i, scores=_canonical_scores(i)), False, "standard")
            for i, item in enumerate(images, 1)}}

    monkeypatch.setattr(llm_judge, "score_images_batch", score_grid)
    result = pipeline.run_tycoon_pipeline([_info(p) for p in paths], "offline",
                                           score_granularity="grid_2x2")
    assert calls == [paths]
    assert [group["scores"][p]["total_score"] for group, p in zip(result, paths)] == [10, 20]
    assert all(group["suggestion_only"] for group in result)


def test_pipeline_incomplete_grid_results_fall_back_for_every_photo(monkeypatch):
    paths = ["a.jpg", "b.jpg"]
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": [], "singles": paths})
    monkeypatch.setattr(pipeline, "_load", lambda *a, **kw: _solid("blue", (20, 20)))
    monkeypatch.setattr(llm_judge, "score_images_batch", lambda *a, **kw: {"scores": {}})
    calls = []
    monkeypatch.setattr(llm_judge, "score_image", lambda *a, **kw: calls.append(kw) or
                        llm_judge._normalize_score(_score_payload(1), False, "standard"))
    result = pipeline.run_tycoon_pipeline([_info(p) for p in paths], "offline",
                                           score_granularity="grid_2x2")
    assert len(calls) == 2
    assert all(set(group["scores"]) == set(group["images"]) for group in result)


def test_pipeline_failure_keeps_advanced_review_profile_without_fake_scores(monkeypatch):
    paths = ["a.jpg", "b.jpg"]
    monkeypatch.setattr(pipeline, "group_all", lambda *a, **kw: {"multi": [], "singles": paths})
    monkeypatch.setattr(pipeline, "_load", lambda *a, **kw: None)
    result = pipeline.run_tycoon_pipeline([_info(p) for p in paths], "offline", strength="advanced")
    for group in result:
        score = group["scores"][group["images"][0]]
        assert score["total_score"] is None and score["stars"] is None
        assert score["verdict"] == "review" and score["review_reasons"]
        assert score["pass_line"] == 78 and score["score_profile"] == "advanced"
        assert score["cache_version"] == llm_judge.SCORE_CACHE_VERSION
