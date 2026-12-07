from types import SimpleNamespace as NS

import numpy as np
import pytest

from pic_selecter import grouping_v23 as grouping, selection


def info(name, vector=(1., 0.), timestamp=None, camera="test", faces=()):
    return NS(path=name, dinov2=np.array(vector), timestamp=timestamp,
              exif_summary={"camera": camera}, face_embeddings=list(faces))


def test_complete_link_does_not_merge_a_chain():
    edges = {frozenset((0, 1)), frozenset((1, 2))}
    groups = grouping.complete_link(3, [(0, 1), (1, 2)], lambda a, b: frozenset((a, b)) in edges)
    assert groups == [[0, 1], [2]]


def test_identical_timestamps_do_not_force_a_merge():
    photos = [info("a", timestamp=1), info("b", timestamp=1)]
    pairs, _ = grouping.candidates(photos)
    assert pairs == [(0, 1)]
    assert grouping.complete_link(2, pairs, lambda a, b: False) == [[0], [1]]


def test_global_retrieval_handles_missing_time_and_dense_bursts():
    photos = [info(str(n), timestamp=1) for n in range(16)]
    pairs, _ = grouping.candidates(photos, topk=1)
    assert len(pairs) == 16 * 15 // 2
    assert grouping.candidates([info("a"), info("b")], topk=1)[0] == [(0, 1)]


def test_mtime_and_filename_are_not_used():
    a, b = info("001.jpg", vector=(1., 0.)), info("002.jpg", vector=(0., 1.))
    a.mtime = b.mtime = 1
    assert grouping.candidates([a, b])[0] == []


def matches(transform=lambda p: p):
    points = np.array([(x, y) for x in range(50, 960, 100) for y in range(50, 760, 100)], np.float32)
    return dict(points0=points.tolist(), points1=transform(points).tolist(), size0=[1024, 800], size1=[1024, 800])


def test_geometry_accepts_small_burst_displacement():
    result = grouping.geometry(matches(lambda p: p + [8, 4]))
    assert result["passed"] and result["inliers"] >= 40


def test_geometry_rejects_large_crops_and_sparse_background():
    assert not grouping.geometry(matches(lambda p: p * .5))["passed"]
    raw = matches()
    raw["points0"] = (np.array(raw["points0"]) * .1).tolist()
    raw["points1"] = raw["points0"]
    assert not grouping.geometry(raw)["passed"]
    assert not grouping.geometry(dict(points0=[], points1=[], size0=[100, 100], size1=[100, 100]))["passed"]


def test_face_id_requires_one_to_one_matches_and_tolerates_missed_detections():
    assert not grouping._face_compatible(info("a", faces=[[1, 0]]), info("b", faces=[[0, 1]]))
    assert grouping._face_compatible(info("a", faces=[[1, 0]]), info("b"))
    assert not grouping._face_compatible(info("a", faces=[[1, 0], [0, 1]]),
                                         info("b", faces=[[1, 0], [1, 0]]))


def test_protocol_is_explicit_and_survives_normalization():
    config = selection.normalize({"grouping_protocol": grouping.PROTOCOL}, "expert")
    assert grouping.active(config)
    assert not grouping.active(selection.normalize(engine="expert"))
    with pytest.raises(ValueError):
        selection.normalize({"grouping_protocol": "unknown"})


def test_visible_new_primary_face_does_not_merge_with_same_background():
    a = info("a", faces=[[1, 0]])
    b = info("b", faces=[[1, 0], [0, 1]])
    a.quality = {"faces_detail": [dict(det_score=.93, area_ratio=.08)]}
    b.quality = {"faces_detail": [dict(det_score=.93, area_ratio=.08), dict(det_score=.92, area_ratio=.05)]}
    assert not grouping._face_compatible(a, b)
    b.quality["faces_detail"][1]["area_ratio"] = .011
    assert grouping._face_compatible(a, b)


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 6, 12, 13, 24, 25, 36, 100, 150, 1201])
@pytest.mark.parametrize("limit", [3, 5, 12])
def test_long_groups_remain_contiguous_and_balanced_without_exif(count, limit):
    photos = [info(f"{i:04}.jpg") for i in range(count)]
    segments = list(grouping.split_long_groups([photos], limit))
    assert [i.path for segment in segments for i in segment] == [i.path for i in photos]
    assert len(segments) == (count + limit - 1) // limit
    sizes = [len(s) for s in segments]
    assert max(sizes) <= limit and max(sizes) - min(sizes) <= 1
    assert count == 1 or min(sizes) >= 2


