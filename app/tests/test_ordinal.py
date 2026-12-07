import copy
import json
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from pic_selecter import scoring_ordinal as ordinal, selection, hybrid_pipeline, rating_decisions_v2 as ratings
from pic_selecter.grouper import ImageInfo


@pytest.fixture
def photos(tmp_path):
    out = []
    for n in range(3):
        p = tmp_path / f"{n}.jpg"
        Image.new("RGB", (120,80), (n*50,70,80)).save(p)
        out.append(ImageInfo(path=str(p), phash="0"))
    return out


def config(experiment="baseline"):
    return selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL, experiment_id=experiment, file_check_mode='content'))


@pytest.mark.parametrize("prediction", [0,1,2])
@pytest.mark.parametrize("side", [256,384,512])
def test_prediction_maps_to_stars_and_resume_without_requests(photos, monkeypatch, prediction, side):
    calls = []
    def request(infos, model, profiles, experiment, image_side, references):
        calls.append((len(infos), image_side, experiment))
        assert len(infos) == 1 and image_side == side and experiment == "baseline"
        return {ordinal.scoring_v42.photo_id(i.path):dict(reason="Visible relationship", prediction=prediction, confidence=.7) for i in infos}, {"model":model}
    monkeypatch.setattr(ordinal, "request", request)
    saved = {}
    save = lambda k,v:saved.update({k:copy.deepcopy(v)})
    result = hybrid_pipeline.score_paths(photos, [i.path for i in photos], "test", config=config(), checkpoint_cb=save, image_side=side)
    assert len(calls) == 3
    for r in result.values():
        assert ratings.formal(r) and r["stars"] == prediction+1 and r["total_score"] is None
    before = len(calls)
    resumed = hybrid_pipeline.score_paths(photos, [i.path for i in photos], "other-model", config=config(), checkpoint=saved, image_side=side)
    assert len(calls) == before and result == resumed
    import app
    for r in result.values():
        assert not app._score_requires_review(r)
        group = app.GroupState(images=[photos[0].path], ai_picked=True, ai_scores={photos[0].path:r})
        assert not app._can_supplement(group, photos[0].path)
        assert not app._serialize_ai_score(r)["review_required"]
        assert app._serialize_ai_score(r)["ordinal_result"] == r["ordinal_result"]


@pytest.mark.parametrize("change", [dict(prediction=True),dict(prediction=1.0),dict(prediction=-1),dict(prediction=3),dict(prediction=None),dict(confidence=True),dict(confidence=float("nan")),dict(confidence=1.1),dict(reason=""),dict(extra=0)])
def test_invalid_contract_never_becomes_rating(change):
    with pytest.raises(ValueError):
        ordinal.validate(dict(reason="Visible", prediction=0, confidence=.5, **{}) | change)


def test_transport_exact_baseline_prompt_and_one_image(photos, monkeypatch):
    captured = []
    monkeypatch.setattr(ordinal.wire.judge, "_client", lambda:None)
    def send(client, model, messages, **kwargs):
        captured.append(messages)
        return NS(choices=[NS(finish_reason="stop", message=NS(content='{"reason":"Evidence","prediction":0,"confidence":0.5}'))])
    monkeypatch.setattr(ordinal.wire.judge, "_chat_once_request", send)
    values, meta = ordinal.request(photos[:1], "test", [dict(primary="general", profile_id="general")])
    messages = captured[0]
    assert messages[0]["content"] == ordinal.SYSTEM
    assert [x["type"] for x in messages[1]["content"]] == ["image_url","text"]
    assert messages[1]["content"][-1]["text"] == ordinal.QUESTION
    assert messages[1]["content"][0]["image_url"]["detail"] == "low"
    assert meta["image_count"] == meta["image_payload_count"] == 1
    assert next(iter(values.values()))["prediction"] == 0


def test_strict_json_rejects_duplicate_and_surrounding_text():
    for raw in ('{"prediction":0,"prediction":2}', '```json\n{}\n```', '{} trailing', '{"x":NaN}'):
        with pytest.raises(ValueError):
            ordinal._json(raw)


