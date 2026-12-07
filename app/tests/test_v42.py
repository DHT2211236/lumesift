import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import app
from pic_selecter import scoring_v42 as s, scoring_contracts_v42 as c
from pic_selecter import scoring_pipeline_v42 as pipeline, scheduler_v2, rating_decisions_v2 as ratings
from pic_selecter.llm_runtime import TaskControl, TaskStopped
from pic_selecter.rater import read_rating, write_rating


def observation(pid="p", profile="general", states=("n", "n", "n"), dimension=None):
    value = dict(photo_id=pid, rubric_id=profile,
        observations=[dict(id="e", region="center", description="中央人物红衣与周围灰墙形成对比")],
        dimensions=[dict(id=d, **{k: dict(state=v, evidence_ids=["e"] if v in {"y", "p"} else [], limitation="限制" if v in {"p", "u"} else None)
                     for k, v in zip(("Q1", "Q2", "R"), states)}) for d in s.DIMENSIONS],
        issues=[], genre_fit=dict(status="consistent", reason=""), limitations=[])
    if dimension:
        value["dimensions"] = [d for d in value["dimensions"] if d["id"] == dimension]
        for check in ("Q1", "Q2", "R"):
            value["dimensions"][0][check]["reason"] = "中央红衣与灰墙有对比，当前效果未达到该亮点要求"
    return value


def classification(pid="p"):
    return dict(photo_id=pid, candidates=[dict(genre="portrait", subject_support=2, structure_support=2, expression_support=2, evidence="中央人物是观看重心")],
                relation="single", secondary_relation_evidence=None, tags=[], visibility="adequate", needs_detail=False, limitations=[])


PROFILE = s.route(classification(), override="general")


def test_resume_retains_manifest_when_current_pick_subset_shrinks(monkeypatch, tmp_path):
    infos = [SimpleNamespace(path=str(tmp_path/f"saved-{i}.jpg"), companions=[]) for i in range(4)]
    monkeypatch.setattr(pipeline, "fingerprint", lambda info: info.path)
    calls = []
    mock_pipeline(monkeypatch, calls)
    checkpoint = {}
    def save(k, v): checkpoint[k] = copy.deepcopy(v)
    pipeline.score_paths(infos, [i.path for i in infos], "mock", checkpoint_cb=save, cache_dir=tmp_path/"cache")
    previous_calls = len(calls)
    progress = []
    result = pipeline.score_paths(infos[:1], [infos[0].path], "mock", checkpoint=checkpoint,
        checkpoint_cb=save, progress_cb=lambda *a: progress.append(a), cache_dir=tmp_path/"cache")
    assert progress[0][1:3] == (4, 4)
    assert len(result) == 4 and len(calls) == previous_calls
    assert progress[0][4]["scoring_progress"]["waiting_source"] == 3
    assert checkpoint["v42_targets"] == [i.path for i in infos]


def test_missing_source_preserves_partial_dimensions(monkeypatch, tmp_path):
    path = str(tmp_path/"offline.jpg")
    info = SimpleNamespace(path=path, companions=[])
    old = dict(model="mock", dimension_round={"dimensions":{"D1":{"saved":True}}, "round_index":0, "phase":"observe"}, rounds=[],
               profile={"classification_status":"ready"})
    checkpoint = dict(v42_stages={path:copy.deepcopy(old)}, v42_targets=[path])
    def unavailable(info): raise OSError("disk offline")
    monkeypatch.setattr(pipeline, "fingerprint", unavailable)
    def no_request(*a, **k): pytest.fail("缺原片时不应发API请求")
    monkeypatch.setattr(pipeline, "request", no_request)
    def save(k, v): checkpoint[k] = copy.deepcopy(v)
    out = pipeline.score_paths([info], [path], "mock", checkpoint=checkpoint, checkpoint_cb=save, cache_dir=tmp_path/"cache")
    assert checkpoint["v42_stages"][path]["dimension_round"] == old["dimension_round"]
    assert checkpoint["v42_stages"][path]["waiting_source"] is True and path not in out


@pytest.mark.parametrize("states,expected", [(("n","n","n"),60),(("y","n","n"),72),(("y","p","p"),86),(("y","y","y"),100)])
def test_formula_anchors(states, expected):
    obs = observation(states=states)
    c.observations({"results":[obs]}, {"p":"general"})
    assert s.calculate(obs, PROFILE)["display_score"] == expected


def test_all_weights_and_mixes():
    for a in s.GENRES:
        for b in s.GENRES:
            for ratio in (.5,.75,1):
                w = s.weights(dict(primary=a, secondary=b, blend_ratio=ratio))
                assert sum(w.values()) == 100 and w["D9"]+w["D10"] == 10


@pytest.mark.parametrize("value,shown,stars", [(79.94,79.9,3),(79.95,80,4),(79.96,80,4),(84.95,85,4),(49.95,50,2),(64.95,65,3),(0,0,1)])
def test_round_then_stars(value,shown,stars):
    assert s.displayed(value) == shown and s.stars(value) == stars


def test_unknown_is_not_zero():
    obs = observation(states=("u","n","n"))
    result = s.calculate(obs, PROFILE)
    assert result["raw_score"] is None and result["score_range"] == [60,72]


def issue(dim="D4", ident="i", kind="edge", severity="minor", correction=True):
    return dict(issue_id=ident, owner_dimension=dim, kind=kind, severity=severity, evidence_ids=["e"], impact="边缘干扰人物",
        correction=dict(operation="small_crop", evidence_ids=["e"], preserves_core=True, retained_area_ratio=.95, rotation_degrees=None) if correction else None)


def test_dedup_penalty_correction_and_cap():
    obs = observation()
    obs["issues"] = [issue(), issue()]
    calc = s.calculate(obs, PROFILE)
    assert calc["current_score"] == 59.25 and calc["tolerance_credit"] == .375
    obs["issues"] = [issue(d,d) for d in s.DIMENSIONS]
    calc = s.calculate(obs, PROFILE)
    assert calc["tolerance_credit"] == 1
    assert sum(float(s.weights(PROFILE)[d])*calc["raw_dimension_scores"][d]/10 for d in s.DIMENSIONS) == pytest.approx(calc["raw_score"])


@pytest.mark.parametrize("field,value", [("retained_area_ratio",.89),("preserves_core",False),("rotation_degrees",3)])
def test_no_tolerance_outside_limits(field,value):
    x = issue(); x["correction"][field] = value
    assert not s.correction_allowed(x)


@pytest.mark.parametrize("mutate", [lambda o:o.update(extra=1), lambda o:o["dimensions"].pop(),
    lambda o:o["dimensions"][0]["Q1"].update(state="y"),
    lambda o:o["dimensions"][0]["Q1"].update(evidence_ids=["another-photo"]),
    lambda o:o.update(photo_id="wrong"), lambda o:o.update(rubric_id="wrong")])
def test_contract_rejects_invalid(mutate):
    obs = observation(); mutate(obs)
    with pytest.raises(c.ContractError): c.observations({"results":[obs]}, {"p":"general"})


def test_blending_and_uncertainty():
    x = classification(); x["candidates"].append(dict(genre="architecture",subject_support=1,structure_support=2,expression_support=1,evidence="走廊线条与姿态呼应"))
    x.update(relation="primary_led",secondary_relation_evidence="人物与走廊共同组织画面")
    assert s.route(x)["blend_ratio"] == .75
    x["relation"] = "uncertain"
    assert s.route(x)["classification_status"] == "needs_review"
    assert s.route(x,reviewed=True)["primary"] == "general"
    x["visibility"] = "unreadable"
    assert s.route(x,reviewed=True)["classification_status"] == "unresolved"


def test_merge_independent_and_dispute():
    a,b = observation(),observation(states=("p","n","n"))
    combined, reasons = s.merge([a,a],PROFILE)
    assert not reasons and combined["display_score"] == 60
    assert s.merge([a,b],PROFILE)[0] is None
    assert s.merge([a,b,a],PROFILE)[0]["display_score"] == 60
    b = copy.deepcopy(a); b["issues"]=[issue(severity="severe",correction=False)]
    assert s.merge([a,b,a],PROFILE)[0] is None


def test_memberships_and_stable_sort():
    rs=[dict(photo_id=p,total_score=v,score_status="scored",status="final",review_status="reviewed") for p,v in [("b",85),("a",85),("c",84.9)]]
    s.memberships(rs,20)
    assert rs[0]["candidate_memberships"] == ["boutique"]
    assert rs[1]["candidate_memberships"] == ["boutique","best"]
    assert s.best_k(0)==0


