"""评级映射、原星保护、独照和归档安全：仅使用隔离生成的图片。"""
import copy
import json
import threading
from pathlib import Path

import pytest
from PIL import Image

import app
from pic_selecter import selection, scoring_ordinal as ordinal, rating_decisions_v2 as ratings
from pic_selecter import hybrid_pipeline as hybrid, cache_cleanup
from pic_selecter.grouper import ImageInfo


def score(prediction, mapping="345"):
    return dict(evaluation_id=f"test-{prediction}", score_status="scored", review_required=False,
                total_score=None, scoring_protocol=ordinal.PROTOCOL, experiment_id="baseline",
                ordinal_result=dict(reason="Visible", prediction=prediction, confidence=.8),
                star_mapping=mapping, stars=prediction+(3 if mapping == "345" else 1))


@pytest.fixture
def state(tmp_path, monkeypatch):
    for name in ('JOBS', 'SESSIONS', 'INFOS_BY_JOB'):
        monkeypatch.setattr(app, name, {})
    for name in ('SESSION', 'JOB', 'ACTIVE_JOB'):
        monkeypatch.setattr(app, name, None)
    app._bind_thread_job(None)
    folder = tmp_path / "photos"
    folder.mkdir()
    paths = []
    for n in range(4):
        p = folder / f"{n}.jpg"
        Image.new("RGB", (80, 60), (n*60, 20, 80)).save(p)
        paths.append(str(p))
    group = app.GroupState(images=paths, ai_scores={p:score(n) for n,p in enumerate(paths[:3])},
                           finished=True, review_status="confirmed", decision_source="manual_confirm", losers=[paths[3]])
    st = app.SessionState(folder=str(folder), mode="copy", dry_run=False, engine="tycoon", tycoon_ai=True,
                          pipeline_version=selection.VERSION, selection_config={"archive_layout":"levels_0123"}, groups=[group])
    monkeypatch.setattr(app, "save_state", lambda s:None)
    monkeypatch.setattr(app, "_work_dir_for", lambda f:tmp_path/"output")
    monkeypatch.setattr(ratings, "DATA", tmp_path/"data")
    return st, group, paths


@pytest.mark.parametrize("mapping", ["123", "345"])
@pytest.mark.parametrize("runner_ready", [False, True])
def test_accepts_both_ranks_and_distinguishes_missing_candidate(state, mapping, runner_ready):
    st, _, paths = state
    first, second, other, solo = paths
    before = [Path(p).read_bytes() for p in paths]
    infos = [ImageInfo(path=p, phash="0") for p in paths]
    scores = {first: score(0, mapping)}
    if runner_ready:
        scores[second] = score(2, mapping)
    st = app.build_tycoon_ai_session(st.folder, False, "rate", infos, [
        dict(images=paths[:3], selected=paths[:2], best=first, runner_up=second, scores=scores,
             recommendation_status="recommended"),
        dict(images=[solo], selected=[solo], best=solo, scores={solo: score(1, mapping)}, recommendation_status="single"),
    ], 10, 10, 10, "standard", "test")
    st.selection_config.update(star_mapping=mapping, archive_layout="levels_0123")
    group = st.groups[0]
    assert group.ai_unscored_paths == [other]
    assert app._ai_candidate_needs_review(group, second, scores.get(second)) is not runner_ready
    ids = [first, solo] + ([second] if runner_ready else [])
    out = ratings.accept(st, "use_ai", [])
    assert len(out["accepted"]) == len(ids)
    assert {p for g in st.groups for p in g.rating_decisions} == set(ids)
    assert [Path(p).read_bytes() for p in paths] == before  # Accept writes no files and changes no original rating.
    assert len(ratings.accept(st, "use_ai", [])["unchanged"]) == len(ids)
    if runner_ready:
        assert group.rating_decisions[second]["effective_stars"] > group.rating_decisions[first]["effective_stars"]
        assert group.ai_suggested_winner == first


