import json
import os
import tempfile
from pathlib import Path

import pytest

import app as app_module


def test_app_main_sets_runtime_env(monkeypatch):
    called = {}

    monkeypatch.setattr(app_module, "setup_logger", lambda folder=None: None)
    monkeypatch.setattr(app_module.threading, "Timer", lambda *args, **kwargs: type("T", (), {"start": lambda self: None})())
    monkeypatch.setattr(app_module.app, "run", lambda **kwargs: called.update(kwargs))
    monkeypatch.setattr(app_module, "SCRIPT_TOKEN", None)
    monkeypatch.setattr(app_module.sys, "argv", ["app.py", "--runtime", "cpu", "--port", "6060", "--no-browser"])

    app_module.main()

    assert os.environ["PIC_SELECTER_RUNTIME"] == "cpu"
    assert called["port"] == 6060


def test_apply_runtime_selection_resets_cached_device(monkeypatch):
    from pic_selecter import vision
    vision._DEVICE = "sentinel"
    monkeypatch.setenv("PIC_SELECTER_RUNTIME", "auto")

    app_module._apply_runtime_selection("cpu")

    assert os.environ["PIC_SELECTER_RUNTIME"] == "cpu"
    assert vision._DEVICE is None


def test_ai_review_recovers_photo_grid_for_legacy_session(monkeypatch, tmp_path):
    paths = [str(tmp_path / "first.jpg"), str(tmp_path / "second.jpg")]
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=True, engine="tycoon", tycoon_ai=True,
        groups=[app_module.GroupState(images=paths, winner=paths[0], losers=[paths[1]])],
    )
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)

    response = app_module.app.test_client().get("/api/ai_review")

    assert response.status_code == 200
    payload = response.get_json()
    assert [item["path"] for item in payload["photo_items"]] == paths
    assert [item["index"] for item in payload["photo_items"]] == [0, 1]
    # 修复后：legacy session 无 ai_scores → winner/loser 均无有效评分 → 都应标记为 "review"
    assert [item["status"] for item in payload["photo_items"]] == ["review", "review"]


def _review_failed_solo_session(tmp_path):
    path = str(tmp_path / "failed.jpg")
    score = {
        "total_score": None,
        "stars": None,
        "verdict": "review",
        "score_status": "needs_review",
        "review_required": True,
    }
    group = app_module.GroupState(
        images=[path], ai_picked=True, ai_scores={path: score}
    )
    return app_module.SessionState(
        folder=str(tmp_path), dry_run=True, mode="rate", engine="tycoon",
        tycoon_ai=True, groups=[group]
    )


def test_failed_solo_requires_review_before_accept(monkeypatch, tmp_path):
    """A1.1：评分失败的独照不应出现在 /api/ai_review/accept 的处理列表中，
    该接口只批量确认多图组的 AI 建议；独照必须走 solo_decision。"""
    session = _review_failed_solo_session(tmp_path)
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)

    response = app_module.app.test_client().post(
        "/api/ai_review/accept", headers={"Origin": "http://localhost"}
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["accepted"] == 0
    assert session.groups[0].finished is False
    assert session.groups[0].ai_picked is True
    review = app_module.app.test_client().get("/api/ai_review").get_json()
    assert review["score_review_pending"] == [{
        "group_index": 0,
        "path": session.groups[0].images[0],
        "name": "failed.jpg",
        "reason": "独照评分失败，需人工逐张处理",
        "is_multi": False,
    }]
    assert review["groups"][0]["can_accept_ai"] is False


def test_accept_valid_reject_solo_is_confirmed_as_loser(monkeypatch, tmp_path):
    path = str(tmp_path / "rejected-solo.jpg")
    score = {"total_score": 42, "stars": 0, "verdict": "reject",
             "score_status": "scored", "review_required": False}
    solo = app_module.GroupState(images=[path], ai_picked=True, ai_scores={path: score})
    session = app_module.SessionState(folder=str(tmp_path), dry_run=False, mode="rate",
                                      engine="tycoon", tycoon_ai=True, groups=[solo])
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)

    response = app_module.app.test_client().post(
        "/api/ai_review/accept", headers={"Origin": "http://localhost"})

    assert response.status_code == 200
    assert response.get_json()["accepted"] == 1
    assert solo.finished and solo.winner is None and solo.losers == [path]


def test_accept_valid_solo_is_included_in_batch_accept(monkeypatch, tmp_path):
    path = str(tmp_path / "valid-solo.jpg")
    score = {"total_score": 82, "stars": 3, "verdict": "pass",
             "score_status": "scored", "review_required": False}
    solo = app_module.GroupState(images=[path], ai_picked=True,
                                 ai_scores={path: score})
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=True, mode="rate", engine="tycoon",
        tycoon_ai=True, groups=[solo]
    )
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)

    response = app_module.app.test_client().post(
        "/api/ai_review/accept", headers={"Origin": "http://localhost"}
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["accepted"] == 1
    assert payload["confirmed"] == [{"group_index": 0, "winner": path, "kind": "solo"}]
    assert solo.finished is True
    assert solo.winner == path
    assert solo.review_status == "confirmed"


def test_accept_valid_ai_and_selected_only_group_without_writing_failed_solo(monkeypatch, tmp_path):
    winner, scored_other, excluded = [str(tmp_path / name) for name in
                                      ("winner.jpg", "scored.jpg", "excluded.jpg")]
    valid_score = {"total_score": 82, "stars": 3, "verdict": "pass",
                   "score_status": "scored", "review_required": False}
    valid_group = app_module.GroupState(
        images=[winner, scored_other, excluded],
        ai_picked=True,
        ai_suggested_winner=winner,
        ai_suggested_runner_up=scored_other,
        recommendation_status="recommended",
        ai_scores={
            winner: valid_score,
            scored_other: {**valid_score, "total_score": 63, "stars": 2},
        },
        ai_unscored_paths=[excluded],
    )
    failed_solo = _review_failed_solo_session(tmp_path).groups[0]
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=False, mode="rate", engine="tycoon",
        tycoon_ai=True, groups=[valid_group, failed_solo],
    )
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)
    monkeypatch.setattr(app_module, "apply_group",
                        lambda *args: pytest.fail("接受 AI 建议不得写入照片"))

    response = app_module.app.test_client().post(
        "/api/ai_review/accept", headers={"Origin": "http://localhost"}
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["accepted"] == 1
    assert len(payload["skipped"]) == 1
    snapshot = payload["review"]
    assert snapshot["ready"] is True
    assert snapshot["groups"][0]["review_status"] == "confirmed"
    assert snapshot["groups"][0]["applied"] is False
    assert snapshot["groups"][1]["finished"] is False
    assert valid_group.finished and valid_group.review_status == "confirmed"
    assert valid_group.winner == winner
    assert set(valid_group.losers) == {scored_other, excluded}
    assert valid_group.applied is False
    assert failed_solo.finished is False


def test_accept_rejects_a_different_task_before_saving(monkeypatch, tmp_path):
    session = _review_failed_solo_session(tmp_path)
    session.job_id = "active-job"
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "save_state",
                        lambda state: pytest.fail("任务不匹配时必须保持原状态"))
    response = app_module.app.test_client().post(
        "/api/ai_review/accept", json={"job_id": "other-job"},
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 409
    assert "任务已切换" in response.get_json()["error"]
    assert session.groups[0].finished is False


def test_accept_repeat_preserves_confirmed_decision_version(monkeypatch, tmp_path):
    path = str(tmp_path / "valid.jpg")
    group = app_module.GroupState(
        images=[path], ai_picked=True, ai_suggested_winner=path,
        ai_scores={path: {"total_score": 82, "stars": 3, "verdict": "pass",
                          "score_status": "scored", "review_required": False}},
    )
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=True, mode="rate", engine="tycoon", tycoon_ai=True,
        job_id="same-job", groups=[group],
    )
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)
    client = app_module.app.test_client()
    first = client.post("/api/ai_review/accept", json={"job_id": "same-job"},
                        headers={"Origin": "http://localhost"}).get_json()
    version, decided_at = group.version, group.decided_at
    second = client.post("/api/ai_review/accept", json={"job_id": "same-job"},
                         headers={"Origin": "http://localhost"}).get_json()
    assert first["accepted"] == 1
    assert second["accepted"] == 0
    assert second["review"]["groups"][0]["review_status"] == "confirmed"
    assert (group.version, group.decided_at) == (version, decided_at)
    assert group.applied is False


