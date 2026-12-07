import copy
from dataclasses import asdict
from pathlib import Path

import pytest
from PIL import Image

import app
from pic_selecter import rating_decisions_v2 as ratings
from test_rating_preferences import score


@pytest.fixture
def task(tmp_path, monkeypatch):
    folder = tmp_path / "photos"
    folder.mkdir()
    paths = []
    for n in range(2):
        p = folder / f"{n}.jpg"
        Image.new("RGB", (50, 40), "red").save(p)
        paths.append(str(p))
    ratings.write_rating(paths[0], 5)
    group = app.GroupState(images=paths, ai_scores={p:score(0) for p in paths})
    state = app.SessionState(folder=str(folder), mode="rate", dry_run=False, tycoon_ai=True,
        job_id="protection", selection_config={"rating_policy":"preserve_manual"}, groups=[group])
    monkeypatch.setattr(ratings, "DATA", tmp_path / "data")
    monkeypatch.setattr(app, "SESSION", state)
    monkeypatch.setattr(app, "save_state", lambda state: None)
    return state, group, paths


def test_protection_is_persisted_without_accepting_or_writing(task):
    st, g, paths = task
    before = [Path(p).read_bytes() for p in paths]
    assert ratings.view(g, paths[0], st)["original_stars_known"] is False
    assert not g.rating_decisions
    g.ai_scores[paths[0]]["original_ratings"] = {paths[0]: 5}
    g.ai_scores[paths[1]]["original_ratings"] = {paths[1]: None}
    assert ratings.view(g, paths[0], st)["preserve_original"]
    assert not ratings.view(g, paths[1], st)["preserve_original"]
    ratings.set_protection(st, ratings.photo_id(paths[0]), False)
    restored = app._group_from_dict(asdict(g))
    assert not ratings.view(restored, paths[0], st)["preserve_original"]
    assert not ratings.view(restored, paths[0], st)["score_accepted"]
    assert [Path(p).read_bytes() for p in paths] == before
    ratings.accept(st, "preserve_manual", [])
    assert g.rating_decisions[paths[0]]["effective_stars"] == 3


def test_accept_all_respects_override_even_with_global_overwrite(task):
    st, g, paths = task
    ratings.set_protection(st, ratings.photo_id(paths[0]), True)
    ratings.accept(st, "use_ai", [])
    assert g.rating_decisions[paths[0]]["effective_stars"] == 5
    assert g.rating_decisions[paths[1]]["effective_stars"] == 3
    ratings.set_protection(st, ratings.photo_id(paths[0]), False)
    assert g.rating_decisions[paths[0]]["effective_stars"] == 3
    assert ratings.view(g, paths[0], st)["score_accepted"]
    ratings.set_protection(st, ratings.photo_id(paths[0]), True)
    assert g.rating_decisions[paths[0]]["effective_stars"] == 5
    versions = {ratings.photo_id(p):d["version"] for p,d in g.rating_decisions.items()}
    assert not ratings.write(st, lambda s:None, versions)["failed"]
    assert [ratings.read_rating(p) for p in paths] == [5,3]
    with pytest.raises(ValueError, match="先撤销"):
        ratings.set_protection(st, ratings.photo_id(paths[0]), False)


def test_paired_files_keep_each_original_including_unrated(task):
    st, g, paths = task
    pair = Path(paths[0]).with_suffix(".HIF")
    pair.write_bytes(b"hif-test")
    st.companions[paths[0]] = [str(pair)]
    ratings.set_protection(st, ratings.photo_id(paths[0]), True)
    ratings.accept(st, "use_ai", [])
    d = g.rating_decisions[paths[0]]
    assert d["original_ratings"] == {paths[0]:5, str(pair):None}
    assert not ratings.write(st, lambda s:None, {ratings.photo_id(paths[0]):d["version"]})["failed"]
    assert ratings.read_rating(pair) is None
    assert not pair.with_suffix(".xmp").exists()
    assert ratings.read_rating(paths[0]) == 5


def test_explicit_protection_blocks_group_arena_and_clears_backup(task):
    st, g, paths = task
    pid = ratings.photo_id(paths[0])
    before = [Path(path).read_bytes() for path in paths]
    g.ai_picked = True
    assert ratings.accept(st, "selected_backup", [pid])["accepted"] == [pid]
    ratings.set_protection(st, pid, True)
    assert not ratings.view(g, paths[0], st)["is_backup"]
    assert not ratings.accept(st, "selected_backup", [pid])["accepted"]
    client = app.app.test_client()
    headers = {"Origin": "http://localhost"}
    route = "/api/ai_review/enter_arena"
    preview = client.post(route, json={"scope": "all", "preview": True}, headers=headers)
    assert preview.json["skipped"] == {"组内有照片明确保留原星级": 1}
    assert client.post(route, json={"indexes": [0]}, headers=headers).status_code == 409
    assert [Path(path).read_bytes() for path in paths] == before
    ratings.set_protection(st, pid, False)
    assert client.post(route, json={"indexes": [0]}, headers=headers).json["redo"] == 1
    with pytest.raises(ValueError, match="正在擂台"):
        ratings.set_protection(st, pid, True)