def test_scheduler_long_delay_and_congestion_epoch():
    from pic_selecter.llm_judge import RateLimitError, parse_retry_after, retry_delay
    error=RateLimitError("busy"); error.retry_after=600
    assert retry_delay(0,error) >= 600
    assert parse_retry_after(SimpleNamespace(headers={"Retry-After":"600"}))==600
    scheduler_v2._SCOPES.clear()
    assert scheduler_v2.admit("a","m",1,now=1)
    assert scheduler_v2.admit("a","m",2,now=1)
    scheduler_v2.leave("a","m",error,started=1,now=2)
    scheduler_v2.leave("a","m",error,started=1,now=3)
    assert scheduler_v2._SCOPES[("a","*")].congestion==2
    assert not scheduler_v2.admit("a","m",3,now=601)
    scheduler_v2.forget(3)


def test_permanent_errors_not_continuous():
    from pic_selecter.llm_judge import AuthenticationError,LLMJudgeError,RateLimitError
    ctrl=TaskControl("m"); ctrl.rate_limit_retries=0
    assert ctrl.retries_continuously(RateLimitError("busy"))
    assert not ctrl.retries_continuously(AuthenticationError("key"))
    from pic_selecter.llm_judge import RequestConfigurationError
    assert ctrl.retries_continuously(LLMJudgeError("invalid JSON"))
    assert not ctrl.retries_continuously(RequestConfigurationError("bad request"))


def test_pipeline_resume_and_independent_prompts(monkeypatch,tmp_path):
    scheduler_v2._SCOPES.clear()
    path=tmp_path/"photo.jpg"; Image.new("RGB",(30,20),"red").save(path)
    info=SimpleNamespace(path=str(path),companions=[])
    calls=[]; cp={}
    def fake_request(info,model,stage,profile=None,**kw):
        calls.append((stage,model))
        pid=s.photo_id(info.path)
        return (classification(pid) if stage=="classify" else observation(pid,profile["profile_id"], dimension=kw.get("dimension"))), {"model":model}
    monkeypatch.setattr(pipeline,"request",fake_request)
    def checkpoint(k,v): cp[k]=copy.deepcopy(v)
    result=pipeline.score_paths([info],[str(path)],"mock",checkpoint=cp,checkpoint_cb=checkpoint,cache_dir=tmp_path/"cache")
    assert result[str(path)]["total_score"]==60
    assert calls==[("classify","mock")] + [("observe","mock")] * 24
    pipeline.score_paths([info],[str(path)],"mock",checkpoint=cp,checkpoint_cb=checkpoint,cache_dir=tmp_path/"cache")
    assert len(calls)==25
    assert result[str(path)]["review_status"]=="reviewed"


@pytest.mark.parametrize("region", ["[0.22,0.3,0.33,0.45]", " [0, 0, 1, 1] "])
def test_coordinate_strings_are_normalized_without_changing_judgments(region):
    raw = observation(states=("y", "p", "n"))
    raw["observations"][0]["region"] = region
    normalized, diagnostics = c.normalize_observation(raw)
    c.observations({"results":[normalized]}, {"p":"general"})
    assert normalized["observations"][0]["region"] == json.loads(region)
    assert normalized["dimensions"] == raw["dimensions"] and diagnostics
    assert raw["observations"][0]["region"] == region


@pytest.mark.parametrize("region", ["[true,0,1,1]", "[0,0,NaN,1]", "[0,0,Infinity,1]",
    "[-0.1,0,1,1]", "[0.4,0,0.2,1]", "[0,1,1,0]", "[0,0,1]", '["0",0,1,1]', "(0,0,1,1)"])
def test_invalid_coordinate_strings_remain_errors(region):
    raw = observation()
    raw["observations"][0]["region"] = region
    normalized, _ = c.normalize_observation(raw)
    with pytest.raises(c.ContractError, match="无效证据区域"):
        c.observations({"results":[normalized]}, {"p":"general"})


@pytest.mark.parametrize("limitation", [None, "", "  "])
def test_empty_extra_evidence_limitation_is_harmless(limitation):
    raw = observation(states=("y", "p", "n"))
    raw["observations"][0]["limitation"] = limitation
    normalized, diagnostics = c.normalize_observation(raw)
    c.observations({"results":[normalized]}, {"p":"general"})
    assert "limitation" not in normalized["observations"][0] and diagnostics
    assert normalized["dimensions"] == raw["dimensions"]


def test_extra_evidence_limitation_keeps_partial_and_unknown_limits():
    raw = observation(states=("p", "u", "n"))
    for dim in raw["dimensions"]:
        dim["Q2"]["evidence_ids"] = ["e"]
    raw["observations"][0]["limitation"] = "远处人物受遮挡，细节无法确认"
    normalized, diagnostics = c.normalize_observation(raw)
    c.observations({"results":[normalized]}, {"p":"general"})
    assert diagnostics and s.calculate(normalized, PROFILE)["raw_score"] is None
    assert all("远处人物受遮挡" in d[k]["limitation"] for d in normalized["dimensions"] for k in ("Q1", "Q2"))
    raw["dimensions"][0]["Q1"]["state"] = "y"
    normalized, _ = c.normalize_observation(raw)
    with pytest.raises(c.ContractError):
        c.observations({"results":[normalized]}, {"p":"general"})