def test_failed_solo_manual_keep_only_saves_decision_until_apply(monkeypatch, tmp_path):
    session = _review_failed_solo_session(tmp_path)
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)
    monkeypatch.setattr(app_module, "apply_group",
                        lambda *args: pytest.fail("人工决定接口不得立即写入照片"))

    response = app_module.app.test_client().post(
        "/api/ai_review/solo_decision",
        json={"index": 0, "decision": "keep"},
        headers={"Origin": "http://localhost"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["decision"] == "keep"
    assert payload["requires_apply"] is True
    assert payload["applied"] is False
    group = session.groups[0]
    assert group.finished is True
    assert group.review_status == "confirmed"
    assert group.ai_picked is False
    assert group.winner == group.images[0]
    assert group.losers == []
    assert group.applied is False
    client = app_module.app.test_client()
    review = client.get("/api/ai_review").get_json()
    assert review["groups"][0]["can_apply"] is True

    def apply_after_explicit_request(target, *_args):
        target.applied = True
        return {"failed": [], "winner": {"path": target.winner, "rating": 4}}

    monkeypatch.setattr(app_module, "apply_group", apply_after_explicit_request)
    apply_response = client.post(
        "/api/ai_review/apply", headers={"Origin": "http://localhost"}
    )
    assert apply_response.status_code == 200
    assert apply_response.get_json()["applied_groups"] == 1
    assert group.applied is True


def test_failed_solo_manual_reject_only_saves_decision_until_apply(monkeypatch, tmp_path):
    session = _review_failed_solo_session(tmp_path)
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)
    monkeypatch.setattr(app_module, "apply_group",
                        lambda *args: pytest.fail("人工决定接口不得立即写入照片"))

    response = app_module.app.test_client().post(
        "/api/ai_review/solo_decision",
        json={"index": 0, "decision": "reject"},
        headers={"Origin": "http://localhost"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["decision"] == "reject"
    assert payload["requires_apply"] is True
    assert payload["applied"] is False
    group = session.groups[0]
    assert group.finished is True
    assert group.ai_picked is False
    assert group.winner is None
    assert group.losers == group.images
    assert group.applied is False
    review = app_module.app.test_client().get("/api/ai_review").get_json()
    assert review["score_review_pending"] == []
    assert review["groups"][0]["finished"] is True


def test_apply_group_rating_partial_companion_failure_is_not_reported_as_winner(monkeypatch, tmp_path):
    from pic_selecter import rater
    main, companion = str(tmp_path / "main.jpg"), str(tmp_path / "main.raw")
    calls = []
    def write(path, rating):
        calls.append((path, rating))
        return ("mock companion failure", None) if path == companion else (None, None)
    monkeypatch.setattr(rater, "write_rating", write)
    group = app_module.GroupState(images=[main], winner=main, finished=True,
                                  ai_picked=False, review_status="confirmed")
    session = app_module.SessionState(folder=str(tmp_path), dry_run=False, mode="rate",
                                      tycoon_ai=True, companions={main: [companion]})

    result = app_module._apply_group_rating(group, False, session)

    assert result["winner"] is None
    assert result["failed"] == [{"path": companion, "reason": "mock companion failure"}]
    assert group.applied is False
    assert group.move_log == [{"src": main, "dst": main, "kind": "rating",
                               "rating": 4, "prev_rating": None}]


def test_apply_group_rating_retry_skips_successful_companion_and_loser_is_zero(monkeypatch, tmp_path):
    from pic_selecter import rater
    winner, loser, companion = [str(tmp_path / name) for name in ("w.jpg", "l.jpg", "l.raw")]
    calls = []
    fail_companion = {True}
    def write(path, rating):
        calls.append((path, rating))
        if path == companion and fail_companion:
            fail_companion.clear()
            return "temporary failure", None
        return None, None
    monkeypatch.setattr(rater, "write_rating", write)
    group = app_module.GroupState(images=[winner, loser], winner=winner, losers=[loser],
                                  finished=True, ai_picked=True, review_status="confirmed",
                                  ai_ratings={winner: 3}, ai_scores={winner: {
                                      "total_score": 80, "stars": 3, "verdict": "pass",
                                      "score_status": "scored"}})
    session = app_module.SessionState(folder=str(tmp_path), dry_run=False, mode="rate",
                                      tycoon_ai=True, companions={loser: [companion]})

    first = app_module._apply_group_rating(group, False, session)
    assert first["winner"] == {"from": winner, "to": winner, "rating": 3}
    assert first["failed"] == [{"path": companion, "reason": "temporary failure"}]
    assert group.applied is False
    assert (loser, 0) in calls

    second = app_module._apply_group_rating(group, False, session)
    assert second["failed"] == []
    assert second["losers"] == [{"from": loser, "to": loser, "rating": 0}]
    assert calls.count((loser, 0)) == 1
    assert calls.count((companion, 0)) == 2
    assert group.applied is True


def test_failed_solo_manual_keep_can_write_after_explicit_decision(monkeypatch, tmp_path):
    from pic_selecter import rater
    path = str(tmp_path / "solo.jpg")
    writes = []
    monkeypatch.setattr(rater, "write_rating", lambda p, rating: (writes.append((p, rating)) or None, None))
    group = app_module.GroupState(images=[path], winner=path, finished=True,
                                  ai_picked=False, review_status="confirmed",
                                  decision_source="manual_solo_keep")
    session = app_module.SessionState(folder=str(tmp_path), dry_run=False, mode="rate",
                                      tycoon_ai=True)

    result = app_module.apply_group(group, str(tmp_path), False, "rate", session)

    assert result["failed"] == []
    assert result["winner"]["rating"] == 4
    assert writes == [(path, 4)]
    assert group.applied is True


# ===== A1.1 状态分离、迁移、确认与归档回归 =====


def test_a11_group_state_new_fields_exist():
    g = app_module.GroupState(images=["/a.jpg", "/b.jpg"])
    assert g.ai_suggested_winner is None
    assert g.ai_suggested_runner_up is None
    assert g.recommendation_status == ""
    assert g.ai_review_reasons == []
    assert g.review_status == "pending"
    assert g.decision_source == ""
    assert g.decided_at == ""
    assert g.version == 1
    assert g.review_resolutions == {}


def test_a11_migrate_tycoon_sets_pending(monkeypatch, tmp_path):
    old = {
        "schema": 6,
        "tycoon_ai": True,
        "groups": [
            {
                "images": ["/a.jpg", "/b.jpg"],
                "ai_picked": True,
                "finished": True,
                "applied": False,
                "ai_scores": {
                    "/a.jpg": {"total_score": 80, "stars": 3, "verdict": "pass", "score_status": "scored"}
                },
                "winner": "/a.jpg",
                "losers": ["/b.jpg"],
            }
        ],
    }
    migrated = app_module._migrate_state(dict(old))
    g = migrated["groups"][0]
    assert g["review_status"] == "pending"
    assert g["finished"] is False
    assert g["winner"] is None
    assert g["ai_suggested_winner"] == "/a.jpg"
    assert g["recommendation_status"] == "recommended"


def test_a11_migrate_fast_expert_keeps_confirmed(monkeypatch, tmp_path):
    old = {
        "schema": 6,
        "tycoon_ai": False,
        "groups": [
            {
                "images": ["/a.jpg", "/b.jpg"],
                "finished": True,
                "applied": False,
                "winner": "/a.jpg",
                "losers": ["/b.jpg"],
            }
        ],
    }
    migrated = app_module._migrate_state(dict(old))
    g = migrated["groups"][0]
    assert g["review_status"] == "confirmed"
    assert g["decision_source"] == "manual_arena"
    assert g["finished"] is True


def test_a11_tycoon_session_does_not_auto_winner(monkeypatch, tmp_path):
    infos = []
    ai_groups = [{
        "images": ["/a.jpg", "/b.jpg"],
        "best": "/a.jpg",
        "runner_up": "/b.jpg",
        "recommendation_status": "recommended",
        "pick_reason": "AI 推荐",
        "scores": {
            "/a.jpg": {"total_score": 80, "stars": 3, "verdict": "pass", "score_status": "scored", "rubric_version": "v6-a1.1"},
            "/b.jpg": {"total_score": 60, "stars": 2, "verdict": "pass", "score_status": "scored", "rubric_version": "v6-a1.1"},
        },
    }]
    monkeypatch.setattr(app_module, "save_state", lambda state: None)
    session = app_module.build_tycoon_ai_session(
        folder=str(tmp_path), dry_run=True, mode="copy", infos=infos,
        ai_groups=ai_groups, threshold_near=10, threshold_far=30,
        near_seconds=5, prescreen_strength="standard", llm_model="m",
    )
    g = session.groups[0]
    assert g.winner is None
    assert g.losers == []
    assert g.finished is False
    assert g.ai_suggested_winner == "/a.jpg"
    assert g.ai_suggested_runner_up == "/b.jpg"
    assert g.review_status == "pending"
    assert g.decision_source == ""


def test_a11_confirm_endpoint_saves_decision(monkeypatch, tmp_path):
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=True, mode="rate", engine="tycoon", tycoon_ai=True,
        groups=[
            app_module.GroupState(
                images=["/a.jpg", "/b.jpg"],
                ai_suggested_winner="/a.jpg",
                ai_suggested_runner_up="/b.jpg",
                recommendation_status="recommended",
                review_status="pending",
                finished=False,
                ai_scores={
                    "/a.jpg": {"total_score": 80, "stars": 3, "verdict": "pass", "score_status": "scored"},
                    "/b.jpg": {"total_score": 60, "stars": 2, "verdict": "pass", "score_status": "scored"},
                },
            )
        ],
    )
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda s: None)

    response = app_module.app.test_client().post(
        "/api/ai_review/confirm",
        json={"decisions": {0: {"winner": "/a.jpg"}}},
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 200
    g = session.groups[0]
    assert g.review_status == "confirmed"
    assert g.decision_source == "manual_confirm"
    assert g.version == 2
    assert g.winner == "/a.jpg"
    assert g.losers == ["/b.jpg"]
    assert "/a.jpg" in g.review_resolutions
    assert "保留" in g.review_resolutions["/a.jpg"]
    assert "淘汰" in g.review_resolutions["/b.jpg"]


def test_a11_apply_rejects_without_confirm(monkeypatch, tmp_path):
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=True, mode="rate", engine="tycoon", tycoon_ai=True,
        groups=[
            app_module.GroupState(
                images=["/a.jpg"],
                ai_picked=True,
                review_status="pending",
                finished=False,
            )
        ],
    )
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda s: None)

    response = app_module.app.test_client().post("/api/ai_review/apply",
                                                 headers={"Origin": "http://localhost"})
    assert response.status_code == 409
    assert response.get_json()["blocked"] is True
    problems = response.get_json()["problems"]
    assert problems and problems[0]["kind"] == "not_decided"