def test_segment_limit_validates_without_adding_a_key_to_historical_configs():
    assert "burst_segment_limit" not in selection.normalize()
    for limit in (3, 5, 12):
        assert selection.normalize({"burst_segment_limit": limit})["burst_segment_limit"] == limit
    for limit in (False, 1, 6, 5., "12", None):
        with pytest.raises(ValueError, match="长连拍"):
            selection.normalize({"burst_segment_limit": limit})


def test_long_group_prefers_nearby_capture_gap_then_visual_change():
    photos = [info(f"{i:02}.jpg", timestamp=i / 10 + (3 if i >= 8 else 0)) for i in range(15)]
    assert [len(g) for g in grouping.split_long_groups([photos[::-1]])] == [8, 7]
    for i, photo in enumerate(photos):
        photo.timestamp = None
        if i >= 8:
            photo.dinov2 = np.array([.79, .61])
    assert [len(g) for g in grouping.split_long_groups([photos])] == [8, 7]


def test_fga_pair_cache_resume_and_cancellation(monkeypatch, tmp_path):
    monkeypatch.setattr(grouping, "DATA", tmp_path)
    monkeypatch.setattr(grouping, "_key", lambda i: i.path)
    calls = []
    def pick(operation, payload, cancel):
        calls.append(payload)
        return dict(scores=[8., 7.], device="test")
    monkeypatch.setattr(grouping.vision, "local_operation", pick)
    config = selection.normalize({"grouping_protocol": grouping.PROTOCOL})
    photos = [info("a"), info("b"), info("c")]
    first = grouping.recommend(photos, config)
    assert len(calls) == 3 and first["selected"] == ["a", "b"]
    assert grouping.recommend(photos, config) == first and len(calls) == 3
    from pic_selecter.llm_runtime import TaskStopped
    with pytest.raises(TaskStopped):
        grouping.recommend(photos, config, lambda: True)


def test_geometry_pair_cache_reuses_measurements_when_strictness_changes(monkeypatch, tmp_path):
    monkeypatch.setattr(grouping, "DATA", tmp_path)
    monkeypatch.setattr(grouping, "_key", lambda i: i.path)
    calls = []
    def match(operation, payload, cancel):
        calls.append(payload)
        return matches()
    monkeypatch.setattr(grouping.vision, "local_operation", match)
    photos = [info("a"), info("b")]
    progress = []
    assert len(grouping.group(photos, progress=lambda *v: progress.append(v))) == 1
    assert progress[-1][0] == progress[-1][1] and "完成" in progress[-1][2]
    grouping.group(photos, "strict")
    assert len(calls) == 1


def test_match_failure_is_not_replaced_by_fake_similarity(monkeypatch, tmp_path):
    monkeypatch.setattr(grouping, "DATA", tmp_path)
    monkeypatch.setattr(grouping, "_key", lambda i: i.path)
    def fail(*args):
        raise RuntimeError("missing weights")
    monkeypatch.setattr(grouping.vision, "local_operation", fail)
    with pytest.raises(RuntimeError, match="missing weights"):
        grouping.group([info("a"), info("b")])


def test_minor_face_detections_do_not_reject_a_burst():
    a = info("a", faces=[[1., 0.]])
    b = info("b", faces=[[1., 0.], [0., 1.]])
    a.quality = dict(faces_detail=[dict(det_score=.95, area_ratio=.02)])
    b.quality = dict(faces_detail=[dict(det_score=.95, area_ratio=.02), dict(det_score=.55, area_ratio=.001)])
    assert grouping._face_compatible(a, b)