def test_resume_reports_saved_provisional_scores_before_new_requests(monkeypatch, tmp_path):
    infos = [SimpleNamespace(path=str(tmp_path/f"p-{i}.jpg"), companions=[]) for i in range(3)]
    monkeypatch.setattr(pipeline, "fingerprint", lambda info: info.path)
    fake = mock_pipeline(monkeypatch, [])
    cp, progress, resumed_calls = {}, [], []
    def interrupted(info, model, stage, profile=None, **kw):
        if info is infos[-1] and stage == "observe":
            raise TaskStopped("保存后中断")
        return fake(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", interrupted)
    save = lambda k,v: cp.update({k:copy.deepcopy(v)})
    with pytest.raises(TaskStopped):
        pipeline.score_paths(infos, [i.path for i in infos], "mock", workers=1,
            checkpoint_cb=save, cache_dir=tmp_path/"cache")
    assert sum(bool(st.get("result")) for st in cp["v42_stages"].values()) == 2
    # 同时覆盖崩溃恰好发生在保存观察之后、发布分数之前的情况。
    cp["v42_stages"][infos[0].path].pop("result")
    def continued(info, model, stage, profile=None, **kw):
        assert progress and progress[0][1] == 2
        resumed_calls.append((info.path, stage))
        return fake(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", continued)
    result = pipeline.score_paths(infos, [i.path for i in infos], "mock", checkpoint=cp,
        checkpoint_cb=save, progress_cb=lambda *args: progress.append(args), workers=1, cache_dir=tmp_path/"cache")
    assert progress[0][4]["scoring_progress"] == {"processed":2,"provisional":2,"classified":3,"scored":0,"targets":3,"retrying":0,"waiting_source":0}
    assert {r["path"] for r in progress[0][4]["restored_scores"]} == {i.path for i in infos[:2]}
    assert all(done >= 2 for _, done, _, _, _ in progress)
    assert not any(path in {i.path for i in infos[:2]} and stage == "classify" for path, stage in resumed_calls)
    assert len(result) == 3 and progress[-1][1] == 3


def test_isolated_format_failure_continues_other_photos(monkeypatch, tmp_path):
    infos = [SimpleNamespace(path=str(tmp_path/f"p-{i}.jpg"), companions=[]) for i in range(2)]
    monkeypatch.setattr(pipeline, "fingerprint", lambda info: info.path)
    fake = mock_pipeline(monkeypatch, [])
    calls = []
    monkeypatch.setattr(pipeline.judge, "retry_delay", lambda *a, **kw: 0)
    def request(info, model, stage, profile=None, **kw):
        calls.append((info.path, stage))
        if info is infos[0] and stage == "observe" and kw.get("output_attempt") == 0 and calls.count((info.path, stage)) <= 12:
            raise c.ContractError("缺少维度")
        return fake(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", request)
    control = TaskControl("mock")
    control.on_pause = lambda _: pytest.fail("不应因单张失败暂停")
    result = pipeline.score_paths(infos, [i.path for i in infos], "mock", control=control, workers=1, cache_dir=tmp_path/"cache")
    assert result[infos[0].path]["score_status"] == "scored"
    assert result[infos[1].path]["score_status"] == "scored"
    assert calls.count((infos[0].path, "observe")) in {24, 36}


def test_review_failure_preserves_provisional_and_can_resume(monkeypatch, tmp_path):
    info = SimpleNamespace(path=str(tmp_path/"p.jpg"), companions=[])
    monkeypatch.setattr(pipeline, "fingerprint", lambda info: info.path)
    fake = mock_pipeline(monkeypatch, [])
    calls, cp = [], {}
    monkeypatch.setattr(pipeline.judge, "retry_delay", lambda *a, **kw: 0)
    def request(info, model, stage, profile=None, **kw):
        calls.append(stage)
        if stage == "observe" and 12 < calls.count("observe") <= 24:
            raise c.ContractError("复核结果缺少维度")
        if stage == "observe" and calls.count("observe") == 25:
            raise TaskStopped("取消补评")
        return fake(info, model, stage, profile, **kw)
    monkeypatch.setattr(pipeline, "request", request)
    control = TaskControl("mock")
    control.on_pause = lambda _: pytest.fail("单张复核失败不应暂停")
    save = lambda k,v: cp.update({k:copy.deepcopy(v)})
    with pytest.raises(TaskStopped, match="取消补评"):
        pipeline.score_paths([info], [info.path], "mock", control=control, workers=1,
            checkpoint_cb=save, cache_dir=tmp_path/"cache")
    result = cp["v42_stages"][info.path]["result"]
    assert result["provisional_score"] == 60 and result["total_score"] is None and result["stars"] is None
    assert len(result["rounds"]) == 1 and calls.count("observe") == 25
    assert len(cp["v42_stages"][info.path]["auto_retry"]) == 12
    monkeypatch.setattr(pipeline, "request", fake)
    result = pipeline.score_paths([info], [info.path], "mock", control=control, workers=1,
        checkpoint=cp, checkpoint_cb=save, cache_dir=tmp_path/"cache")[info.path]
    assert result["total_score"] == 60 and len(result["rounds"]) == 2 and not result.get("request_failed")


def session(tmp_path):
    ps=[]
    for name in ("low.jpg","unknown.jpg","high.jpg"):
        p=tmp_path/name; Image.new("RGB",(30,20),"red").save(p); ps.append(str(p))
    scores={ps[0]:dict(evaluation_id="low",score_status="scored",total_score=25,stars=1),
            ps[1]:dict(score_status="disputed",total_score=None,stars=None),
            ps[2]:dict(evaluation_id="high",score_status="scored",total_score=88,stars=4)}
    g=app.GroupState(images=ps,ai_scores=scores,winner=ps[2],losers=[ps[0]])
    state=app.SessionState(folder=str(tmp_path),dry_run=False,tycoon_ai=True,job_id="test",groups=[g])
    return state,ps,g


def test_accept_full_task_idempotent_no_io_or_selection(tmp_path):
    st,ps,g=session(tmp_path); hashes=[ratings.identity(p) for p in ps]
    original=(g.winner,copy.copy(g.losers))
    r=ratings.accept(st,"preserve_manual",[])
    assert len(r["accepted"])==2 and len(r["skipped"])==1
    r=ratings.accept(st,"preserve_manual",[])
    assert len(r["accepted"])==0 and len(r["unchanged"])==2
    assert original==(g.winner,g.losers) and hashes==[ratings.identity(p) for p in ps]


def test_backup_flag_does_not_write_unrated_photo_and_rating_undo(monkeypatch,tmp_path):
    monkeypatch.setattr(ratings,"DATA",tmp_path/"data")
    st,ps,g=session(tmp_path)
    original=[Image.open(p).tobytes() for p in ps]
    ratings.accept(st,"selected_backup",[s.photo_id(ps[1])])
    assert g.ai_scores[ps[1]]["total_score"] is None
    assert g.rating_decisions[ps[1]]["is_backup"] is True
    ratings.accept(st,"preserve_manual",[])
    versions={s.photo_id(p):d["version"] for p,d in g.rating_decisions.items() if "version" in d}
    saved=[]
    result=ratings.write(st,lambda state:saved.append(copy.deepcopy(state)),versions)
    assert len(result["written"])==2 and not result["failed"]
    assert [read_rating(p) for p in ps]==[1,None,4]
    assert not ratings.write(st,lambda st:None,versions)["written"]
    assert len(ratings.undo(st,lambda st:None)["restored"])==2
    assert [read_rating(p) for p in ps]==[None,None,None]
    assert [Image.open(p).tobytes() for p in ps]==original
    assert not g.applied


def test_manual_policy_and_empty_selection(tmp_path):
    st,ps,g=session(tmp_path)
    write_rating(ps[0],5)
    with pytest.raises(ValueError):ratings.accept(st,"selected_backup",[])
    ratings.accept(st,"preserve_manual",[])
    assert g.rating_decisions[ps[0]]["effective_stars"]==5
    ratings.accept(st,"use_ai",[])
    assert g.rating_decisions[ps[0]]["effective_stars"]==1


def test_accept_api_guard_and_persistence(monkeypatch,tmp_path):
    st,ps,g=session(tmp_path)
    monkeypatch.setattr(app,"SESSION",st)
    monkeypatch.setattr(app,"save_state",lambda st:None)
    client=app.app.test_client()
    client.environ_base["HTTP_ORIGIN"]="http://localhost"
    assert client.post("/api/ai_review/scores/accept",json={"job_id":"other"}).status_code==409
    r=client.post("/api/ai_review/scores/accept",json={"job_id":"test"})
    assert r.status_code==200 and len(r.json["accepted"])==2
    serialized=app._group_from_dict(__import__('dataclasses').asdict(g))
    assert serialized.rating_decisions==g.rating_decisions


def test_no_write_with_changed_file_or_decision(monkeypatch,tmp_path):
    monkeypatch.setattr(ratings,"DATA",tmp_path/"data")
    st,ps,g=session(tmp_path)
    ratings.accept(st,"use_ai",[])
    versions={s.photo_id(p):d["version"] for p,d in g.rating_decisions.items()}
    write_rating(ps[0],2)
    result=ratings.write(st,lambda st:None,versions)
    assert len(result["failed"])==1 and len(result["written"])==1 and read_rating(ps[0])==2


def test_prompts_are_complete_and_do_not_include_old_answers():
    assert "D12" in pipeline.section(6)
    assert all(len(pipeline.lens(g))>70 for g in s.GENRES)
    assert "旧分" not in pipeline.section(5)


def test_fixed_template_covers_all_checks_without_preselecting_states():
    template = c.observation_template()
    record = template["results"][0]
    assert set(record) == set(c.OBSERVATION_FIELDS.split())
    assert [d["id"] for d in record["dimensions"]] == list(s.DIMENSIONS)
    for dim in record["dimensions"]:
        assert set(dim) == set(c.DIMENSION_FIELDS.split())
        for key in ("Q1", "Q2", "R"):
            assert set(dim[key]) == set(c.CHECK_FIELDS.split())
            assert dim[key]["state"] not in c.STATES
    record.update(photo_id="p", rubric_id="general")
    with pytest.raises(c.ContractError):
        c.observations(template, {"p":"general"})
    assert c.observation_template()["results"][0]["photo_id"] != "p"


def test_output_schema_binds_request_and_keeps_core_validation():
    schema = c.observation_schema({"photo-a":"general", "photo-b":"portrait"})
    json.dumps(schema, allow_nan=False)
    results_schema = schema["properties"]["results"]
    assert results_schema["minItems"] == results_schema["maxItems"] == 2
    record = results_schema["items"]["properties"]
    assert record["photo_id"]["enum"] == ["photo-a", "photo-b"]
    assert record["rubric_id"]["enum"] == ["general", "portrait"]
    dims = record["dimensions"]
    assert dims["minItems"] == dims["maxItems"] == 12
    assert dims["items"]["properties"]["id"]["enum"] == list(s.DIMENSIONS)
    assert dims["items"]["properties"]["Q1"]["properties"]["state"]["enum"] == list(c.STATES)
    def check_objects(value):
        if isinstance(value, dict):
            if value.get("type") == "object":
                assert value["additionalProperties"] is False
                assert set(value["required"]) == set(value["properties"])
            for child in value.values():
                check_objects(child)
        elif isinstance(value, list):
            for child in value:
                check_objects(child)
    check_objects(schema)
    wrong = observation("photo-a", "portrait")
    with pytest.raises(c.ContractError, match="rubric_id"):
        c.observations({"results":[wrong]}, {"photo-a":"general"})


def test_tolerance_toggle_only_changes_supported_discount():
    obs = observation(); obs["issues"] = [issue()]
    disabled = {**PROFILE, "allow_tolerance": False}
    assert s.calculate(obs, disabled)["tolerance_credit"] == 0
    assert s.calculate(obs, disabled)["raw_score"] == 59.25


@pytest.mark.parametrize("mutate", [lambda o:o.update(photo_id=[]), lambda o:o["dimensions"][0]["Q1"].update(state=[]),
                                    lambda o:o["genre_fit"].update(status={})])
def test_contract_bad_types_are_recoverable(mutate):
    obs = observation(); mutate(obs)
    with pytest.raises(c.ContractError):
        c.observations({"results":[obs]}, {"p":"general"})


@pytest.mark.parametrize("alias,expected", [
    ("center_upper", "top"), ("center_top", "top"), ("center_lower", "bottom"),
    ("center_bottom", "bottom"), ("left_center", "left"), ("right_center", "right"),
    ("left_bottom", "bottom_left"), ("right_top", "top_right"), ("center_center", "center"),
])
def test_unambiguous_region_order_preserves_judgments(alias, expected):
    raw = observation()
    raw["observations"][0]["region"] = alias
    normalized, diagnostics = c.normalize_observation(raw)
    c.observations({"results": [normalized]}, {"p": "general"})
    assert normalized["observations"][0]["region"] == expected and diagnostics
    assert normalized["dimensions"] == raw["dimensions"]
    assert normalized["issues"] == raw["issues"]


@pytest.mark.parametrize("region", ["background", "center_midground", "near_subject"])
def test_ambiguous_region_is_still_rejected(region):
    raw = observation()
    raw["observations"][0]["region"] = region
    normalized, _ = c.normalize_observation(raw)
    with pytest.raises(c.ContractError, match="无效证据区域"):
        c.observations({"results": [normalized]}, {"p": "general"})


@pytest.mark.parametrize("operation,kind", [("global_exposure", "exposure"), ("white_balance", "color")])
def test_irrelevant_correction_numbers_preserve_all_checks_and_defect(operation, kind):
    raw = observation()
    raw["issues"] = [issue(kind=kind)]
    raw["issues"][0]["correction"].update(operation=operation, retained_area_ratio=1, rotation_degrees=0)
    original = copy.deepcopy(raw)
    with pytest.raises(c.ContractError, match="曝光白平衡"):
        c.observations({"results":[raw]}, {"p":"general"})
    normalized, diagnostics = c.normalize_observation(raw)
    valid = c.observations({"results":[normalized]}, {"p":"general"})["p"]
    assert raw == original
    assert valid["dimensions"] == original["dimensions"] and len(valid["dimensions"]) == 12
    assert valid["issues"][0]["impact"] == original["issues"][0]["impact"]
    assert valid["issues"][0]["correction"]["retained_area_ratio"] is None
    assert valid["issues"][0]["correction"]["rotation_degrees"] is None
    assert len(diagnostics) == 2 and all(x["action"] == "normalized" for x in diagnostics)
    assert s.calculate(valid, PROFILE)["current_score"] == s.calculate(original, PROFILE)["current_score"]
    assert c.normalize_observation(valid) == (valid, [])


@pytest.mark.parametrize("mutate", [
    lambda c:c.update(evidence_ids=["another-photo"]), lambda c:c.update(operation="repair"),
    lambda c:c.update(preserves_core="true"), lambda c:c.update(retained_area_ratio="95%"),
    lambda c:c.update(rotation_degrees=[]), lambda c:c.pop("rotation_degrees"),
    lambda c:c.update(operation="minor_rotation", rotation_degrees=None),
    lambda c:c.update(operation="global_exposure", retained_area_ratio=True),
])
def test_invalid_optional_suggestion_keeps_full_defect_penalty(mutate):
    raw = observation(); raw["issues"] = [issue()]
    mutate(raw["issues"][0]["correction"])
    normalized, diagnostics = c.normalize_observation(raw)
    c.observations({"results":[normalized]}, {"p":"general"})
    assert normalized["issues"] == [{**raw["issues"][0], "correction":None}]
    assert diagnostics[0]["path"] == "issues[0].correction" and diagnostics[0]["action"] == "discarded"
    calc = s.calculate(normalized, PROFILE)
    assert calc["tolerance_credit"] == 0 and calc["raw_score"] == 59.25
    assert calc["current_score"] == 59.25


def test_missing_suggestion_is_recorded_but_missing_core_evidence_is_rejected():
    raw = observation(); raw["issues"] = [issue()]
    del raw["issues"][0]["correction"]
    normalized, diagnostics = c.normalize_observation(raw)
    c.observations({"results":[normalized]}, {"p":"general"})
    assert normalized["issues"][0]["correction"] is None and diagnostics
    raw["issues"][0]["evidence_ids"] = ["unknown"]
    normalized, _ = c.normalize_observation(raw)
    with pytest.raises(c.ContractError, match="证据不存在"):
        c.observations({"results":[normalized]}, {"p":"general"})


@pytest.mark.parametrize("region,expected", [("Top-Left", "top_left"), ("bottom right", "bottom_right"),
    ("全图", "whole"), (" 中央 ", "center"), ("center_right", "right"), ("Upper Center", "top"),
    ([.1,.2,.7,.8], [.1,.2,.7,.8])])
def test_only_explicit_region_aliases_are_normalized(region, expected):
    raw = observation(); raw["observations"][0]["region"] = region
    normalized, _ = c.normalize_observation(raw)
    c.observations({"results":[normalized]}, {"p":"general"})
    assert normalized["observations"][0]["region"] == expected


@pytest.mark.parametrize("region", ["人物附近", "left-ish", [.7,.2,.1,.8], [10,20,70,80]])
def test_ambiguous_regions_do_not_get_guessed_or_scored(region):
    raw = observation(); raw["observations"][0]["region"] = region
    normalized, _ = c.normalize_observation(raw)
    with pytest.raises(c.ContractError, match=r"observations\[0\].region"):
        c.observations({"results":[normalized]}, {"p":"general"})


def test_response_audit_and_mixed_batch_keep_valid_photo(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "DATA", tmp_path / "data")
    monkeypatch.setattr(pipeline.judge, "_client", lambda: object())
    secret = "private-key-for-contract-audit-test"
    monkeypatch.setattr(pipeline.judge, "active_config", lambda: {"api_key":secret})
    infos, observations = [], []
    for index in range(2):
        path = tmp_path / f"{index}.jpg"; Image.new("RGB", (30,20)).save(path)
        infos.append(SimpleNamespace(path=str(path), companions=[]))
        observations.append(observation(s.photo_id(str(path)), PROFILE["profile_id"]))
    observations[0]["issues"] = [issue()]
    observations[0]["issues"][0]["correction"]["rotation_degrees"] = "bad"
    observations[0]["observations"][0]["description"] += secret + " data:image/png;base64,AAAA"
    observations[1]["observations"][0]["region"] = "无法定位"
    content = json.dumps({"results":observations})
    def transport(*args, **kwargs):
        pipeline.llm_runtime.LOCAL.last_response = {"finish_reason":"stop", "request_id":"r-test"}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    monkeypatch.setattr(pipeline.judge, "_chat_once_request", transport)
    values, meta = pipeline.request_batch(infos, "mock", "observe", [PROFILE,PROFILE])
    good, bad = (s.photo_id(i.path) for i in infos)
    assert len(values[good]["dimensions"]) == 12 and values[good]["issues"][0]["correction"] is None
    assert isinstance(values[bad], c.ContractError) and "observations[0].region" in str(values[bad])
    audit_path = Path(meta["contract_audit_path"])
    assert values[bad].audit_path == str(audit_path)
    saved = audit_path.read_text()
    assert secret not in saved and "data:image" not in saved
    assert audit_path.stat().st_mode & 0o777 == 0o600
    audit = json.loads(saved)
    assert audit["raw_response"] and audit["normalized_results"][good]["issues"][0]["correction"] is None
    assert audit["diagnostics"][good][0]["action"] == "discarded" and bad in audit["errors"]
    assert meta["contract_diagnostics"][good] == audit["diagnostics"][good]


def test_audit_failure_does_not_discard_valid_response(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "DATA", tmp_path / "data")
    path = tmp_path / "a.jpg"; Image.new("RGB", (30,20)).save(path)
    pid = s.photo_id(str(path))
    monkeypatch.setattr(pipeline.judge, "_client", lambda: object())
    def transport(*args, **kwargs):
        pipeline.llm_runtime.LOCAL.last_response = {"finish_reason":"stop"}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"results":[classification(pid)]})))])
    monkeypatch.setattr(pipeline.judge, "_chat_once_request", transport)
    def cannot_write(*args):
        raise OSError("disk full")
    monkeypatch.setattr(pipeline, "atomic", cannot_write)
    values, meta = pipeline.request_batch([SimpleNamespace(path=str(path),companions=[])], "mock", "classify", [None])
    assert values[pid]["photo_id"] == pid and "审计保存失败" in meta["contract_audit_error"]