def test_a11_apply_waits_for_every_group_to_pass_review_precheck(monkeypatch, tmp_path):
    safe_path = str(tmp_path / "safe.jpg")
    risky_path = str(tmp_path / "risky.jpg")
    safe = app_module.GroupState(
        images=[safe_path], winner=safe_path, finished=True, ai_picked=True,
        review_status="confirmed", decision_source="manual_confirm",
        ai_scores={safe_path: {"total_score": 82, "stars": 3,
                               "verdict": "pass", "score_status": "scored"}},
    )
    risky = app_module.GroupState(
        images=[risky_path], winner=risky_path, finished=True, ai_picked=True,
        review_status="confirmed", decision_source="manual_confirm",
        ai_scores={risky_path: {"total_score": None, "stars": None,
                                "verdict": "review", "score_status": "needs_review",
                                "review_required": True}},
    )
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=False, mode="rate", engine="tycoon",
        tycoon_ai=True, groups=[safe, risky],
    )
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)
    applied_indexes = []

    def apply_group(group, *_args):
        applied_indexes.append(session.groups.index(group))
        group.applied = True
        return {"failed": [], "winner": {"path": group.winner}}

    monkeypatch.setattr(app_module, "apply_group", apply_group)

    response = app_module.app.test_client().post(
        "/api/ai_review/apply", headers={"Origin": "http://localhost"}
    )

    assert response.status_code == 409
    payload = response.get_json()
    assert applied_indexes == []
    assert payload["blocked"] is True
    assert payload["problems"][0]["group_index"] == 1
    assert payload["problems"][0]["kind"] == "unresolved_risk"
    assert safe.applied is False
    assert risky.applied is False