def test_protected_pending_solo_requires_unprotect_before_manual_decision(task):
    st, g, paths = task
    g.images = paths[:1]
    g.ai_scores.clear()
    pid = ratings.photo_id(paths[0])
    ratings.set_protection(st, pid, True)
    client = app.app.test_client()
    args = ("/api/ai_review/solo_decision",)
    options = {"json": {"index": 0, "decision": "reject"}, "headers": {"Origin": "http://localhost"}}
    assert client.post(*args, **options).status_code == 409
    assert not g.finished and ratings.read_rating(paths[0]) == 5
    ratings.set_protection(st, pid, False)
    assert client.post(*args, **options).status_code == 200


def test_protection_after_arena_preserves_stars_and_keeps_the_archive_rank(task):
    st, g, paths = task
    pid = ratings.photo_id(paths[0])
    g.finished = True
    g.review_status = "confirmed"
    g.decision_source = "manual_arena"
    g.winner, g.losers = paths[0], paths[1:]
    ratings.accept(st, "preserve_manual", [])
    ratings.set_protection(st, pid, True)
    result = ratings.view(g, paths[0], st)
    assert result["preserve_original"] and result["effective_stars"] == 5
    assert ratings.archive_level(g, paths[0]) == 3
    assert not ratings.write(st, lambda _: None, {pid: result["rating_decision"]["version"]})["failed"]
    assert ratings.read_rating(paths[0]) == 5


def test_per_photo_accept_write_and_undo_drive_the_same_task_progress(task, monkeypatch):
    st, g, paths = task
    st.selection_config["archive_layout"] = "levels_0123"
    job = app.JobState(folder=st.folder, mode="rate", dry_run=False, engine="tycoon", status="done")
    assert ratings.progress(st, g) == {"confirmed": False, "complete": False}
    ratings.accept(st, "preserve_manual", [])
    app._sync_session_phase(job, st)
    assert job.session_phase == "write"
    versions = {ratings.photo_id(p): d["version"] for p, d in g.rating_decisions.items()}
    assert not ratings.write(st, lambda s: None, versions)["failed"]
    app._sync_session_phase(job, st)
    assert job.session_phase == "complete"
    status = app.app.test_client().get("/api/status").json
    assert status["unfinished_groups"] == 0 and status["applied_groups"] == 1
    assert not ratings.undo(st, lambda s: None)["failed"]
    app._sync_session_phase(job, st)
    assert job.session_phase == "write"
    assert ratings.progress(st, g) == {"confirmed": True, "complete": False}


def test_reopen_invalidates_acceptance_but_keeps_original_protection(task):
    st, g, paths = task
    st.pipeline_version = "local-recommend-v1"
    st.selection_config["archive_layout"] = "levels_0123"
    ratings.set_protection(st, ratings.photo_id(paths[0]), True)
    ratings.accept(st, "use_ai", [])
    g.finished = True
    g.ai_picked = True
    assert ratings.progress(st, g)["confirmed"]
    assert not app.reopen_group(g, st.folder, st.mode, st)["failed"]
    assert not ratings.progress(st, g)["confirmed"]
    assert ratings.view(g, paths[0], st)["preserve_original"]
    assert g.rating_decisions[paths[0]]["original_ratings"][paths[0]] == 5
    assert not st.ai_reviewed and g.review_status == "pending"
    assert not g.ai_picked
    assert app.app.test_client().get("/api/group").json["done"] is False


def test_local_finished_singles_are_written_without_deep_review_flag(task):
    st, g, paths = task
    st.tycoon_ai = False
    st.pipeline_version = ""
    g.finished = True
    g.winner, g.losers = paths[0], [paths[1]]
    assert not app.apply_pending_groups(st)[0]["failed"]
    assert g.applied
    assert [ratings.read_rating(p) for p in paths] == [4, 0]