def mock_pipeline(monkeypatch, calls):
    def fake(info, model, stage, profile=None, **kwargs):
        calls.append((info.path, model, stage))
        pid = s.photo_id(info.path)
        return (classification(pid) if stage == "classify" else observation(pid, profile["profile_id"], dimension=kwargs.get("dimension"))), {}
    monkeypatch.setattr(pipeline, "request", fake)
    return fake


def test_fixed_contract_resumes_saved_classification_and_persists_diagnostics(monkeypatch, tmp_path):
    path = tmp_path / "saved.jpg"; Image.new("RGB", (30,20)).save(path)
    info = SimpleNamespace(path=str(path),companions=[])
    real_request = pipeline.request
    cp, calls = {}, []
    def save(key, value):
        cp[key] = copy.deepcopy(value)
    def interrupted(info, model, stage, profile=None, **kwargs):
        if stage == "observe":
            raise TaskStopped("原任务已取消")
        return classification(s.photo_id(info.path)), {}
    monkeypatch.setattr(pipeline, "request", interrupted)
    with pytest.raises(TaskStopped):
        pipeline.score_paths([info], [str(path)], "mock", checkpoint_cb=save, cache_dir=tmp_path/"cache", workers=1)
    old_classifications = copy.deepcopy(cp["v42_stages"][str(path)]["classifications"])
    monkeypatch.setattr(pipeline, "request", real_request)
    monkeypatch.setattr(pipeline, "DATA", tmp_path / "data")
    monkeypatch.setattr(pipeline.judge, "_client", lambda: object())
    def transport(client, model, messages, **kwargs):
        calls.append(kwargs["task_type"])
        dimension = kwargs["response_schema"]["properties"]["results"]["items"]["properties"]["dimensions"]["items"]["properties"]["id"]["enum"][0]
        raw = observation(s.photo_id(str(path)), "portrait", states=("y","p","p"), dimension=dimension)
        if dimension == "D4":
            raw["issues"] = [issue(dim=dimension)]
            raw["issues"][0]["correction"]["rotation_degrees"] = "bad"
        pipeline.llm_runtime.LOCAL.last_response = {"finish_reason":"stop"}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"results":[raw]})))])
    monkeypatch.setattr(pipeline.judge, "_chat_once_request", transport)
    result = pipeline.score_paths([info], [str(path)], "mock", checkpoint=cp, checkpoint_cb=save, cache_dir=tmp_path/"cache", workers=1)
    assert calls == ["observation_v42"] * 24
    record = result[str(path)]
    assert record["score_status"] == "scored" and record["review_status"] == "reviewed" and record["total_score"] > 0
    assert all(r["issues"][0]["correction"] is None for r in record["rounds"])
    assert cp["v42_stages"][str(path)]["classifications"] == old_classifications
    metas = [meta for meta in cp["v42_stages"][str(path)]["request_meta"] if meta.get("dimension") == "D4"]
    assert len(metas) == 2
    assert all(meta["contract_diagnostics"] and Path(meta["contract_audit_path"]).is_file() for meta in metas)