def test_failure_budget_persists_across_resume(photos, monkeypatch):
    calls=[]
    def fail(*args, **kwargs):
        calls.append(1)
        raise ValueError("invalid contract")
    monkeypatch.setattr(ordinal, "request", fail)
    original=ordinal.scheduler_v2.run
    def run(*args, **kwargs):
        kwargs.pop("ready_at_fn")
        return original(*args, **kwargs)
    monkeypatch.setattr(ordinal.scheduler_v2, "run", run)
    saved={}
    save=lambda k,v:saved.update({k:copy.deepcopy(v)})
    result=ordinal.score_paths(photos, [photos[0].path], "test", config=config(), checkpoint_cb=save)
    r=result[photos[0].path]
    assert len(calls)==3 and not ratings.formal(r) and r["stars"] is None
    ordinal.score_paths(photos, [photos[0].path], "test", config=config(), checkpoint=saved)
    assert len(calls)==3


def test_independent_review_bounded_and_disagreement_visible(photos, monkeypatch):
    calls=[]
    def respond(infos, *args):
        calls.append(1)
        return {ordinal.scoring_v42.photo_id(infos[0].path):dict(reason="Visible",prediction=len(calls)-1,confidence=.4)}, {"model":"test"}
    monkeypatch.setattr(ordinal,"request",respond)
    out=ordinal.score_paths(photos,[photos[0].path],"test",config=config("review"))
    assert len(calls)==2 and out[photos[0].path]["score_status"]=="disputed"
    assert not ratings.formal(out[photos[0].path])


def test_four_gates_enforces_sequential_math():
    result=dict(reason="Visible",prediction=2,confidence=.6,gates=[dict(pass_=i<2,evidence="Visible") for i in range(4)])
    for g in result["gates"]:
        g["pass"]=g.pop("pass_")
    ordinal.validate(result,five=True,gates=True)
    result["gates"][3]["pass"]=True
    with pytest.raises(ValueError):ordinal.validate(result,five=True,gates=True)


def test_ordinal_stats_counts_completion_without_total(tmp_path, monkeypatch, photos):
    from pic_selecter import task_statistics as stats
    monkeypatch.setattr(stats,"DATABASE",tmp_path/"stats.sqlite3")
    stats.PHOTO_CACHE.clear()
    monkeypatch.setattr(ordinal,"request",lambda infos,*a:({ordinal.scoring_v42.photo_id(infos[0].path):dict(reason="Visible",prediction=0,confidence=.5)},{"model":"test"}))
    out=ordinal.score_paths(photos,[photos[0].path],"test",config=config())
    job=NS(job_id="ordinal",folder=str(tmp_path),llm_model="test",worker_active=True,status="scoring")
    stats.begin(job)
    stats.photo(job.job_id, photos[0].path, out[photos[0].path])
    summary=stats.read(stats.DATABASE)[0]
    assert summary["new_completed"]==1 and summary["new_scored"]==1
    assert summary["mean"] is None and summary["stars"]=={"1":1}
    assert summary["level_distribution"]=={"low":1}


@pytest.mark.parametrize("layout,payload_count",[("grid_2x2",1),("grid_3x3",1),("multi_image",3)])
def test_batch_binding_and_upload_count(photos, monkeypatch, layout, payload_count):
    captured=[]
    monkeypatch.setattr(ordinal.wire.judge,"_client",lambda:None)
    rows=[dict(photo_id=ordinal.scoring_v42.photo_id(i.path),reason="Visible",prediction=n,confidence=.7) for n,i in enumerate(photos)]
    def send(client,model,messages,**kwargs):
        captured.append(messages)
        return NS(choices=[NS(finish_reason="stop",message=NS(content=json.dumps(dict(results=list(reversed(rows))))))])
    monkeypatch.setattr(ordinal.wire.judge,"_chat_once_request",send)
    profiles=[dict(primary="landscape",profile_id="landscape") for _ in photos]
    values,meta=ordinal.request(photos,"test",profiles,layout)
    assert meta["image_payload_count"]==payload_count and meta["image_count"]==3
    assert len(captured)==1
    for n,i in enumerate(photos):assert values[ordinal.scoring_v42.photo_id(i.path)]["prediction"]==n