def test_a11_apply_rejects_when_all_confirmed_groups_are_risky(monkeypatch, tmp_path):
    path = str(tmp_path / "risky.jpg")
    risky = app_module.GroupState(
        images=[path], winner=path, finished=True, ai_picked=True,
        review_status="confirmed",
        ai_scores={path: {"total_score": None, "stars": None,
                          "verdict": "review", "score_status": "needs_review",
                          "review_required": True}},
    )
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=False, mode="rate", engine="tycoon",
        tycoon_ai=True, groups=[risky],
    )
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)
    monkeypatch.setattr(app_module, "apply_group",
                        lambda *_args: pytest.fail("风险组不能写入"))

    response = app_module.app.test_client().post(
        "/api/ai_review/apply", headers={"Origin": "http://localhost"}
    )

    assert response.status_code == 409
    assert response.get_json()["blocked"] is True
    assert risky.applied is False


def _redo_session(monkeypatch, tmp_path, applied=False, partial=False):
    group = app_module.GroupState(
        images=["/mock/a.jpg", "/mock/b.jpg"], winner="/mock/a.jpg",
        losers=["/mock/b.jpg"], finished=True, ai_picked=True,
        review_status="confirmed", applied=applied,
        ai_suggested_winner="/mock/a.jpg", version=3,
        ai_scores={"/mock/a.jpg": {"total_score": 80, "stars": 3,
                   "score_status": "scored", "verdict": "pass"}},
    )
    if partial:
        group.move_log = [{"src": "/mock/a.jpg", "dst": "/mock/winners/a.jpg"}]
    solo_path = "/mock/solo.jpg"
    solo_score = {"total_score": 80, "stars": 3, "score_status": "scored",
                  "verdict": "pass", "review_required": False}
    solo = app_module.GroupState(
        images=[solo_path], ai_picked=True,
        ai_scores={solo_path: solo_score}, ai_ratings={solo_path: 3},
    )
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=True, mode="rate", engine="tycoon",
        tycoon_ai=True, groups=[group, solo],
    )
    monkeypatch.setattr(app_module, "SESSION", session)
    monkeypatch.setattr(app_module, "JOB", None)
    monkeypatch.setattr(app_module, "save_state", lambda state: None)
    monkeypatch.setattr(app_module, "_decode_ok", lambda path: True)
    monkeypatch.setattr(app_module, "apply_group", lambda *args: pytest.fail("重选不能写照片"))
    return session


def test_rerate_endpoint_preserves_decisions_passes_session_settings_and_deduplicates(
        monkeypatch, tmp_path):
    session = _redo_session(monkeypatch, tmp_path)
    job_id = "job-rerate"
    session.job_id = job_id
    session.score_profile = "advanced"
    session.raw_relax = False
    session.genre_hint = "portrait"
    session.score_granularity = "grid_2x2"
    session.score_image_side = 384
    session.groups[0].finished = False
    session.groups[0].review_status = "pending"
    session.groups[0].ai_picked = True
    session.groups[0].ai_scores["/mock/a.jpg"] = {
        "total_score": None, "stars": None, "verdict": "review",
        "score_status": "needs_review", "review_required": True}
    session.groups[0].ai_scores["/mock/b.jpg"] = {
        "total_score": 72, "stars": 2, "verdict": "pass", "score_status": "scored", "primary": "portrait"}
    session.groups[1].ai_picked = False
    session.groups[1].ai_scores["/mock/solo.jpg"] = {
        "total_score": None, "stars": None, "verdict": "review",
        "score_status": "needs_review", "review_required": True}
    job = app_module.JobState(folder=str(tmp_path), dry_run=True, job_id=job_id,
                              llm_model="model-original", status="done(ai-review)")
    monkeypatch.setitem(app_module.JOBS, job_id, job)
    monkeypatch.setitem(app_module.SESSIONS, job_id, session)
    from types import SimpleNamespace
    monkeypatch.setitem(app_module.INFOS_BY_JOB, job_id, [
        SimpleNamespace(path="/mock/a.jpg"), SimpleNamespace(path="/mock/b.jpg")])
    saved = []
    monkeypatch.setattr(app_module, "save_state", lambda state: saved.append(state))
    observed = {}
    completed = app_module.threading.Event()
    release = app_module.threading.Event()
    def rerate(infos, paths, model, **kwargs):
        observed.update(paths=paths[:], model=model, kwargs=kwargs)
        callback = kwargs["progress_cb"]
        callback(1, 1, paths[0], {"total_score": 80, "stars": 3,
                                  "verdict": "pass", "score_status": "scored"})
        completed.set()
        release.wait(5)
        return {paths[0]: {"stars": 3}}
    monkeypatch.setattr("pic_selecter.tycoon_pipeline.rerate_paths", rerate)
    client = app_module.app.test_client()
    response = client.post("/api/ai_review/rerate", json={"job_id": job_id},
                           headers={"Origin": "http://localhost"})
    assert response.status_code == 202
    duplicate = client.post("/api/ai_review/rerate", json={"job_id": job_id},
                            headers={"Origin": "http://localhost"})
    assert duplicate.get_json()["duplicate"] is True
    assert completed.wait(5)
    release.set()
    for _ in range(50):
        if job.review_rerate.get("status") == "done":
            break
        app_module.time.sleep(0.01)
    assert observed["paths"] == ["/mock/a.jpg"]
    assert observed["model"] == "model-original"
    assert observed["kwargs"]["strength"] == "advanced"
    assert observed["kwargs"]["raw_relax"] is False
    assert observed["kwargs"]["genre_hint"] == "portrait"
    assert observed["kwargs"]["score_granularity"] == "grid_2x2"
    assert observed["kwargs"]["score_image_side"] == 384
    assert saved == [session]
    assert session.groups[0].ai_ratings["/mock/a.jpg"] == 3
    assert session.groups[1].ai_picked is False
    status = client.get(f"/api/ai_review/rerate?job_id={job_id}").get_json()["task"]
    assert status["status"] == "done" and status["done"] == 1