def test_isolated_core_failure_audit_is_saved_without_pausing(monkeypatch, tmp_path):
    path = tmp_path / "bad.jpg"; Image.new("RGB", (30,20)).save(path)
    info = SimpleNamespace(path=str(path),companions=[])
    cp, calls = {}, []
    monkeypatch.setattr(pipeline, "DATA", tmp_path / "data")
    monkeypatch.setattr(pipeline.judge, "_client", lambda: object())
    monkeypatch.setattr(pipeline.judge, "retry_delay", lambda *a, **kw: 0)
    def transport(client, model, messages, **kwargs):
        calls.append(kwargs["task_type"])
        if len(calls) == 14:
            raise TaskStopped("取消补评")
        pid = s.photo_id(str(path))
        dimension = None if kwargs["task_type"] == "classification_v42" else kwargs["response_schema"]["properties"]["results"]["items"]["properties"]["dimensions"]["items"]["properties"]["id"]["enum"][0]
        raw = classification(pid) if dimension is None else observation(pid,"portrait", dimension=dimension)
        if "observations" in raw:
            raw["observations"][0]["region"] = "人物附近"
        pipeline.llm_runtime.LOCAL.last_response = {"finish_reason":"stop"}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"results":[raw]})))])
    monkeypatch.setattr(pipeline.judge, "_chat_once_request", transport)
    control = TaskControl("mock"); control.rate_limit_retries = 0
    control.on_pause = lambda reason: pytest.fail("单张格式错误不应暂停任务")
    with pytest.raises(TaskStopped, match="取消补评"):
        pipeline.score_paths([info], [str(path)], "mock", control=control, workers=1,
            checkpoint_cb=lambda k,v:cp.update({k:copy.deepcopy(v)}), cache_dir=tmp_path/"cache")
    state = cp["v42_stages"][str(path)]
    invalid = state["last_invalid_response"]
    audit = json.loads(Path(invalid["audit_path"]).read_text())
    assert audit["raw_response"] and audit["errors"] and not state.get("rounds")
    assert invalid["attempt"] == 1 and "observations[0].region" in invalid["reason"]
    assert not state.get("result") and len(state["auto_retry"]) == 12
    assert calls == ["classification_v42"] + ["observation_v42"] * 13


def test_truncation_is_retried_automatically_without_a_pause(monkeypatch, tmp_path):
    infos = [SimpleNamespace(path=str(tmp_path/f"photo-{i}.jpg"), companions=[]) for i in range(3)]
    path = Path(infos[-1].path)
    monkeypatch.setattr(pipeline, "fingerprint", lambda info: info.path)
    cp, calls, progress = {}, [], []
    fake = mock_pipeline(monkeypatch, [])
    control = TaskControl("old")
    control.on_pause = lambda reason: pytest.fail("格式异常应自动补评")
    monkeypatch.setattr(pipeline.judge, "retry_delay", lambda *a, **kw: 0)
    failed_once = set()

    def request(info, model, stage, profile=None, **kw):
        calls.append((model, stage, kw.get("output_attempt")))
        key = (info.path, kw.get("dimension"))
        if stage == "observe" and key not in failed_once:
            failed_once.add(key)
            raise c.ContractError("输出额度耗尽或响应为空，未计分")
        return fake(info, model, stage, profile, **kw)

    monkeypatch.setattr(pipeline, "request", request)
    result = pipeline.score_paths(infos, [i.path for i in infos], "old", control=control,
        checkpoint_cb=lambda k, v: cp.update({k:copy.deepcopy(v)}),
        progress_cb=lambda *args: progress.append(args), cache_dir=tmp_path / "cache", workers=1)
    assert not control.paused
    assert all(result[i.path]["score_status"] == "scored" for i in infos)
    assert any(attempt == 1 for _, stage, attempt in calls if stage == "observe")
    assert all(not state.get("auto_retry") for state in cp["v42_stages"].values())
    assert progress[0][0] == "scoring" and progress[0][1] == 0
    assert any("正在观察评分" in event[3] and event[4]["scoring_progress"]["scored"] == 0 for event in progress)
    assert progress[-1][4]["scoring_progress"]["scored"] == 3


def test_incomplete_output_without_interactive_control_keeps_retrying_until_cancelled(monkeypatch, tmp_path):
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (30, 20)).save(path)
    info = SimpleNamespace(path=str(path), companions=[])
    fake = mock_pipeline(monkeypatch, [])
    attempts = []
    monkeypatch.setattr(pipeline.judge, "retry_delay", lambda *a, **kw: 0)

    def request(info, model, stage, profile=None, **kw):
        if stage == "observe":
            attempts.append(kw["output_attempt"])
            if len(attempts) == 26:
                raise TaskStopped("取消补评")
            raise c.ContractError("缺少维度")
        return fake(info, model, stage, profile, **kw)

    monkeypatch.setattr(pipeline, "request", request)
    with pytest.raises(TaskStopped, match="取消补评"):
        pipeline.score_paths([info], [str(path)], "mock", cache_dir=tmp_path / "cache")
    assert attempts == [0] * 12 + [1] * 12 + [2] * 2