@pytest.mark.parametrize("mapping", ["123", "345"])
@pytest.mark.parametrize("prediction", [0,1,2])
def test_mapping_serialization_and_cache_remap(tmp_path, monkeypatch, mapping, prediction):
    p = tmp_path/"photo.jpg"
    Image.new("RGB", (80, 60)).save(p)
    info = ImageInfo(path=str(p), phash="0")
    calls=[]
    def request(infos, *a, **kw):
        calls.append(1)
        return {ratings.photo_id(str(p)):dict(reason="Visible", prediction=prediction, confidence=.8)}, {"model":"test"}
    monkeypatch.setattr(ordinal, "request", request)
    cfg = selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL, star_mapping=mapping))
    checkpoint={}
    save=lambda k,v:checkpoint.update({k:copy.deepcopy(v)})
    result = ordinal.score_paths([info], [str(p)], "test", config=cfg, checkpoint_cb=save)[str(p)]
    assert ratings.formal(result) and result["stars"] == prediction+(3 if mapping == "345" else 1)
    assert app._serialize_ai_score(result)["star_mapping"] == mapping
    cfg["star_mapping"] = "123" if mapping == "345" else "345"
    resumed = ordinal.score_paths([info], [str(p)], "test", config=cfg, checkpoint=checkpoint)[str(p)]
    assert ratings.formal(resumed) and resumed["evaluation_id"] == result["evaluation_id"]
    assert resumed["stars"] != result["stars"] and len(calls) == 1


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("policy", ["preserve_manual", "use_ai"])
def test_levels_independent_of_mapping_and_original_stars(state, mode, policy):
    st,g,paths = state
    st.mode = mode
    ratings.write_rating(paths[0], 5)
    before = {p:Path(p).read_bytes() for p in paths}
    original_ratings = {p:ratings.read_rating(p) for p in paths}
    pixels = {p:Image.open(p).tobytes() for p in paths}
    ratings.accept(st, policy, [])
    out = app._apply_scored_group(g, st)
    assert not out["failed"] and len(out["archived"]) == 4
    for n,p in enumerate(paths):
        entry=next(e for e in g.move_log if e.get("src") == p and e["kind"] == "score")
        assert Path(entry["dst"]).parent.name == str(n+1 if n < 3 else 0)
        expected = 5 if n == 0 and policy == "preserve_manual" else n+3 if n < 3 else 0
        assert ratings.read_rating(entry["dst"]) == expected
        if mode == "copy":
            assert Path(p).read_bytes() == before[p]
        else:
            assert not Path(p).exists()
    assert not app.reopen_group(g, st.folder, mode, st)["failed"]
    if mode == "move":
        assert not ratings.undo(st, lambda s:None)["failed"]
    assert {p:ratings.read_rating(p) for p in paths} == original_ratings
    assert {p:Image.open(p).tobytes() for p in paths} == pixels


def test_copy_failure_retries_without_new_copy_and_protects_other_outputs(state, monkeypatch):
    st,g,paths=state
    ratings.accept(st, "use_ai", [])
    real=ratings.write_rating
    failed=[False]
    def once(p, stars):
        if Path(p).name == "1.jpg" and not failed[0]:
            failed[0]=True
            return "模拟副本写星失败", None
        return real(p, stars)
    monkeypatch.setattr(ratings, "write_rating", once)
    out=app._apply_scored_group(g, st)
    assert out["failed"] and not g.applied
    first=next(e for e in g.move_log if e.get("src")==paths[0] and e["kind"]=="score")
    old_hash=first["after_hash"]
    with Path(first["dst"]).open("ab") as stream:
        stream.write(b"external-edit")
    out=app._apply_scored_group(g, st)
    assert out["failed"] and first["after_hash"] == old_hash
    assert len([e for e in g.move_log if e["kind"] == "score"]) == 4
    assert ratings.read_rating(next(e["dst"] for e in g.move_log if e.get("src")==paths[1])) == 4
    assert app.reopen_group(g, st.folder, "copy", st)["failed"]
    assert Path(first["dst"]).is_file()


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_archive_recovers_companions_and_new_sidecar_before_state_save(state, monkeypatch, mode):
    st, g, paths = state
    st.mode = mode
    p = paths[0]
    g.images = [p]
    g.losers = []
    companion = Path(p).with_suffix(".RAW")
    companion.write_bytes(b"raw-test")
    st.companions[p] = [str(companion)]
    ratings.accept(st, "use_ai", [])
    versions = {ratings.photo_id(p):g.rating_decisions[p]["version"]}
    assert not ratings.write(st, lambda s:None, versions)["failed"]
    assert companion.with_suffix(".xmp").is_file()
    transfer = app._transfer_main_with_companions
    def interrupted(*args, **kwargs):
        result = transfer(*args, **kwargs)
        assert result["ok"] and not result["companion_failed"]
        raise SystemExit("before move_log is saved")
    with monkeypatch.context() as patch:
        patch.setattr(app, "_transfer_main_with_companions", interrupted)
        with pytest.raises(SystemExit):
            app._apply_scored_group(g, st)
    assert not g.move_log
    result = app._apply_scored_group(g, st)
    assert not result["failed"] and len(result["archived"]) == 1
    main = next(e for e in g.move_log if e["kind"] == "score")
    target = Path(main["dst"])
    assert target.with_suffix(".RAW").is_file() and target.with_suffix(".xmp").is_file()
    assert {Path(e["dst"]).suffix for e in g.move_log if e["kind"] == "score_companion"} == {".RAW", ".xmp"}
    if mode == "move":
        assert p not in st.companions
        assert set(st.companions[str(target)]) == {str(target.with_suffix(".RAW")), str(target.with_suffix(".xmp"))}
    assert not app.reopen_group(g, st.folder, mode, st)["failed"]
    assert companion.is_file()