def test_review_redo_confirmed_unapplied_multi(monkeypatch, tmp_path):
    session = _redo_session(monkeypatch, tmp_path)
    session.ai_reviewed = True
    client = app_module.app.test_client()
    response = client.post("/api/ai_review/enter_arena", json={"indexes": [0, 0, 1]},
                           headers={"Origin": "http://localhost"})
    assert response.status_code == 200
    assert response.get_json()["redo"] == 1
    assert response.get_json()["manual_pending"] == 1
    assert session.ai_reviewed is False
    group, solo = session.groups
    assert not group.finished and not group.applied and not group.ai_picked
    assert group.review_status == "pending" and group.left == "/mock/a.jpg"
    assert group.right == "/mock/b.jpg" and group.ai_scores["/mock/a.jpg"]["stars"] == 3
    assert not solo.finished and solo.ai_picked
    payload = client.get("/api/ai_review").get_json()
    assert payload["groups"][0]["applied"] is False
    assert payload["groups"][0]["can_redo"] is False  # 已在擂台，继续原进度，不重复重选。


@pytest.mark.parametrize("endpoint", ["enter_arena", "override"])
@pytest.mark.parametrize("applied,partial", [(True, False), (False, True)])
def test_review_redo_rejects_written_groups(monkeypatch, tmp_path, endpoint, applied, partial):
    import copy
    session = _redo_session(monkeypatch, tmp_path, applied, partial)
    before = copy.deepcopy(session.groups)
    response = app_module.app.test_client().post(
        f"/api/ai_review/{endpoint}", json={"indexes": [0], "index": 0},
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 409
    assert session.groups == before


@pytest.mark.parametrize("endpoint", ["enter_arena", "override"])
def test_review_redo_rejects_solo(monkeypatch, tmp_path, endpoint):
    session = _redo_session(monkeypatch, tmp_path)
    response = app_module.app.test_client().post(
        f"/api/ai_review/{endpoint}", json={"indexes": [1], "index": 1},
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 409
    assert not session.groups[1].finished and session.groups[1].ai_picked


def test_review_redo_precheck_restores_all_groups(monkeypatch, tmp_path):
    import copy
    session = _redo_session(monkeypatch, tmp_path)
    session.groups[1].winner = session.groups[1].images[0]
    solo_path = session.groups[1].images[0]
    session.groups[1].ai_scores[solo_path] = {
        "total_score": None, "stars": None, "verdict": "review",
        "score_status": "needs_review", "review_required": True,
    }
    session.groups[1].ai_ratings.pop(solo_path, None)
    before = copy.deepcopy(session.groups)
    response = app_module.app.test_client().post(
        "/api/ai_review/enter_arena", json={"indexes": [0]},
        headers={"Origin": "http://localhost"},
    )
    # 无关的失败独照不应阻断当前选中的重复组。
    assert response.status_code == 200
    assert response.get_json()["redo"] == 1
    assert session.groups[0].ai_picked is False
    assert session.groups[1] == before[1]


def test_review_redo_selected_group_with_score_risk_enters_manual_arena(monkeypatch, tmp_path):
    session = _redo_session(monkeypatch, tmp_path)
    group_path = session.groups[0].images[0]
    score = {
        "total_score": None, "stars": None, "verdict": "review",
        "score_status": "needs_review", "review_required": True,
    }
    session.groups[0].ai_scores[group_path] = score
    monkeypatch.setattr(app_module, "save_state", lambda state: None)
    response = app_module.app.test_client().post(
        "/api/ai_review/enter_arena", json={"indexes": [0]},
        headers={"Origin": "http://localhost"},
    )
    assert response.status_code == 200
    assert response.get_json()["redo"] == 1
    assert session.groups[0].ai_picked is False
    assert session.groups[0].ai_scores[group_path] == score


@pytest.mark.parametrize("endpoint,choice", [
    ("choose", "left"), ("choose", "right"), ("choose", "both"),
    ("choose", "neither"), ("kick", "left"), ("kick", "right"),
])
def test_ai_review_mixed_flow_covers_every_photo_only_after_explicit_apply(
        monkeypatch, tmp_path, endpoint, choice):
    from pic_selecter import rater
    real_apply = app_module.apply_group
    session = _redo_session(monkeypatch, tmp_path)
    session.dry_run = False
    session.groups[0].finished = False
    session.groups[0].review_status = "pending"
    session.groups.append(_review_failed_solo_session(tmp_path).groups[0])
    monkeypatch.setattr(app_module, "apply_group", real_apply)
    writes = []
    monkeypatch.setattr(rater, "write_rating",
                        lambda path, rating: (writes.append((path, rating)) or (None, None)))
    client = app_module.app.test_client()
    headers = {"Origin": "http://localhost"}

    accepted = client.post("/api/ai_review/accept", headers=headers)
    assert accepted.get_json()["accepted"] == 1
    assert client.post("/api/ai_review/enter_arena", json={"indexes": [0]},
                       headers=headers).status_code == 200
    assert client.post("/api/ai_review/solo_decision", json={"index": 2, "decision": "keep"},
                       headers=headers).status_code == 200
    assert client.post("/api/ai_review/apply", headers=headers).status_code == 409
    body = {"loser" if endpoint == "choose" else "side": choice}
    assert client.post(f"/api/{endpoint}", json=body, headers=headers).status_code == 200
    group = session.groups[0]
    assert group.finished and group.review_status == "confirmed"
    assert group.decision_source == "manual_arena"
    assert set(group.review_resolutions) == set(group.images)
    assert writes == []
    review = client.get("/api/ai_review").get_json()
    assert all(g["can_apply"] for g in review["groups"])
    result = client.post("/api/ai_review/apply", headers=headers)
    assert result.status_code == 200 and result.get_json()["all_applied"]
    assert {path for path, _ in writes} == {p for g in session.groups for p in g.images}
    assert len(writes) == 4
    assert session.ai_reviewed


def test_regular_arena_still_applies_when_a_group_finishes(monkeypatch, tmp_path):
    from pic_selecter import rater
    real_apply = app_module.apply_group
    session = _redo_session(monkeypatch, tmp_path)
    session.tycoon_ai = False
    session.dry_run = False
    app_module.reset_group_for_manual(session.groups[0])
    monkeypatch.setattr(app_module, "apply_group", real_apply)
    writes = []
    monkeypatch.setattr(rater, "write_rating",
                        lambda path, rating: (writes.append((path, rating)) or (None, None)))
    response = app_module.app.test_client().post(
        "/api/choose", json={"loser": "left"}, headers={"Origin": "http://localhost"})
    assert response.status_code == 200
    assert session.groups[0].applied
    assert len(writes) == 2


@pytest.fixture(autouse=True)
def _retain_archive_test_artifacts(request, monkeypatch, tmp_path_factory):
    if not request.node.name.startswith("test_archive_"):
        return
    # 保留隔离测试产物，避免运行环境的回收站和批量删除限制干扰断言。
    base = tmp_path_factory.getbasetemp().absolute()
    retained = base.parent / (base.name + "-retained")
    if not retained.exists():
        retained.mkdir(parents=True)
    counter = 0

    def retain(path):
        nonlocal counter
        path = Path(path).absolute()
        assert path.is_relative_to(base)
        counter += 1
        destination = retained / f"{request.node.name[:100]}-{counter}-{path.name}"
        os.rename(path, destination)

    def retained_unlink(path, missing_ok=False):
        if missing_ok and not os.path.lexists(path):
            return
        retain(path)

    def retained_rmtree(path, *args, **kwargs):
        retain(path)

    def archive_tmp_path(basename, numbered=True):
        return Path(tempfile.mkdtemp(prefix="archive-case-", dir=base))

    monkeypatch.setattr(Path, "unlink", retained_unlink)
    monkeypatch.setattr(app_module.shutil, "rmtree", retained_rmtree)
    monkeypatch.setattr(tmp_path_factory, "mktemp", archive_tmp_path)


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("fallback", [False, True])
def test_archive_preserves_relative_directories_and_reopens(monkeypatch, tmp_path, mode, fallback):
    root = tmp_path / "输入"
    root.mkdir()
    output = tmp_path / "工作目录" if fallback else root
    monkeypatch.setitem(app_module._WORK_DIR_CACHE, str(root), output)
    relatives = [
        "2026-10-17/人像/A.JPG", "2026-10-16/人像/A.JPG",
        "2026-10-17/风景/A.JPG", "2026-10-16/风景/A.JPG", "B.JPG",
    ]
    paths = [root / relative for relative in relatives]
    contents = {}
    companions = {}
    for index, path in enumerate(paths):
        path.parent.mkdir(parents=True, exist_ok=True)
        companion = path.with_suffix(".RAF")
        for file in (path, companion):
            contents[file] = f"合成文件 {index} {file.suffix}".encode()
            file.write_bytes(contents[file])
        companions[str(path)] = [str(companion)]
    originals = [str(path) for path in paths]
    group = app_module.GroupState(
        images=originals[:], winner=originals[0], extra_winners=[originals[1]],
        losers=originals[2:], finished=True, review_status="confirmed",
    )
    session = app_module.SessionState(
        folder=str(root), dry_run=False, mode=mode, groups=[group],
        companions=companions.copy(), meta={path: {"index": i} for i, path in enumerate(originals)},
    )

    result = app_module.apply_group(group, str(root), False, mode, session)

    assert result["failed"] == [] and group.applied
    assert len(group.move_log) == 2 * len(paths)
    expected_mains = []
    for index, path in enumerate(paths):
        bucket = "winners" if index < 2 else "losers"
        target = output / bucket / path.relative_to(root)
        expected_mains.append(str(target))
        for source in (path, path.with_suffix(".RAF")):
            destination = target.with_suffix(source.suffix)
            assert destination.read_bytes() == contents[source]
            assert source.exists() == (mode == "copy")
            entry = next(entry for entry in group.move_log if entry["src"] == str(source))
            assert entry["dst"] == str(destination)
        key = str(target) if mode == "move" else str(path)
        assert session.companions[key] == [str(target.with_suffix(".RAF")) if mode == "move"
                                           else str(path.with_suffix(".RAF"))]
    assert result["winner"]["to"] == expected_mains[0]
    assert [item["to"] for item in result["extra_winners"]] == expected_mains[1:2]
    assert [item["to"] for item in result["losers"]] == expected_mains[2:]
    archived_paths = [entry["dst"] for entry in group.move_log]
    assert app_module.apply_group(group, str(root), False, mode, session) == {"skipped": True}

    reopened = app_module.reopen_group(group, str(root), mode, session)

    assert reopened == {"failed": []}
    assert all(path.read_bytes() == content for path, content in contents.items())
    assert all(not Path(path).exists() for path in archived_paths)
    assert session.companions == companions
    assert group.images == originals and group.left == originals[0]
    assert group.right == originals[1] and group.pending == originals[2:]
    assert not group.applied and not group.finished and group.move_log == []


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("occupied,expected", [
    (["A.JPG"], "A_1"),
    (["A.RAF"], "A_1"),
    (["A.RAF", "A_1.JPG", "A_2.RAF"], "A_3"),
    (["broken:A.RAF"], "A_1"),
])
def test_archive_reserves_common_stem_without_overwriting(monkeypatch, tmp_path, mode, occupied, expected):
    relative = Path("日期/人像/A.JPG")
    source = tmp_path / relative
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic jpg")
    companion = source.with_suffix(".RAF")
    companion.write_bytes(b"synthetic raw")
    destination = tmp_path / "winners" / relative.parent
    destination.mkdir(parents=True)
    for name in occupied:
        if name.startswith("broken:"):
            (destination / name.split(":", 1)[1]).symlink_to(destination / "missing")
        else:
            (destination / name).write_bytes(b"existing")
    monkeypatch.setitem(app_module._WORK_DIR_CACHE, str(tmp_path), tmp_path)
    group = app_module.GroupState(images=[str(source)], winner=str(source), finished=True)
    session = app_module.SessionState(folder=str(tmp_path), dry_run=False, mode=mode,
                                      companions={str(source): [str(companion)]})

    result = app_module.apply_group(group, str(tmp_path), False, mode, session)

    assert result["failed"] == [] and group.applied
    assert result["winner"]["to"] == str(destination / f"{expected}.JPG")
    assert (destination / f"{expected}.JPG").read_bytes() == b"synthetic jpg"
    assert (destination / f"{expected}.RAF").read_bytes() == b"synthetic raw"
    for name in occupied:
        if name.startswith("broken:"):
            assert (destination / name.split(":", 1)[1]).is_symlink()
        else:
            assert (destination / name).read_bytes() == b"existing"


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_archive_dry_run_preserves_tree(monkeypatch, tmp_path, mode):
    source = tmp_path / "日期/人像/A.JPG"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic")
    companion = source.with_suffix(".RAF")
    companion.write_bytes(b"synthetic raw")
    monkeypatch.setitem(app_module._WORK_DIR_CACHE, str(tmp_path), tmp_path)
    group = app_module.GroupState(images=[str(source)], winner=str(source), finished=True)
    session = app_module.SessionState(folder=str(tmp_path), dry_run=True, mode=mode,
                                      companions={str(source): [str(companion)]})
    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))

    result = app_module.apply_group(group, str(tmp_path), True, mode, session)

    assert result["winner"]["to"] == str(tmp_path / "winners/日期/人像/A.JPG")
    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*")) == before
    assert source.read_bytes() == b"synthetic" and companion.read_bytes() == b"synthetic raw"
    assert not group.applied and group.move_log == []


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("collision", ["file", "symlink"])
def test_archive_transfer_never_overwrites_existing_target(tmp_path, mode, collision):
    source = tmp_path / "source.JPG"
    source.write_bytes(b"synthetic source")
    destination = tmp_path / "target.JPG"
    if collision == "file":
        destination.write_bytes(b"existing")
    else:
        destination.symlink_to(tmp_path / "missing.JPG")

    ok, error = app_module._do_transfer(str(source), destination, mode)

    assert not ok and error
    assert source.read_bytes() == b"synthetic source"
    if collision == "file":
        assert destination.read_bytes() == b"existing"
    else:
        assert destination.is_symlink()


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_archive_transfer_failure_removes_only_reserved_target(tmp_path, mode):
    destination = tmp_path / "日期/人像/missing.JPG"

    ok, error = app_module._do_transfer(str(tmp_path / "missing.JPG"), destination, mode)

    assert not ok and error
    assert not destination.exists()