def test_real_request_uses_larger_budget_and_preserves_contract(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "DATA", tmp_path / "data")
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (30, 20)).save(path)
    info = SimpleNamespace(path=str(path), companions=[])
    seen = []
    monkeypatch.setattr(pipeline.judge, "_client", lambda: object())

    def transport(client, model, messages, **kwargs):
        seen.append((messages, kwargs))
        pipeline.llm_runtime.LOCAL.last_response = {"model":model, "finish_reason":"stop"}
        content = json.dumps({"results":[observation(s.photo_id(str(path)), PROFILE["profile_id"])]})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(pipeline.judge, "_chat_once_request", transport)
    for attempt in (0, 1):
        values, _ = pipeline.request_batch([info], "mock", "observe", [PROFILE], output_attempt=attempt, retry_reason="无效证据区域")
        assert len(values[s.photo_id(str(path))]["dimensions"]) == 12
    assert [kwargs["base_max_tokens"] for _, kwargs in seen] == [12000, 24000]
    assert "上次输出未通过" not in seen[0][0][1]["content"][0]["text"]
    assert "上次输出未通过" in seen[1][0][1]["content"][0]["text"]
    prompt = seen[1][0][1]["content"][0]["text"]
    assert "上次具体格式错误" in prompt and "无效证据区域" in prompt
    for value in pipeline.contract.REGIONS | pipeline.contract.KINDS | pipeline.contract.OPERATIONS:
        assert json.dumps(value) in prompt
    assert "0≤x1<x2≤1" in prompt and "0≤y1<y2≤1" in prompt
    assert json.dumps(c.CORRECTION_RULES, ensure_ascii=False) in prompt
    for example in c.observation_rules()["issues.correction.examples"]:
        c.correction(example, {"实际证据ID"})
        assert json.dumps(example, ensure_ascii=False) not in prompt
    assert "固定输出模板" in prompt and "不得增加_note" in prompt
    assert prompt.count(json.dumps(c.observation_template(), ensure_ascii=False, separators=(",", ":"))) == 1
    assert "看不清用u" in prompt and "correction=null" in prompt
    assert all(kwargs["response_schema"] == c.observation_schema({s.photo_id(str(path)):PROFILE["profile_id"]})
               for _, kwargs in seen)


def test_invalid_photos_leave_a_saved_retry_queue_without_pausing_large_task(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline.judge, "retry_delay", lambda *a, **kw: 0)
    infos = [SimpleNamespace(path=str(tmp_path / f"photo-{i}.jpg"), companions=[]) for i in range(100)]
    monkeypatch.setattr(pipeline, "fingerprint", lambda info: info.path)
    calls, cp, pauses = [], {}, []
    fake = mock_pipeline(monkeypatch, [])
    control = TaskControl("mock")
    control.rate_limit_retries = 0

    def pause(reason):
        pauses.append(reason)
        pytest.fail("不应弹出格式错误暂停框")

    control.on_pause = pause

    def request(info, model, stage, profile=None, **kw):
        calls.append((info.path, stage, kw.get("output_attempt")))
        if len(calls) == 60:
            raise TaskStopped("取消自动补评")
        if stage == "observe":
            raise c.ContractError("无效证据区域")
        return fake(info, model, stage, profile, **kw)

    monkeypatch.setattr(pipeline, "request", request)
    with pytest.raises(TaskStopped, match="取消自动补评"):
        pipeline.score_paths(infos, [i.path for i in infos], "mock", control=control, workers=1,
            checkpoint_cb=lambda k, v: cp.update({k:copy.deepcopy(v)}), cache_dir=tmp_path / "cache")
    assert not pauses and not control.paused
    assert calls[:3] == [(infos[0].path, "classify", 0), (infos[0].path, "observe", 0), (infos[0].path, "observe", 0)]
    assert sum(bool(state.get("auto_retry")) for state in cp["v42_stages"].values()) >= 3
    assert not any(state.get("result", {}).get("score_status") == "failed" for state in cp["v42_stages"].values())


def test_cross_photo_invalid_response_streak_keeps_scoring_without_a_popup(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline.judge, "retry_delay", lambda *a, **kw: 0)
    infos = [SimpleNamespace(path=str(tmp_path / f"photo-{i}.jpg"), companions=[]) for i in range(9)]
    monkeypatch.setattr(pipeline, "fingerprint", lambda info: info.path)
    seen, pauses = [], []
    control = TaskControl("mock")
    control.rate_limit_retries = 0

    def pause(reason):
        pauses.append(reason)
        pytest.fail("连续格式错误应穿插补评")

    control.on_pause = pause

    def batch(items, model, stage, profiles, **kw):
        seen.append((stage, len(items)))
        if len(seen) == 30:
            raise TaskStopped("取消自动补评")
        return {s.photo_id(i.path):classification(s.photo_id(i.path)) if stage == "classify" else c.ContractError("无效证据区域") for i in items}, {}

    monkeypatch.setattr(pipeline, "request_batch", batch)
    def single(info, model, stage, profile=None, **kw):
        value = batch([info], model, stage, [profile], **kw)[0][s.photo_id(info.path)]
        if isinstance(value, BaseException):
            raise value
        return value, {}
    monkeypatch.setattr(pipeline, "request", single)
    with pytest.raises(TaskStopped, match="取消自动补评"):
        pipeline.score_paths(infos, [i.path for i in infos], "mock", control=control, workers=1,
            granularity="grid_3x3", cache_dir=tmp_path / "cache")
    assert not pauses and not control.paused
    assert seen[0] == ("classify", 9)
    assert len(seen) == 30 and all(stage == "observe" for stage, _ in seen[1:])
    assert seen[1] == ("observe", 9)
    assert any(size < 9 for _, size in seen[2:])


def test_scheduler_priority_selects_ready_retry_before_existing_fresh_items():
    calls = []
    def work(item):
        calls.append(item)
        return item
    def advance(item, result):
        return ["retry"] if item == "first" else []
    scheduler_v2.run(["first", "fresh1", "fresh2"], work, advance, model="mock", workers=1,
        priority_fn=lambda item: 0 if item == "retry" else 1)
    assert calls == ["first", "retry", "fresh1", "fresh2"]


def test_real_request_rejects_length_even_with_parseable_json(monkeypatch, tmp_path):
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (30, 20)).save(path)
    info = SimpleNamespace(path=str(path), companions=[])
    monkeypatch.setattr(pipeline.judge, "_client", lambda: object())

    def transport(*args, **kwargs):
        pipeline.llm_runtime.LOCAL.last_response = {"finish_reason":"length"}
        content = json.dumps({"results":[classification(s.photo_id(str(path)))]})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(pipeline.judge, "_chat_once_request", transport)
    with pytest.raises(c.ContractError, match="输出额度耗尽"):
        pipeline.request_batch([info], "mock", "classify", [None])


@pytest.mark.parametrize("content", ["我无法返回JSON", "{\"results\":", ""])
def test_real_request_non_json_is_a_bounded_contract_failure(monkeypatch, tmp_path, content):
    path = tmp_path / "photo.jpg"
    Image.new("RGB", (30, 20)).save(path)
    info = SimpleNamespace(path=str(path), companions=[])
    monkeypatch.setattr(pipeline.judge, "_client", lambda: object())
    def transport(*args, **kwargs):
        pipeline.llm_runtime.LOCAL.last_response = {"finish_reason":"stop"}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    monkeypatch.setattr(pipeline.judge, "_chat_once_request", transport)
    with pytest.raises((c.ContractError, ValueError)):
        pipeline.request_batch([info], "mock", "classify", [None])


def test_resume_classification_review_and_model_switch(monkeypatch, tmp_path):
    p=tmp_path/"a.jpg"; Image.new("RGB",(20,20)).save(p)
    info=SimpleNamespace(path=str(p),companions=[]); calls=[]; cp={}
    fake=mock_pipeline(monkeypatch,calls)
    ctrl=TaskControl("old")
    def request(info,model,stage,profile=None,**kw):
        value, meta=fake(info,model,stage,profile,**kw)
        if model=="old" and stage=="observe" and sum(m=="old" and st=="observe" for _,m,st in calls)==2:
            ctrl.model="new"
        return value,meta
    monkeypatch.setattr(pipeline,"request",request)
    result=pipeline.score_paths([info],[str(p)],"old",control=ctrl,checkpoint_cb=lambda k,v:cp.update({k:copy.deepcopy(v)}),cache_dir=tmp_path/"cache")
    record=result[str(p)]
    assert record["model"]=="new" and record["score_status"]=="scored"
    assert sum(m=="new" and stage=="observe" for _,m,stage in calls)==24
    # 分类复核已经完成的合法轮次不能重发。
    state=cp["v42_stages"][str(p)]
    uncertain=classification(s.photo_id(str(p))); uncertain["relation"]="uncertain"
    state.update(classifications=[uncertain],rounds=[])
    state.pop("profile"); state.pop("result")
    pipeline.atomic(tmp_path/"cache"/(state["cache_key"]+".json"),state)
    calls.clear()
    pipeline.score_paths([info],[str(p)],"new",checkpoint=cp,cache_dir=tmp_path/"cache")
    assert sum(stage=="classify" for _,_,stage in calls)==1