@pytest.mark.parametrize("experiment",["level_anchors","chinese","chinese_reason","five_grade","four_gates","references","genre"])
def test_experiments_are_distinct_and_validated(photos,monkeypatch,experiment):
    captured=[]
    monkeypatch.setattr(ordinal.wire.judge,"_client",lambda:None)
    value=dict(reason="可见画面",prediction=2,confidence=.7)
    if experiment=="four_gates":value["gates"]=[{"pass":n<2,"evidence":"Visible"} for n in range(4)]
    def send(client,model,messages,**kwargs):
        captured.append(messages)
        return NS(choices=[NS(finish_reason="stop",message=NS(content=json.dumps(value)))])
    monkeypatch.setattr(ordinal.wire.judge,"_chat_once_request",send)
    refs=[dict(path=photos[1].path,prediction=1)] if experiment=="references" else []
    values,meta=ordinal.request(photos[:1],"test",[dict(primary="landscape",profile_id="landscape")],experiment,references=refs)
    assert meta["scoring_protocol"]==ordinal.protocol(experiment) and meta["experiment_id"]==experiment
    assert meta["actual_prompt_hash"] != ordinal.PROMPT_HASH
    assert next(iter(values.values()))["prediction"]==2
    if experiment=="references":assert meta["image_payload_count"]==2


@pytest.mark.parametrize("experiment", ["baseline", "level_anchors", "chinese_reason", "references"])
def test_controlled_experiments_use_same_image_settings(photos, monkeypatch, experiment):
    captured = []
    monkeypatch.setattr(ordinal.wire.judge, "_client", lambda: None)
    def send(client, model, messages, **kwargs):
        captured.append(messages)
        return NS(choices=[NS(finish_reason="stop", message=NS(content='{"reason":"Evidence","prediction":1,"confidence":0.7}'))])
    monkeypatch.setattr(ordinal.wire.judge, "_chat_once_request", send)
    refs = [dict(path=photos[1].path, prediction=1)] if experiment == "references" else []
    _, meta = ordinal.request(photos[:1], "test", [dict(primary="general", profile_id="general")],
        experiment, references=refs, image_detail="low")
    images = [c for c in captured[0][1]["content"] if c["type"] == "image_url"]
    assert all(c["image_url"]["detail"] == "low" for c in images)
    assert meta["image_detail"] == "low"
    question = captured[0][1]["content"][-1]["text"]
    if experiment == "level_anchors":
        assert question == ordinal.QUESTION + ordinal.LEVEL_GUIDANCE
    assert "Genre context" not in question


def test_detail_and_experiment_are_isolated_in_checkpoint(photos, monkeypatch):
    calls = []
    def respond(infos, model, profiles, experiment, side, references, **kwargs):
        calls.append((experiment, kwargs))
        return {ordinal.scoring_v42.photo_id(infos[0].path): dict(reason="Evidence", prediction=1, confidence=.8)}, {"model": model}
    monkeypatch.setattr(ordinal, "request", respond)
    saved = {}
    save = lambda k, v: saved.update({k: copy.deepcopy(v)})
    cfg = selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL, experiment_id="level_anchors", image_detail="low"))
    ordinal.score_paths(photos, [photos[0].path], "test", config=cfg, checkpoint_cb=save)
    ordinal.score_paths(photos, [photos[0].path], "test", config=cfg, checkpoint=saved)
    assert len(calls) == 1 and calls[0] == ("level_anchors", {"image_detail": "low"})
    cfg["image_detail"] = "auto"
    ordinal.score_paths(photos, [photos[0].path], "test", config=cfg, checkpoint=saved)
    assert len(calls) == 2


def test_backup_flag_does_not_accept_or_change_rating(photos,tmp_path,monkeypatch):
    import app
    monkeypatch.setattr(ordinal,"request",lambda infos,*a:({ordinal.scoring_v42.photo_id(infos[0].path):dict(reason="Visible",prediction=0,confidence=.5)},{"model":"test"}))
    p=photos[0].path
    result=ordinal.score_paths(photos,[p],"test",config=config())
    group=app.GroupState(images=[p],ai_scores=result)
    state=app.SessionState(folder=str(tmp_path),dry_run=False,mode="copy",engine="tycoon",tycoon_ai=True,
        pipeline_version=selection.VERSION,selection_config=config(),groups=[group])
    monkeypatch.setattr(app,"save_state",lambda s:None)
    monkeypatch.setattr(app,"_work_dir_for",lambda f:tmp_path/"output")
    ratings.accept(state,"selected_backup",[ratings.photo_id(p)])
    assert group.rating_decisions[p]["is_backup"] is True
    assert not ratings.valid_decision(group.rating_decisions[p], result[p])
    ratings.accept(state,"use_ai",[])
    assert group.rating_decisions[p]["effective_stars"] == 1
    archived=app._apply_scored_group(group,state)
    assert not archived["failed"] and "1星" in archived["archived"][0]["to"]