@pytest.mark.parametrize("layout", ["flat", "nested"])
@pytest.mark.parametrize("collision", [None, "JPG", "RAF"])
def test_archive_reopen_old_log_preserves_parent_and_pair(tmp_path, layout, collision):
    source = tmp_path / "日期/人像/A.JPG"
    companion = source.with_suffix(".RAF")
    destination = tmp_path / "winners" / (Path("A.JPG") if layout == "flat" else Path("日期/人像/A.JPG"))
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"archived jpg")
    destination.with_suffix(".RAF").write_bytes(b"archived raw")
    if collision:
        source.parent.mkdir(parents=True, exist_ok=True)
        source.with_suffix(f".{collision}").write_bytes(b"existing")
    group = app_module.GroupState(
        images=[str(source)], winner=str(destination), finished=True, applied=True,
        move_log=[
            {"src": str(source), "dst": str(destination), "kind": "winner"},
            {"src": str(companion), "dst": str(destination.with_suffix(".RAF")), "kind": "winner_companion"},
        ],
    )
    session = app_module.SessionState(
        folder=str(tmp_path), dry_run=False, mode="move",
        companions={str(destination): [str(destination.with_suffix(".RAF"))]},
        meta={str(destination): {"index": 0}},
    )

    result = app_module.reopen_group(group, str(tmp_path), "move", session)

    restored = source.with_name("A_1.JPG") if collision else source
    assert result == {"failed": []}
    assert restored.read_bytes() == b"archived jpg"
    assert restored.with_suffix(".RAF").read_bytes() == b"archived raw"
    assert group.images == [str(restored)] and group.left == str(restored)
    assert session.companions == {str(restored): [str(restored.with_suffix(".RAF"))]}
    assert session.meta[str(restored)] == {"index": 0}
    if collision:
        assert source.with_suffix(f".{collision}").read_bytes() == b"existing"


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_archive_reopen_legacy_log_without_source(tmp_path, mode):
    source = tmp_path / "A.JPG"
    if mode == "copy":
        source.write_bytes(b"synthetic")
    destination = tmp_path / "winners/A.JPG"
    destination.parent.mkdir()
    destination.write_bytes(b"synthetic")
    group = app_module.GroupState(
        images=[str(source)], winner=str(destination), finished=True, applied=True,
        move_log=[{"dst": str(destination), "kind": "winner"}],
    )
    session = app_module.SessionState(folder=str(tmp_path), dry_run=False, mode=mode)

    assert app_module.reopen_group(group, str(tmp_path), mode, session) == {"failed": []}
    assert source.read_bytes() == b"synthetic" and not destination.exists()


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("with_log", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_archive_wipe_restores_nested_and_flat_files(monkeypatch, tmp_path, mode, with_log, fallback):
    root = tmp_path / "输入"
    root.mkdir()
    output = tmp_path / "工作目录" if fallback else root
    if not output.exists():
        output.mkdir()
    monkeypatch.setitem(app_module._WORK_DIR_CACHE, str(root), output)
    logs = []
    originals = {}
    for relative in ("日期/人像/A.JPG", "日期/风景/A.JPG", "B.JPG"):
        for bucket in ("winners", "losers"):
            source = root / bucket.replace("winners", "保留").replace("losers", "淘汰") / relative
            archived_relative = Path(relative)
            if with_log:
                archived_relative = archived_relative.with_name(archived_relative.stem + "_1" + archived_relative.suffix)
            destination = output / bucket / archived_relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            content = f"合成归档 {relative} {bucket}".encode()
            destination.write_bytes(content)
            expected_source = source if with_log else root / archived_relative
            # 无日志时两个归档桶会恢复到同一路径，第二个应加后缀。
            if not with_log and expected_source in originals:
                expected_source = expected_source.with_name(expected_source.stem + "_1" + expected_source.suffix)
            originals[expected_source] = content
            if mode == "copy":
                expected_source.parent.mkdir(parents=True, exist_ok=True)
                expected_source.write_bytes(content)
            logs.append({"src": str(source), "dst": str(destination), "kind": "winner" if bucket == "winners" else "loser"})
    state = app_module.state_path(str(root))
    state.write_text(json.dumps({"mode": mode, "groups": [{"move_log": logs if with_log else []}]}))

    app_module._wipe_caches(str(root))

    assert all(source.read_bytes() == content for source, content in originals.items())
    assert not (output / "winners").exists() and not (output / "losers").exists()
    assert not state.exists()


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_archive_reports_actual_target_after_preview_collision(monkeypatch, tmp_path, mode):
    source = tmp_path / "日期/人像/A.JPG"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic")
    monkeypatch.setitem(app_module._WORK_DIR_CACHE, str(tmp_path), tmp_path)
    group = app_module.GroupState(images=[str(source)], winner=str(source), finished=True)
    transfer = app_module._transfer_main_with_companions

    def transfer_after_collision(src, target_dir, transfer_mode, companions):
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "A.JPG").write_bytes(b"another archive")
        return transfer(src, target_dir, transfer_mode, companions)

    monkeypatch.setattr(app_module, "_transfer_main_with_companions", transfer_after_collision)

    result = app_module.apply_group(group, str(tmp_path), False, mode)

    expected = tmp_path / "winners/日期/人像/A_1.JPG"
    assert result["failed"] == []
    assert result["winner"]["to"] == str(expected)
    assert group.move_log[0]["dst"] == str(expected)
    assert expected.read_bytes() == b"synthetic"
    assert expected.with_name("A.JPG").read_bytes() == b"another archive"