def test_model_switch_preserves_formal_but_changed_file_rescores(monkeypatch,tmp_path):
    p=tmp_path/"a.jpg"; Image.new("RGB",(20,20)).save(p)
    info=SimpleNamespace(path=str(p),companions=[]); calls=[]; cp={}
    mock_pipeline(monkeypatch,calls)
    save=lambda k,v:cp.update({k:copy.deepcopy(v)})
    first=pipeline.score_paths([info],[str(p)],"one",checkpoint_cb=save,cache_dir=tmp_path/"cache")
    original=first[str(p)]["evaluation_id"]
    calls.clear()
    second=pipeline.score_paths([info],[str(p)],"two",checkpoint=cp,checkpoint_cb=save,cache_dir=tmp_path/"cache")
    assert not calls and second[str(p)]["evaluation_id"]==original and second[str(p)]["model"]=="one"
    Image.new("RGB",(20,20),"red").save(p)
    third=pipeline.score_paths([info],[str(p)],"two",checkpoint=cp,cache_dir=tmp_path/"cache")
    assert calls and third[str(p)]["evaluation_id"]!=original and third[str(p)]["model"]=="two"


def test_cancelled_resume_model_change_reuses_successful_classification(monkeypatch,tmp_path):
    p=tmp_path/"a.jpg"; Image.new("RGB",(20,20)).save(p)
    info=SimpleNamespace(path=str(p),companions=[]); calls=[]; cp={}
    fake=mock_pipeline(monkeypatch,calls)
    def interrupted(info,model,stage,profile=None,**kw):
        if stage=="observe":
            raise TaskStopped("用户取消")
        return fake(info,model,stage,profile,**kw)
    monkeypatch.setattr(pipeline,"request",interrupted)
    save=lambda k,v:cp.update({k:copy.deepcopy(v)})
    with pytest.raises(TaskStopped):
        pipeline.score_paths([info],[str(p)],"old",checkpoint_cb=save,cache_dir=tmp_path/"cache")
    assert len(cp["v42_stages"][str(p)]["classifications"])==1
    calls.clear()
    cp["resume_successful_stages"]=True
    monkeypatch.setattr(pipeline,"request",fake)
    result=pipeline.score_paths([info],[str(p)],"new",checkpoint=cp,checkpoint_cb=save,cache_dir=tmp_path/"cache")
    assert calls and all(stage!="classify" for _,_,stage in calls)
    assert result[str(p)]["score_status"]=="scored"
    assert result[str(p)]["source_models"]==["old","new"]


@pytest.mark.parametrize("legacy", [False, True])
def test_provider_transfer_preserves_formal_scores_and_classifications(monkeypatch, tmp_path, legacy):
    infos=[]
    for name in ("complete", "unfinished"):
        p=tmp_path/(name+".jpg"); Image.new("RGB",(20,20)).save(p)
        infos.append(SimpleNamespace(path=str(p),companions=[],phash="fixed"))
    calls=[]; cp={}; fake=mock_pipeline(monkeypatch,calls)
    old_config={"provider":"custom","base_url":"https://old.invalid/v1","api_key":"old-offline-key"}
    new_config={"provider":"custom","base_url":"https://new.invalid/v1","api_key":"new-offline-key"}
    settings={"engine":"tycoon","provider":old_config["provider"],"base_url":old_config["base_url"],"model":"old-model"}
    save=lambda k,v:cp.update({k:copy.deepcopy(v)})
    from pic_selecter import llm_judge
    token=llm_judge.set_task_config(old_config)
    try:
        first=pipeline.score_paths(infos,[infos[0].path],"old-model",checkpoint_cb=save,cache_dir=tmp_path/"cache")
        def interrupted(info,model,stage,profile=None,**kwargs):
            if stage=="observe":
                raise TaskStopped("用户取消")
            return fake(info,model,stage,profile,**kwargs)
        monkeypatch.setattr(pipeline,"request",interrupted)
        with pytest.raises(TaskStopped):
            pipeline.score_paths(infos,[infos[1].path],"old-model",checkpoint=cp,checkpoint_cb=save,cache_dir=tmp_path/"cache")
        if legacy:
            for stage in cp["v42_stages"].values():
                for field in ("content_key", "provider", "base_url"):
                    stage.pop(field, None)
                for meta in stage["request_meta"]:
                    meta.pop("provider", None); meta.pop("base_url", None)
        app.save_ai_checkpoint(str(tmp_path),settings,infos,cp,job_id="transfer-job")
    finally:
        llm_judge.reset_task_config(token)
    target={**settings,"base_url":new_config["base_url"],"model":"new-model"}
    assert app.load_ai_checkpoint(str(tmp_path),target,infos,job_id="transfer-job") is None
    checkpoint=app.load_ai_checkpoint(str(tmp_path),target,infos,job_id="transfer-job",source_config=settings)
    checkpoint["resume_successful_stages"]=True
    calls.clear(); monkeypatch.setattr(pipeline,"request",fake)
    token=llm_judge.set_task_config(new_config)
    try:
        result=pipeline.score_paths(infos,[i.path for i in infos],"new-model",checkpoint=checkpoint,checkpoint_cb=save,cache_dir=tmp_path/"cache")
    finally:
        llm_judge.reset_task_config(token)
    assert result[infos[0].path]["evaluation_id"]==first[infos[0].path]["evaluation_id"]
    assert result[infos[0].path]["model"]=="old-model"
    assert result[infos[0].path]["request_meta"][0]["base_url"]==old_config["base_url"]
    assert all(path==infos[1].path and model=="new-model" and stage=="observe" for path,model,stage in calls)
    assert result[infos[1].path]["score_status"]=="scored"
    assert result[infos[1].path]["request_meta"][-1]["base_url"]==new_config["base_url"]


def test_switch_before_review_restarts_observations_with_one_new_model(monkeypatch,tmp_path):
    p=tmp_path/"a.jpg"; Image.new("RGB",(20,20)).save(p)
    info=SimpleNamespace(path=str(p),companions=[]); calls=[]; cp={}
    fake=mock_pipeline(monkeypatch,calls)
    def interrupted(info,model,stage,profile=None,**kwargs):
        if stage=="observe" and sum(st=="observe" for _,_,st in calls) >= 12:
            raise TaskStopped("复核前取消")
        return fake(info,model,stage,profile,**kwargs)
    save=lambda k,v:cp.update({k:copy.deepcopy(v)})
    monkeypatch.setattr(pipeline,"request",interrupted)
    with pytest.raises(TaskStopped):
        pipeline.score_paths([info],[str(p)],"old",checkpoint_cb=save,cache_dir=tmp_path/"cache")
    assert len(cp["v42_stages"][str(p)]["rounds"])==1
    cp["resume_successful_stages"]=True
    calls.clear(); monkeypatch.setattr(pipeline,"request",fake)
    result=pipeline.score_paths([info],[str(p)],"new",checkpoint=cp,checkpoint_cb=save,cache_dir=tmp_path/"cache")
    assert len(calls)==24 and all(model=="new" and stage=="observe" for _,model,stage in calls)
    assert result[str(p)]["model"]=="new" and len(result[str(p)]["rounds"])==2
    assert len(cp["v42_stages"][str(p)]["previous_evaluations"][-1]["rounds"])==1


def test_batch_classification_and_dimensions_without_repeating_photos(monkeypatch,tmp_path):
    infos=[]
    for name in ("a","b","c"):
        p=tmp_path/(name+".jpg"); Image.new("RGB",(20,20)).save(p)
        infos.append(SimpleNamespace(path=str(p),companions=[]))
    calls=[]; fake=mock_pipeline(monkeypatch,calls); batches=[]
    def batch(infos,model,stage,profiles,**kw):
        batches.append((stage,[i.path for i in infos]))
        values={s.photo_id(i.path):fake(i,model,stage,p,**kw)[0] for i,p in zip(infos,profiles)}
        return values,{}
    monkeypatch.setattr(pipeline,"request_batch",batch)
    result=pipeline.score_paths(infos,[i.path for i in infos],"mock",granularity="grid_3x3",cache_dir=tmp_path/"cache")
    assert len(result)==3 and all(r["score_status"]=="scored" for r in result.values())
    assert any(stage=="classify" and len(paths)==3 for stage,paths in batches)
    assert any(stage == "observe" and len(paths) == 3 for stage, paths in batches)
    for info in infos:
        expected=len(result[info.path]["rounds"])*12
        assert sum(path==info.path and stage=="observe" for path,_,stage in calls)==expected


def test_local_resume_does_not_consume_rpm():
    seen=[]
    scheduler_v2.run(["resume"],lambda _:"saved",lambda item,result:seen.append(result),model="mock",local_fn=lambda _:True)
    assert seen==["saved"] and not scheduler_v2._SCOPES