def test_deep_finished_singles_still_require_confirmation(task):
    st, g, paths = task
    g.finished = True
    g.winner = paths[0]
    before = [Path(p).read_bytes() for p in paths]
    assert app.apply_pending_groups(st) == []
    assert not g.applied and [Path(p).read_bytes() for p in paths] == before


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_archive_undo_restores_original_files_and_keeps_accepted_ratings(task, mode):
    st, g, paths = task
    st.mode = mode
    st.pipeline_version = "local-recommend-v1"
    st.selection_config["archive_layout"] = "levels_0123"
    before_ratings = [ratings.read_rating(p) for p in paths]
    before_pixels = [Image.open(p).tobytes() for p in paths]
    ratings.accept(st, "preserve_manual", [])
    assert not app._apply_scored_group(g, st)["failed"]
    result = app.app.test_client().post("/api/ai_review/archive/undo", json={"job_id":st.job_id}, headers={"Origin":"http://localhost"})
    assert result.status_code == 200 and not result.json["failed"]
    assert [ratings.read_rating(p) for p in paths] == before_ratings
    assert [Image.open(p).tobytes() for p in paths] == before_pixels
    assert not g.applied and not g.move_log
    assert all(ratings.view(g, p, st)["score_accepted"] for p in paths)
    assert all(not ratings.view(g, p, st)["rating_protection_locked"] for p in paths)


def test_archive_undo_preserves_modified_copy_and_blocks_wrong_task(task):
    st, g, paths = task
    st.mode = "copy"
    st.pipeline_version = "local-recommend-v1"
    st.selection_config["archive_layout"] = "levels_0123"
    ratings.accept(st, "preserve_manual", [])
    assert not app._apply_scored_group(g, st)["failed"]
    modified = Path(g.move_log[0]["dst"])
    modified.write_bytes(b"external change")
    client = app.app.test_client()
    assert client.post("/api/ai_review/archive/undo", json={"job_id":"wrong"}, headers={"Origin":"http://localhost"}).status_code == 409
    result = client.post("/api/ai_review/archive/undo", json={"job_id":st.job_id}, headers={"Origin":"http://localhost"})
    assert result.json["failed"] and g.move_log and modified.read_bytes() == b"external change"


def test_arena_both_keep_displays_extra_winners_in_both_photo_views(task):
    st, g, paths = task
    g.finished = True
    g.ai_picked = False
    g.review_status = "confirmed"
    g.decision_source = "manual_arena"
    g.winner, g.extra_winners = paths[0], [paths[1]]
    data = app.app.test_client().get("/api/ai_review").json
    assert all(im["is_winner"] for im in data["photo_items"])
    assert all(im["is_winner"] for im in data["groups"][0]["images"])


def test_protection_api_guards_and_rolls_back_failed_save(task, monkeypatch):
    st, g, paths = task
    client = app.app.test_client()
    headers = {"Origin":"http://localhost"}
    body = dict(job_id=st.job_id,photo_id=ratings.photo_id(paths[0]),preserve_original=False)
    assert client.post("/api/ai_review/ratings/protection",json=dict(body,job_id="other"),headers=headers).status_code == 409
    assert client.post("/api/ai_review/ratings/protection",json=dict(body,preserve_original="false"),headers=headers).status_code == 409
    before = copy.deepcopy(g.rating_decisions)
    def fail(state): raise OSError("disk full")
    monkeypatch.setattr(app,"save_state",fail)
    result = client.post("/api/ai_review/ratings/protection",json=body,headers=headers)
    assert result.status_code == 409 and "disk full" in result.json["error"]
    assert g.rating_decisions == before


def test_unaccepted_protection_does_not_create_rating_or_archive_decision(task):
    st,g,paths = task
    g.ai_scores[paths[0]] = {"score_status":"failed"}
    ratings.set_protection(st, ratings.photo_id(paths[0]), True)
    im = ratings.view(g,paths[0],st)
    assert im["original_stars"] == 5 and im["preserve_original"]
    assert not im["score_accepted"] and not im["can_write_rating"]
    assert ratings.archive_level(g,paths[0]) is None