@pytest.mark.parametrize("relative", ["A.JPG", "日期/人像/A.JPG", "日期/../人像/A.JPG"])
def test_archive_relative_target_normalizes_input_root(tmp_path, relative):
    source = tmp_path / relative
    destination = app_module._archive_target_dir(str(tmp_path), str(source), tmp_path / "winners")

    assert destination == tmp_path / "winners" / Path(os.path.normpath(relative)).parent


def test_archive_target_outside_root_keeps_legacy_flat_layout(tmp_path):
    root = tmp_path / "输入"
    source = tmp_path / "输入同名前缀/日期/A.JPG"

    assert app_module._archive_target_dir(str(root), str(source), root / "winners") == root / "winners"


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("prefer_preview", [False, True])
def test_archive_recursive_scan_pairing_round_trip(monkeypatch, tmp_path, mode, prefer_preview):
    from pic_selecter import archive_paths
    monkeypatch.setattr(archive_paths, 'data_root', lambda: tmp_path / '.task-data')
    monkeypatch.setattr(app_module.grouper, '_same_photo_preview', lambda *args: True)
    source_dir = tmp_path / "日期/人像"
    source_dir.mkdir(parents=True)
    (source_dir / "A.JPG").write_bytes(b"synthetic jpg")
    (source_dir / "A.RAF").write_bytes(b"synthetic raw")
    pairs = app_module.grouper.scan_folder(str(tmp_path), prefer_preview=prefer_preview)
    assert len(pairs) == 1
    primary, companions = pairs[0]
    group = app_module.GroupState(images=[primary], winner=primary, finished=True)
    session = app_module.SessionState(folder=str(tmp_path), dry_run=False, mode=mode,
                                      job_id='recursive', archive_owner='recursive',
                                      archive_parent=str(tmp_path), archive_layout='task_root_v2',
                                      companions={primary: companions[:]}, groups=[group])
    session.archive_root = archive_paths.create(str(tmp_path), tmp_path, session.archive_owner)
    archive = Path(session.archive_root)
    monkeypatch.setitem(app_module._WORK_DIR_CACHE, str(tmp_path), tmp_path)

    result = app_module.apply_group(group, str(tmp_path), False, mode, session)

    assert result["failed"] == []
    assert (archive / "winners/日期/人像/A.JPG").read_bytes() == b"synthetic jpg"
    assert (archive / "winners/日期/人像/A.RAF").read_bytes() == b"synthetic raw"
    assert app_module.grouper.scan_folder(str(tmp_path), prefer_preview=prefer_preview) == (
        pairs if mode == "copy" else []
    )
    assert app_module.reopen_group(group, str(tmp_path), mode, session) == {"failed": []}
    assert app_module.grouper.scan_folder(str(tmp_path), prefer_preview=prefer_preview) == pairs