def test_transient_retry_releases_single_worker(monkeypatch):
    from pic_selecter import llm_judge
    order=[]
    def work(item):
        order.append(item)
        if item=="a" and order.count("a")==1:
            error=llm_judge.LLMJudgeError("timeout"); error.transient=True
            raise error
        return item
    monkeypatch.setattr(llm_judge,"retry_delay",lambda *a,**kw:.25)
    scheduler_v2.run(["a","b"],work,lambda *args:[],model="mock",workers=1)
    assert order==["a","b","a"]


def test_shared_request_subscribers_do_not_spend_quota(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from pic_selecter import task_statistics, api_budget
    started,finish,subscribed=threading.Event(),threading.Event(),threading.Event()
    results,events,calls=[],[],[]
    monkeypatch.setattr(scheduler_v2,"account_identity",lambda:"account")
    def event(*args):
        events.append(args)
        if len(events)==2: subscribed.set()
    monkeypatch.setattr(task_statistics,"scheduler_event",event)
    def work(_):
        calls.append(1); started.set(); assert finish.wait(5); return "success"
    def run(fn):
        scheduler_v2.run(["x"],fn,lambda _,v:results.append(v),model="mock",key_fn=lambda _:"same")
    with ThreadPoolExecutor(max_workers=3) as pool:
        owner=pool.submit(run,work)
        try:
            assert started.wait(2)
            counts={key:scope.active for key,scope in scheduler_v2._SCOPES.items()}
            a=pool.submit(run,lambda _:pytest.fail("重复请求")); b=pool.submit(run,lambda _:pytest.fail("重复请求"))
            assert subscribed.wait(2)
            assert {key:scope.active for key,scope in scheduler_v2._SCOPES.items()}==counts
            with api_budget._connect() as db:
                assert db.execute("SELECT COUNT(*) FROM leases").fetchone()[0]==1
        finally: finish.set()
        owner.result(3); a.result(3); b.result(3)
    assert results==["success"]*3 and calls==[1]


def test_companion_external_edit_blocks_only_that_photo(monkeypatch,tmp_path):
    monkeypatch.setattr(ratings,"DATA",tmp_path/"data")
    st,ps,g=session(tmp_path)
    companion=tmp_path/"low.RAW"; companion.write_bytes(b"raw")
    st.companions[ps[0]]=[str(companion)]
    ratings.accept(st,"use_ai",[])
    companion.with_suffix(".xmp").write_text("external edit")
    versions={s.photo_id(p):d["version"] for p,d in g.rating_decisions.items()}
    result=ratings.write(st,lambda _:None,versions)
    assert len(result["failed"])==1 and len(result["written"])==1
    assert companion.with_suffix(".xmp").read_text()=="external edit"


def test_sidecar_preserves_other_metadata_and_rating_undo(monkeypatch,tmp_path):
    from pic_selecter.rater import xmp_packet
    monkeypatch.setattr(ratings,"DATA",tmp_path/"data")
    st,ps,g=session(tmp_path)
    raw=tmp_path/"low.RAW"; raw.write_bytes(b"original RAW data")
    st.companions[ps[0]]=[str(raw)]
    side=raw.with_suffix(".xmp")
    packet=xmp_packet(2).replace('rdf:about=""','rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/" dc:title="untouched"')
    side.write_text(packet)
    ratings.accept(st,"use_ai",[])
    versions={s.photo_id(p):d["version"] for p,d in g.rating_decisions.items()}
    assert not ratings.write(st,lambda _:None,versions)["failed"]
    assert 'dc:title="untouched"' in side.read_text() and read_rating(raw)==1
    assert not ratings.undo(st,lambda _:None)["failed"]
    assert 'dc:title="untouched"' in side.read_text() and read_rating(raw)==2
    assert raw.read_bytes()==b"original RAW data"


def test_legacy_active_overlap_blocks_write(monkeypatch,tmp_path):
    from pic_selecter import edition
    st,ps,g=session(tmp_path)
    registry=tmp_path/"legacy.json"
    monkeypatch.setattr(edition,"LEGACY_REGISTRY",registry)
    registry.write_text(json.dumps({"jobs":[{"folder":str(tmp_path.parent),"status":"hashing"}]}))
    with pytest.raises(ValueError,match="1.0"):
        ratings.write(st,lambda _:None,{})
    registry.write_text(json.dumps({"jobs":[{"folder":str(tmp_path),"status":"done(ai-review)"}]}))
    edition.assert_no_legacy_conflict(tmp_path)


def test_streaming_picks_release_scoring_before_last_pick(monkeypatch,tmp_path):
    import threading
    from pic_selecter import tycoon_pipeline as tycoon
    infos=[]
    for name in ("single","a","b"):
        p=tmp_path/(name+".jpg"); Image.new("RGB",(20,20)).save(p)
        infos.append(SimpleNamespace(path=str(p),companions=[],timestamp=0,mtime=0))
    observed=threading.Event()
    def group(*a,**kw): return {"multi":[[infos[1].path,infos[2].path]],"singles":[infos[0].path]}
    def pick(grp,*a,**kw):
        assert observed.wait(3), "推荐未结束时，独照评分应该已经开始"
        return dict(best=grp[0],losers={},reason="test",recommendation_status="recommended")
    monkeypatch.setattr(tycoon,"group_all",group)
    monkeypatch.setattr(tycoon,"_pick_for_group",pick)
    calls=[]; fake=mock_pipeline(monkeypatch,calls)
    def request(*a,**kw):
        observed.set()
        return fake(*a,**kw)
    monkeypatch.setattr(pipeline,"request",request)
    result=tycoon.run_tycoon_pipeline(infos,"mock",score_scope="selected_only",cache_dir=tmp_path/"cache")
    scores={p:r for g in result for p,r in g["scores"].items()}
    assert set(scores)=={infos[0].path,infos[1].path}
    assert all(r["score_status"]=="scored" for r in scores.values())


@pytest.mark.parametrize("selected_index", [0,1])
def test_supplement_does_not_overwrite_selected_formal_or_unrequested(monkeypatch,tmp_path,selected_index):
    import threading
    import time
    from pic_selecter import tycoon_pipeline
    st,ps,g=session(tmp_path)
    g.ai_picked=True
    g.ai_unscored_paths=[ps[1]]
    ratings.accept(st,"use_ai",[])
    decision=copy.deepcopy(g.rating_decisions.get(ps[0]))
    old_selection=(g.winner,list(g.losers))
    job=app.JobState(folder=st.folder,dry_run=False,job_id="test",llm_model="offline",status="done(ai-review)")
    monkeypatch.setattr(app,"SESSION",st)
    monkeypatch.setitem(app.JOBS,"test",job)
    monkeypatch.setitem(app.SESSIONS,"test",st)
    monkeypatch.setitem(app.INFOS_BY_JOB,"test",[SimpleNamespace(path=p,companions=[]) for p in ps])
    monkeypatch.setattr(app,"save_state",lambda _:None)
    seen=[]; complete=threading.Event()
    def rerate(infos,paths,model,**kwargs):
        seen.extend(paths)
        kwargs["progress_cb"](1,1,paths[0],dict(evaluation_id="new",score_status="scored",total_score=80,stars=4))
        complete.set()
        return {}
    monkeypatch.setattr(tycoon_pipeline,"rerate_paths",rerate)
    client=app.app.test_client(); headers={"Origin":"http://localhost"}
    bad=client.post("/api/ai_review/rerate",json={"job_id":"test","selected_photo_ids":["other"]},headers=headers)
    assert bad.status_code==400
    r=client.post("/api/ai_review/rerate",json={"job_id":"test","selected_photo_ids":[s.photo_id(ps[selected_index])]},headers=headers)
    assert r.status_code==200 and r.get_json()["task"]["total"]==0
    assert not seen and not complete.is_set()
    assert old_selection==(g.winner,g.losers)
    assert g.ai_scores[ps[selected_index]].get("evaluation_id")!="new"
    assert g.rating_decisions[ps[0]]==decision
    if selected_index==0:
        assert ratings.view(g,ps[0])["score_accepted"]


def test_development_launcher_does_not_replace_v2(monkeypatch):
    from scripts import launcher
    monkeypatch.setattr(launcher,"remote_commit_sha",lambda:pytest.fail("2.0不得自动下载覆盖本地代码"))
    launcher.check_and_apply_update({})


def test_scheduler_learned_decrease_survives_restart():
    from pic_selecter.llm_judge import RateLimitError
    assert scheduler_v2.admit("account","model",1,now=1)
    scheduler_v2.leave("account","model",RateLimitError("busy"),started=1,now=2)
    scheduler_v2._SCOPES.clear()
    assert scheduler_v2.scope_for(("account","model")).limit==1