def test_aliked_fallback_is_cached_and_does_not_override_a_good_sift_pair(monkeypatch, tmp_path):
    monkeypatch.setattr(grouping, "DATA", tmp_path)
    monkeypatch.setattr(grouping, "_key", lambda i: i.path)
    calls = []
    def match(operation, payload, cancel):
        calls.append(payload.get("algorithm", "sift"))
        return matches() if payload.get("algorithm") == "aliked" else dict(points0=[], points1=[], size0=[1024,800], size1=[1024,800])
    monkeypatch.setattr(grouping.vision, "local_operation", match)
    assert len(grouping.group([info("a"), info("b")])) == 1
    assert calls == ["sift", "aliked"]
    assert len(grouping.group([info("a"), info("b")])) == 1
    assert calls == ["sift", "aliked"]


def test_empty_sift_and_aliked_keep_both_photos_as_singles_with_visible_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(grouping, "DATA", tmp_path)
    monkeypatch.setattr(grouping, "_key", lambda i: i.path)
    calls, progress = [], []
    def match(operation, payload, cancel):
        calls.append(payload.get("algorithm", "sift"))
        return dict(points0=[], points1=[], size0=[64, 96], size1=[64, 96])
    monkeypatch.setattr(grouping.vision, "local_operation", match)
    photos = [info("a"), info("b")]
    assert grouping.group(photos, progress=lambda *args: progress.append(args)) == [[photos[0]], [photos[1]]]
    assert calls == ["sift", "aliked"]
    assert any("匹配不足" in event[2] for event in progress)
    assert grouping.group(photos) == [[photos[0]], [photos[1]]]
    assert calls == ["sift", "aliked"]


def test_modern_pipeline_freezes_global_groups_then_streams_recommendations(monkeypatch):
    import threading
    import time
    from pic_selecter import hybrid_pipeline as hybrid
    from pic_selecter.grouper import ImageInfo
    photos = [ImageInfo(path=p, phash="0", quality={}) for p in ("a", "b")]
    monkeypatch.setattr(selection, "enrich", lambda i, c: i)
    monkeypatch.setattr(hybrid.wire, "fingerprint", lambda i: i.path)
    monkeypatch.setattr(hybrid.clustering, "_split_by_time_gaps", lambda *a: pytest.fail("New grouping must search the whole manifest"))
    grouped = []
    def groups(source, **kwargs):
        grouped.extend(i.path for i in source)
        return [[i] for i in source]
    monkeypatch.setattr(hybrid.grouper, "group_infos", groups)
    reached_api = threading.Event()
    def recommend(source, config, cancel):
        assert grouped == ["a", "b"]
        if source[0].path == "b":
            assert reached_api.wait(3)
        p = source[0].path
        return dict(images=[p], selected=[p])
    monkeypatch.setattr(grouping, "recommend", recommend)
    def score(infos, paths, model, **kwargs):
        scores = {}
        while True:
            additions, finished = kwargs["poll_paths"]()
            for p in additions:
                scores[p] = {"stars": 2}
                reached_api.set()
            if finished:
                return scores
            time.sleep(.001)
    monkeypatch.setattr(hybrid, "score_paths", score)
    result = hybrid.run(photos, "mock", config=selection.normalize({"grouping_protocol": grouping.PROTOCOL}))
    assert len(result) == 2 and all(g["scores"] for g in result)


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("scope,expected", [("selected_only", {"a"}), ("all_images", {"a", "b"})])
def test_pipeline_respects_scoring_scope_for_group_members(monkeypatch, cached, scope, expected):
    import time
    from pic_selecter import hybrid_pipeline as hybrid
    from pic_selecter.grouper import ImageInfo
    photos = [ImageInfo(path=p, phash="0", quality={}) for p in ("a", "b")]
    config = selection.normalize({"grouping_protocol": grouping.PROTOCOL})
    monkeypatch.setattr(selection, "enrich", lambda i, c: i)
    monkeypatch.setattr(hybrid.wire, "fingerprint", lambda i: i.path)
    monkeypatch.setattr(hybrid.grouper, "group_infos", lambda source, **kw: [source])
    monkeypatch.setattr(grouping, "recommend", lambda *a: dict(images=["a", "b"], selected=["a"]))
    def score(infos, paths, model, **kwargs):
        result = {}
        while True:
            additions, finished = kwargs["poll_paths"]()
            result.update({p: {"stars": 2} for p in additions})
            if finished:
                return result
            time.sleep(.001)
    monkeypatch.setattr(hybrid, "score_paths", score)
    checkpoint = {}
    def save(stage, value):
        checkpoint[stage] = value
    options = dict(config=config, checkpoint=checkpoint, checkpoint_cb=save, score_scope=scope)
    result = hybrid.run(photos, "mock", **options)
    if cached:
        monkeypatch.setattr(hybrid.grouper, "group_infos", lambda *a, **kw: pytest.fail("Should use saved grouping"))
        result = hybrid.run(photos, "mock", **options)
    assert set(result[0]["scores"]) == expected