@pytest.mark.parametrize("state_content", [None, "invalid json", "[]"])
def test_archive_wipe_without_valid_state_restores_nested_files(monkeypatch, tmp_path, state_content):
    destination = tmp_path / "winners/日期/人像/A.JPG"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"synthetic archived")
    monkeypatch.setitem(app_module._WORK_DIR_CACHE, str(tmp_path), tmp_path)
    if state_content is not None:
        app_module.state_path(str(tmp_path)).write_text(state_content)

    app_module._wipe_caches(str(tmp_path))

    assert (tmp_path / "日期/人像/A.JPG").read_bytes() == b"synthetic archived"
    assert not (tmp_path / "winners").exists()


def test_archive_wipe_failure_keeps_file_and_state(monkeypatch, tmp_path):
    destination = tmp_path / "winners/日期/人像/A.JPG"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"synthetic archived")
    monkeypatch.setitem(app_module._WORK_DIR_CACHE, str(tmp_path), tmp_path)
    state = app_module.state_path(str(tmp_path))
    state.write_text(json.dumps({"mode": "move"}))
    monkeypatch.setattr(app_module, "_do_transfer", lambda *args: (False, "模拟失败"))

    with pytest.raises(OSError, match="已保留"):
        app_module._wipe_caches(str(tmp_path))

    assert destination.read_bytes() == b"synthetic archived" and state.exists()