def test_backup_toggle_keeps_written_version_and_unaccepted_stays_unaccepted(state):
    st,g,paths=state
    ratings.accept(st, "selected_backup", [ratings.photo_id(paths[0])])
    assert not ratings.valid_decision(g.rating_decisions[paths[0]],g.ai_scores[paths[0]])
    ratings.accept(st,"use_ai",[])
    versions={ratings.photo_id(p):d["version"] for p,d in g.rating_decisions.items()}
    assert not ratings.write(st,lambda s:None,versions)["failed"]
    ratings.accept(st,"selected_backup",[ratings.photo_id(paths[0])])
    assert g.rating_decisions[paths[0]]["version"] == versions[ratings.photo_id(paths[0])]
    assert not ratings.write(st,lambda s:None,versions)["written"]


def test_level_archive_status_album_and_changed_move_are_consistent(state, monkeypatch):
    st,g,paths=state
    st.mode="move"
    from pic_selecter import photo_cache
    preview_root = Path(st.folder).parent / "previews"
    preview_root.mkdir()
    monkeypatch.setattr(photo_cache, "ROOT", preview_root)
    for n, path in enumerate(paths):
        # Real prepared tasks already persist review previews before any archive move.
        image = preview_root / f"{n}.jpg"
        with Image.open(path) as photo:
            photo.save(image)
        (preview_root / (photo_cache.key(path)+".json")).write_text(json.dumps(
            dict(version=1, path=path, image=image.name, preview_stat=photo_cache.source_record(image))))
        st.meta[path] = {"datetime": "2026-10-02T12:13:10"}
    ratings.accept(st,"use_ai",[])
    assert not app._apply_scored_group(g,st)["failed"]
    monkeypatch.setattr(app,"SESSION",st)
    with app.app.test_request_context():
        status=app.api_status().get_json()
        album=app.api_winners().get_json()["winners"]
        review=app.api_ai_review().get_json()
    assert (status["winner_count"],status["loser_count"],status["unfinished_groups"]) == (3,1,0)
    assert status["ai_pending_groups"] == 0 and status["finished_multi_groups"] == 1
    assert [im["archive_level"] for im in review["photo_items"]] == [1,2,3,0]
    assert [im["archive_level"] for im in review["groups"][0]["images"]] == [1,2,3,0]
    assert len(album) == 3
    assert all(item["datetime"] == "2026-10-02T12:13:10" for item in album)
    assert {Path(item["path"]).parent.name for item in album} == {"1","2","3"}
    client=app.app.test_client()
    for item in album:
        assert client.get("/api/image",query_string={"path":item["path"]}).mimetype == "image/jpeg"
        assert client.get("/api/image_original",query_string={"path":item["path"]}).status_code == 200
    unlogged=Path(album[0]["path"]).with_name("not-in-task.jpg")
    Image.new("RGB",(20,20)).save(unlogged)
    assert client.get("/api/image",query_string={"path":str(unlogged)}).headers["X-Image-Status"] == "failed"
    assert client.get("/api/image_original",query_string={"path":str(unlogged)}).status_code == 404
    job=app.JobState(folder=st.folder,dry_run=False,status="done")
    app._sync_session_phase(job,st)
    assert job.session_phase == "complete" and job.label == "任务完成"
    entry=next(e for e in g.move_log if e["kind"] == "score" and e["src"] == paths[0])
    with Path(entry["dst"]).open("ab") as stream:
        stream.write(b"external-edit")
    repeated=app._apply_scored_group(g,st)
    assert repeated["failed"] and not g.applied
    assert paths[0] not in [item["from"] for item in repeated["archived"]]