def test_legacy_path_protection_reads_selected_pair_only_before_accept(task, monkeypatch):
    st, group, paths = task
    photo = paths[0]
    raw = Path(photo).with_suffix(".cr3")
    raw.write_bytes(b"isolated raw fixture")
    sidecar = raw.with_name(raw.name + ".xmp")
    from pic_selecter.rater import xmp_packet

    sidecar.write_text(xmp_packet(2))
    st.companions[photo] = [str(raw)]
    st.selection_config["file_check_mode"] = "content"
    originals = [Path(photo), raw, sidecar]
    before = {p: p.read_bytes() for p in originals}
    real_read = ratings.read_rating
    reads = []
    def read(path):
        reads.append(path)
        return real_read(path)
    monkeypatch.setattr(ratings, "read_rating", read)
    client = app.app.test_client()
    headers = {"Origin": "http://localhost"}
    review = client.get("/api/ai_review").json["photo_items"][0]
    assert not review["photo_id_known"] and review["rating_protection_can_locate"]
    assert not review["original_stars_known"] and not reads
    result = client.post("/api/ai_review/ratings/protection", headers=headers, json={
        "job_id": st.job_id, "photo_path": photo, "preserve_original": True})
    assert result.status_code == 200
    assert reads == [photo, str(raw)]
    follow_up = client.get("/api/ai_review").json["photo_items"][0]
    assert follow_up["photo_id_known"] and not follow_up["rating_protection_can_locate"]
    assert follow_up["preserve_original"] and follow_up["original_stars"] == 5
    assert not follow_up["score_accepted"] and not follow_up["can_write_rating"]
    assert group.rating_decisions[photo]["original_ratings"] == {photo: 5, str(raw): 2}
    assert result.json["updated"] == [follow_up["photo_id"]]
    assert ratings.accept(st, "use_ai", [])["accepted"]
    decision = group.rating_decisions[photo]
    assert decision["effective_stars"] == 5
    assert not ratings.write(st, lambda _: None, {follow_up["photo_id"]: decision["version"]})["failed"]
    assert {p: p.read_bytes() for p in originals} == before


@pytest.mark.parametrize("problem", ["wrong_task", "outside", "companion_outside", "missing", "locked", "conflicted"])
def test_legacy_path_protection_never_guesses_an_unavailable_or_wrong_photo(task, tmp_path, monkeypatch, problem):
    st, group, paths = task
    photo = paths[0]
    request = {"job_id": st.job_id, "photo_path": photo, "preserve_original": True}
    if problem == "wrong_task":
        request["job_id"] = "other"
    elif problem == "outside":
        request["photo_path"] = str(tmp_path / "other.jpg")
    elif problem == "companion_outside":
        foreign = tmp_path / "other.cr3"
        foreign.write_bytes(b"outside the task")
        st.companions[photo] = [str(foreign)]
    elif problem == "missing":
        Path(photo).unlink()
    elif problem == "locked":
        group.rating_writes[photo] = {"status": "written"}
    elif problem == "conflicted":
        group.ai_scores[photo]["photo_id"] = "a" * 24
        group.rating_decisions[photo] = {"photo_id": "b" * 24}
        assert not ratings.view(group, photo, st)["rating_protection_can_locate"]
    monkeypatch.setattr(ratings, "read_rating", lambda _: pytest.fail("must not read original"))
    before = copy.deepcopy(group.rating_decisions)
    response = app.app.test_client().post("/api/ai_review/ratings/protection", json=request,
                                         headers={"Origin": "http://localhost"})
    assert response.status_code == 409 and response.json["error"]
    assert group.rating_decisions == before


def test_folder_preview_works_outside_active_session_without_opening_general_image_scope(task,tmp_path):
    st,g,paths = task
    other = tmp_path / "other"
    other.mkdir()
    photo = other / "preview.jpg"
    Image.new("RGB",(800,600),"blue").save(photo)
    client=app.app.test_client()
    response=client.post("/api/peek_folder",json={"folder":str(other)},headers={"Origin":"http://localhost"})
    previews=response.json["sample_previews"]
    assert len(previews) == 1
    assert client.get("/api/image",query_string={"path":str(photo)}).headers["X-Image-Status"] == "failed"
    result=client.get(previews[0]["url"])
    assert result.status_code == 200 and result.mimetype == "image/jpeg"
    import io
    with Image.open(io.BytesIO(result.data)) as image:
        assert max(image.size) <= 300
    assert client.get(previews[0]["url"]+"tampered").status_code == 403
    signed=app._FOLDER_PREVIEW_SIGNER.dumps({"folder":str(other),"path":paths[0]})
    assert client.get("/api/folder_preview",query_string={"token":signed}).status_code == 403


def test_folder_preview_reports_decode_missing_and_offline(task,tmp_path):
    st,g,paths = task
    client=app.app.test_client()
    corrupt=Path(st.folder)/"bad.jpg"
    corrupt.write_bytes(b"not a photo")
    def request_preview(path,root=st.folder):
        token=app._FOLDER_PREVIEW_SIGNER.dumps({"folder":root,"path":str(path)})
        return client.get("/api/folder_preview",query_string={"token":token})
    assert request_preview(corrupt).json["kind"] == "decode"
    assert request_preview(corrupt.with_name("missing.jpg")).json["kind"] == "missing"
    missing=tmp_path/"unmounted"
    assert request_preview(missing/"photo.jpg",str(missing)).json["kind"] == "offline"