def test_checkpoint_keeps_segments_and_reuses_successful_first_rating(tmp_path, monkeypatch):
    import copy
    import time
    from PIL import Image
    from pic_selecter import hybrid_pipeline as hybrid, llm_runtime, scoring_ordinal as ordinal
    from pic_selecter.grouper import ImageInfo
    from pic_selecter.rating_decisions_v2 import photo_id

    photos = []
    for i in range(13):
        path = tmp_path / f"{i:02}.jpg"
        Image.new("RGB", (40, 30), (i * 12, 30, 50)).save(path)
        photos.append(ImageInfo(str(path), "0", timestamp=i / 10, quality={}))
    monkeypatch.setattr(selection, "enrich", lambda i, c: i)
    monkeypatch.setattr(hybrid.wire, "fingerprint", lambda i: i.path)
    monkeypatch.setattr(hybrid.grouper, "group_infos", lambda source, **kw: [source])
    picks, requests = [], []

    def recommend(group, config, cancel):
        paths = [i.path for i in group]
        picks.append(paths)
        return dict(images=paths, best=paths[0], runner_up=paths[1], selected=paths[:2], pick_reason="QA")

    def request(infos, *args, **kwargs):
        assert len(infos) == 1
        path = infos[0].path
        requests.append(path)
        return {photo_id(path): dict(prediction=2, reason="Mock request", confidence=.9)}, {"model": "test"}

    monkeypatch.setattr(grouping, "recommend", recommend)
    monkeypatch.setattr(ordinal, "request", request)
    config = selection.normalize(dict(grouping_protocol=grouping.PROTOCOL, scoring_protocol=ordinal.PROTOCOL))
    checkpoint = {}

    def save(key, value):
        checkpoint[key] = copy.deepcopy(value)

    def stop_after_one(infos, paths, model, **kwargs):
        while not (available := kwargs["poll_paths"]()[0]):
            time.sleep(.001)
        ordinal.score_paths(infos, available[:1], model, config=config, checkpoint_cb=save)
        raise llm_runtime.TaskStopped("QA simulated interruption")

    with monkeypatch.context() as scoped:
        scoped.setattr(hybrid, "score_paths", stop_after_one)
        with pytest.raises(llm_runtime.TaskStopped, match="QA simulated"):
            hybrid.run(photos, "test", config=config, checkpoint=checkpoint, checkpoint_cb=save)
    frozen = copy.deepcopy(next(iter(checkpoint["local_groups"].values())))
    assert [len(group) for group in frozen["layout"]] == [6, 7]
    assert requests == [photos[0].path]
    monkeypatch.setattr(hybrid.grouper, "group_infos", lambda *a, **kw: pytest.fail("re-grouped a frozen layout"))
    result = hybrid.run(photos, "test", config=config, checkpoint=checkpoint, checkpoint_cb=save)
    expected = [photos[i].path for i in (0, 1, 6, 7)]
    assert sorted(requests) == sorted(expected)
    assert len(picks) == 2 and [len(g["scores"]) for g in result] == [2, 2]
