"""R18：已评分独照也能「人工确认独照」，但不得绕过接受、写入与原星级保护（规格 05 R18/R34–R37）。"""
import pytest

import app
from pic_selecter import rating_decisions_v2 as ratings
from test_rating_protection import task  # noqa: F401  复用真实文件 + 真实原星级的夹具

HEADERS = {"Origin": "http://localhost"}


def _solo(task):
    st, g, paths = task
    g.images = paths[:1]
    g.ai_scores = {paths[0]: g.ai_scores[paths[0]]}
    assert not app._score_requires_review(g.ai_scores[paths[0]]), "夹具应为有效评分"
    return st, g, paths[0]


def _decide(decision):
    return app.app.test_client().post("/api/ai_review/solo_decision",
                                      json={"index": 0, "decision": decision}, headers=HEADERS)


@pytest.mark.parametrize("decision", ["keep", "reject"])
def test_scored_solo_manual_decision_only_saves(task, decision, monkeypatch):
    st, g, path = _solo(task)
    monkeypatch.setattr(app, "apply_group", lambda *a: pytest.fail("人工决定不得立即写文件"))
    response = _decide(decision)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["requires_apply"] is True
    assert g.finished and g.review_status == "confirmed"
    assert g.decision_source == ("manual_confirm" if decision == "keep" else "manual_reject")
    assert (g.winner == path) if decision == "keep" else (g.losers == [path] and g.winner is None)
    assert g.ai_scores[path]["evaluation_id"] == "test-0", "原始 AI 评分必须保留"
    assert ratings.read_rating(path) == 5, "原片星级不得变化"
    assert not g.rating_writes


def test_scored_solo_already_decided_is_refused(task):
    st, g, path = _solo(task)
    assert _decide("keep").status_code == 200
    response = _decide("reject")
    assert response.status_code == 409
    assert g.winner == path and g.decision_source == "manual_confirm"


def test_accepted_scored_solo_requires_undo_first(task):
    st, g, path = _solo(task)
    st.selection_config["rating_policy"] = "use_ai"
    ratings.accept(st, "use_ai", [])
    assert ratings.view(g, path, st)["score_accepted"]
    before = dict(g.rating_decisions[path])
    response = _decide("reject")
    assert response.status_code == 409
    assert "撤销接受" in response.get_json()["error"]
    assert not g.finished and g.rating_decisions[path] == before
    assert ratings.read_rating(path) == 5


def test_protected_scored_solo_is_refused_and_stars_kept(task):
    st, g, path = _solo(task)
    ratings.set_protection(st, ratings.photo_id(path), True)
    response = _decide("keep")
    assert response.status_code == 409
    assert "保留原星级" in response.get_json()["error"]
    assert not g.finished and ratings.read_rating(path) == 5


@pytest.mark.parametrize("status", ["written", "writing", "failed"])
def test_written_scored_solo_is_refused(task, status):
    st, g, path = _solo(task)
    g.rating_writes[path] = {"status": status}
    assert _decide("keep").status_code == 409
    assert not g.finished


def test_failed_solo_rule_unchanged_can_redecide(task):
    st, g, path = _solo(task)
    g.ai_scores[path] = {"score_status": "needs_review", "review_required": True, "stars": None, "total_score": None}
    assert _decide("keep").status_code == 200
    assert _decide("reject").status_code == 200, "评级失败独照维持原规则：未写入前可改决定"
    assert g.losers == [path]
