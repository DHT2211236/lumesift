"""New depth scale and bulk arena; isolated file transfers and no network."""
from pathlib import Path
import threading

import pytest

import app
from pic_selecter import hybrid_pipeline, photo_cache, rating_decisions_v2 as ratings, scoring_ordinal, selection, star_rules
from pic_selecter.grouper import ImageInfo
from test_archive_progress_2308 import archive, post as apply, pair
from test_photo_actions_2313 import post


def score(prediction, path):
    return dict(photo_id=ratings.photo_id(path), evaluation_id=f"score-{Path(path).stem}", score_status="scored",
                review_required=False, stars=star_rules.stars_for(prediction, "main_alt"), star_mapping="main_alt",
                scoring_protocol=scoring_ordinal.PROTOCOL, ordinal_result=dict(prediction=prediction, confidence=.9, reason="Test."))


@pytest.mark.parametrize("a,b,expected,stars", [(2, 2, False, [5, 4]), (1, 1, False, [3, 2]),
    (0, 0, False, [1, 1]), (1, 2, True, [3, 5]), (2, 0, False, [5, 1])])
def test_group_rank_keeps_api_prediction_and_local_rank(a, b, expected, stars):
    scores = {"a": score(a, "a"), "b": score(b, "b")}
    assert star_rules.rank_group(scores, ["a", "b"]) == (["b", "a"] if expected else ["a", "b"])
    assert [r["stars"] for r in scores.values()] == stars
    assert [r["local_rank"] for r in scores.values()] == [1, 2]
    assert [r["ordinal_result"]["prediction"] for r in scores.values()] == [a, b]
    assert all(map(scoring_ordinal.valid_record, scores.values()))


def test_missing_candidate_is_not_a_low_grade():
    scores = {"a": score(2, "a"), "b": {"score_status": "needs_review"}}
    assert star_rules.rank_group(scores, ["a", "b"]) == ["a", "b"]
    assert scores["a"]["stars"] == 5
    assert "stars" not in scores["b"]


def test_original_companion_rating_skips_provider_and_resume_keeps_evaluation_id(archive, monkeypatch):
    state, group, (a, b, c), _ = archive
    raw = pair(state, group, a)
    infos = [ImageInfo(path=p, phash="0", companions=[raw] if p == a else []) for p in (a, b, c)]
    calls, history = [], {}
    monkeypatch.setattr(ratings, "original_ratings", lambda p, _: {p: None, raw: 2} if p == a else {p: None})
    monkeypatch.setattr(selection, "enrich", lambda i, config: i)
    monkeypatch.setattr(hybrid_pipeline.clustering, "_split_by_time_gaps", lambda _: [[0, 1, 2]])
    monkeypatch.setattr(hybrid_pipeline.grouper, "group_infos", lambda items, **_: [items])
    def recommend(items, config):
        paths = [i.path for i in items]
        return dict(images=paths, selected=paths, best=paths[0], runner_up=paths[-1] if len(paths) > 1 else None,
                    recommendation_status="recommended" if len(paths) > 1 else "single", pick_reason="Fake local recommendation.")
    monkeypatch.setattr(selection, "recommend", recommend)

    def score_paths(infos, paths, model, *, poll_paths, **_):
        results = {}
        for _ in range(500):
            additions, finished = poll_paths()
            calls.extend(additions)
            results.update((p, score(2, p)) for p in additions)
            if finished:
                return results
            threading.Event().wait(.01)
        pytest.fail("本地推荐未完成")
    monkeypatch.setattr(hybrid_pipeline, "score_paths", score_paths)
    config = selection.normalize({"rating_policy": "original_5", "star_mapping": "main_alt"})
    def run():
        return hybrid_pipeline.run(infos, "test", config=config, checkpoint=history,
                                   checkpoint_cb=lambda key, value: history.update({key: value}))
    first = run()
    again = run()
    original = next(g["scores"][a] for g in first if a in g["images"])
    assert next(g["images"] for g in first if a in g["images"]) == [a]
    assert original["stars"] == 5 and original["rating_origin"] == "original_5"
    assert original["evaluation_id"] == next(g["scores"][a]["evaluation_id"] for g in again if a in g["images"])
    assert sorted(calls) == sorted([b, c, b, c])


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_final_buckets_include_same_grade_alternate_and_original_five(archive, mode):
    state, group, (a, b, c), operation = archive
    raw = pair(state, group, c)
    assert ratings.write_rating(raw, 2)[0] is None
    state.mode = mode
    state.selection_config.update(star_mapping="main_alt", rating_policy="original_5", file_check_mode="filename")
    group.images = [a, b]
    group.rating_decisions = {}
    group.ai_scores = {a: score(2, a), b: score(2, b)}
    star_rules.rank_group(group.ai_scores, [a, b])
    solo = app.GroupState(images=[c], ai_picked=True, recommendation_status="single",
                          ai_suggested_winner=c, ai_scores={c: star_rules.original_record(c, {c: None, raw: 2})})
    state.groups.append(solo)
    for p in (a, b, c):
        photo_cache.ensure(p, state.companions.get(p, []), folder=state.folder, file_check_mode="filename")
    before = {p: Path(p).read_bytes() for p in (a, b, c, raw)}
    accepted = ratings.accept(state, "original_5", [])
    assert len(accepted["accepted"]) == 3 and not accepted["skipped"], accepted
    assert all(Path(p).read_bytes() == data for p, data in before.items())
    assert ratings.archive_level(group, b) == 4
    assert ratings.archive_level(solo, c) == 5
    assert solo.rating_decisions[c]["rating_source"] == "original_5"
    assert solo.rating_decisions[c]["original_ratings"] == {c: None, raw: 2}
    response = apply(operation)
    assert response.status_code == 200, response.json
    assert (Path(state.archive_root) / "4星" / Path(b).name).exists()
    assert (Path(state.archive_root) / "5星" / Path(raw).name).exists()
    assert ratings.read_rating(Path(state.archive_root) / "5星" / Path(raw).name) == 5


def test_bulk_arena_preview_rejects_stale_and_preserves_ongoing_duel(archive):
    state, first, (a, b, c), _ = archive
    solo = app.GroupState(images=[a], ai_picked=True)
    written = app.GroupState(images=[b, c], ai_picked=True, rating_writes={b: {"status": "failed"}})
    settled = app.GroupState(images=[b, c], finished=True, decision_source="manual_arena")
    ongoing = app.GroupState(images=[a, c], left=c, right=a)
    state.groups += [solo, written, settled, ongoing]
    state.current_group = 4
    before = {p: Path(p).read_bytes() for p in (a, b, c)}
    preview = post("enter_arena", {"scope": "all", "preview": True}).json
    assert preview["count"] == 1 and preview["accepted_pending"] == 1
    assert sum(preview["skipped"].values()) == 4
    assert first.finished and not first.rating_decisions[a].get("arena_pending")
    first.version += 1
    changed = post("enter_arena", {"scope": "all", "token": preview["token"]})
    assert changed.status_code == 409 and changed.json["code"] == "ARENA_SCOPE_CHANGED"
    result = post("enter_arena", {"scope": "all", "token": changed.json["token"]})
    assert result.status_code == 200 and result.json["redo"] == 1
    assert state.current_group == 4 and ongoing.left == c and ongoing.right == a
    assert first.rating_decisions[a]["arena_pending"]
    assert ratings.archive_level(first, a) is None and not ratings.view(first, a)["can_write_rating"]
    assert all(Path(p).read_bytes() == data for p, data in before.items())
    assert post("enter_arena", {"scope": "all", "token": changed.json["token"]}).status_code == 409