def test_raw_hif_original_ratings_preserved_or_overridden(state):
    st,g,paths=state
    hif=Path(st.folder)/"pair.HIF"; raw=hif.with_suffix(".RAW")
    hif.write_bytes(b"hif-fixture"); raw.write_bytes(b"raw-fixture")
    ratings.write_rating(raw,5)
    p=str(hif)
    st.companions[p]=[str(raw)]
    g.images=[p]; g.ai_scores={p:score(1)}; g.losers=[]
    ratings.accept(st,"preserve_manual",[])
    versions={ratings.photo_id(p):g.rating_decisions[p]["version"]}
    assert not ratings.write(st,lambda s:None,versions)["failed"]
    assert ratings.read_rating(raw) == 5
    assert not ratings.undo(st,lambda s:None)["failed"]
    ratings.accept(st,"use_ai",[])
    versions={ratings.photo_id(p):g.rating_decisions[p]["version"]}
    assert not ratings.write(st,lambda s:None,versions)["failed"]
    assert ratings.read_rating(raw) == ratings.read_rating(hif) == 4


@pytest.mark.parametrize("protect",[True,False])
def test_rated_singles_reach_api_before_other_group_recommendations(state,monkeypatch,protect):
    st,g,paths=state
    infos=[ImageInfo(path=p,phash="0") for p in paths[:3]]
    ratings.write_rating(paths[0],5)
    cfg=selection.normalize(dict(rated_as_singles=protect),engine="expert")
    seen=[]; submitted=[]
    monkeypatch.setattr(selection,"enrich",lambda i,c:i)
    monkeypatch.setattr(hybrid.clustering,"_split_by_time_gaps",lambda infos:[list(range(len(infos)))])
    def group(source,**kw):
        seen.extend(i.path for i in source)
        return [source] if source else []
    monkeypatch.setattr(hybrid.grouper,"group_infos",group)
    def recommend(group,c):
        return dict(images=[i.path for i in group],best=group[-1].path,selected=[group[-1].path],scores={},pick_reason="test")
    monkeypatch.setattr(selection,"recommend",recommend)
    def consume(infos, paths, model, *, poll_paths, **kw):
        for _ in range(500):
            additions, done=poll_paths(); submitted.extend(additions)
            if done: return {}
            threading.Event().wait(.01)
        pytest.fail("未完成本地分组")
    monkeypatch.setattr(hybrid,"score_paths",consume)
    hybrid.run(infos,"test",config=cfg)
    assert (paths[0] not in seen) == protect
    assert (paths[0] in submitted) == protect


def test_preferences_persist_reject_stale_and_survive_cache_inventory(tmp_path,monkeypatch):
    monkeypatch.setattr(app,"DATA",tmp_path)
    client=app.app.test_client()
    headers={"Origin":"http://localhost"}
    newest=dict(controls={"star-mapping":"345","rated-as-singles":True},modes={},details={},updated_at=200)
    assert client.post("/api/preferences",json=newest,headers=headers).status_code == 200
    assert client.post("/api/preferences",json=dict(newest,updated_at=100),headers=headers).json["ignored_stale"]
    assert client.get("/api/preferences").json == newest
    pref=tmp_path/"config/ui_preferences.json"
    assert json.loads(pref.read_text()) == newest
    inventory=cache_cleanup.inventory(tmp_path,tmp_path/"project")
    assert str(pref) not in json.dumps(inventory)
    assert client.post("/api/preferences",json={"updated_at":"bad"},headers=headers).status_code == 400


def test_preferences_write_error_is_visible(tmp_path,monkeypatch):
    from pic_selecter import ui_preferences
    from flask import Flask
    tiny=Flask("preferences-test")
    def fail(*args): raise OSError("disk full")
    ui_preferences.install(tiny,lambda:tmp_path,fail)
    result=tiny.test_client().post("/api/preferences",json={"updated_at":1})
    assert result.status_code == 500 and "disk full" in result.json["error"]
