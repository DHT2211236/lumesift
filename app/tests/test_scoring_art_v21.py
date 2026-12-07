import copy
import json
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from pic_selecter import scoring_art_v21 as art, scoring_contracts_v42 as contract
from pic_selecter import scoring_pipeline_v42 as wire, scoring_v42 as scoring, hybrid_pipeline as hybrid, selection
from pic_selecter.grouper import ImageInfo


def assessment(pid="p", dim="D1", profile="general", scores=(8,5,7)):
    return dict(photo_id=pid,rubric_id=profile,dimension_id=dim,visibility="adequate",
        observations=[dict(id="e1",region="center",description="中央人物与右侧高亮招牌构成明暗对比")],
        strengths=[dict(criterion="Q1",evidence_ids=["e1"],impact="中央人物体量支持主观看落点")],
        weaknesses=[dict(criterion="Q2",evidence_ids=["e1"],impact="右侧亮招牌分散了持续注意")],
        absence_reason="",checks={k:dict(score=v,evidence_ids=["e1"],reason="可见关系支持相应表现",limitation="")
            for k,v in zip(art.KEYS,scores)},genre_fit=dict(status="consistent",reason=""))


def response(text, response_id="root", finish="stop"):
    return NS(id=response_id,choices=[NS(message=NS(content=text),finish_reason=finish)])


def test_weighted_score_and_full_calculation():
    value=assessment(dim="D4")
    art.validate(value,"p","general","D4")
    assert art.dimension_score(value)==6.6
    assert all(sum(w)==100 for w,_ in art.RUBRIC.values())
    fragments={d:art.fragment(assessment(dim=d,scores=(6,6,6))) for d in hybrid.ART}
    observation=hybrid.assemble(fragments,hybrid.GENERAL)
    result=hybrid.calculate(observation,hybrid.GENERAL,dict(D9=6,D10=6))
    assert result["display_score"]==60
    # 不添加基础6分，不把文字中的缺点再扣一遍。
    assert all(v==6 for v in result["raw_dimension_scores"].values())


@pytest.mark.parametrize("value",[-.5,10.5,6.25,True,float("nan"),float("inf")])
def test_reject_invalid_scores(value):
    obj=assessment()
    obj["checks"]["Q1"]["score"]=value
    with pytest.raises(contract.ContractError):
        art.validate(obj,"p","general","D1")


def test_optional_one_side_but_no_fabrication():
    obj=assessment()
    obj["weaknesses"]=[]
    obj["absence_reason"]="本维未发现明确缺陷"
    art.validate(obj,"p","general","D1")
    obj["strengths"]=[]
    with pytest.raises(contract.ContractError):
        art.validate(obj,"p","general","D1")


def test_missing_evidence_or_binding_rejected():
    for mutate in (lambda o:o.update(photo_id="wrong"),lambda o:o.update(dimension_id="D2"),
                   lambda o:o["checks"]["R"].update(evidence_ids=[]),
                   lambda o:o["weaknesses"][0].update(evidence_ids=["neighbor"])):
        obj=assessment()
        mutate(obj)
        with pytest.raises(contract.ContractError):
            art.validate(obj,"p","general","D1")


def test_unknown_never_becomes_a_fake_number():
    fragments={d:art.fragment(assessment(dim=d,scores=(6,6,6))) for d in hybrid.ART}
    obj=assessment(scores=(None,None,None))
    obj.update(visibility="unreadable",strengths=[],weaknesses=[],absence_reason="接口未提供照片")
    for check in obj["checks"].values():
        check.update(evidence_ids=[],limitation="照片不可见")
    art.validate(obj,"p","general","D1")
    fragments["D1"]=art.fragment(obj)
    calc=hybrid.calculate(hybrid.assemble(fragments,hybrid.GENERAL),hybrid.GENERAL,dict(D9=6,D10=6))
    assert calc["raw_score"] is None and calc["raw_dimension_scores"]["D1"] is None
    with pytest.raises(contract.ContractError):
        art.calculate(dict(dimensions=[]),hybrid.GENERAL,dict(D9=6,D10=6))


def test_numeric_request_binds_and_isolates_bad_member(tmp_path,monkeypatch):
    infos=[]
    for i in range(2):
        path=tmp_path/f"{i}.jpg"
        Image.new("RGB",(80,50),"gray").save(path)
        infos.append(ImageInfo(str(path),"0"))
    values=[assessment(scoring.photo_id(i.path)) for i in infos]
    values[1]["checks"]["Q1"]["score"]=6.25
    captured=[]
    monkeypatch.setattr(wire,"DATA",tmp_path/"audit")
    monkeypatch.setattr(wire.judge,"_client",lambda:None)
    def request(client,model,messages,**kw):
        captured.append((messages,kw))
        return response(json.dumps(dict(results=values)))
    monkeypatch.setattr(wire.judge,"_chat_once_request",request)
    results,meta=wire.request_batch(infos,"mock","observe",[hybrid.GENERAL]*2,dimension="D1",artistic=True,
        side=512,granularity="grid_2x2",numeric=True)
    assert isinstance(results[values[0]["photo_id"]],dict)
    assert isinstance(results[values[1]["photo_id"]],contract.ContractError)
    assert meta["rubric_version"]==art.VERSION
    prompt=captured[0][0][1]["content"][0]["text"]
    assert "45" in prompt and "缺陷已计入分数" in prompt
    assert "visibility只允许adequate/limited/unreadable" in prompt
    assert 'genre_fit={"status"' in prompt and '"top_left"' in prompt
    assert captured[0][1]["response_schema"]["properties"]["results"]["items"]["properties"]["checks"]["properties"]["Q1"]["properties"]["score"]["multipleOf"]==.5


@pytest.mark.parametrize("valid",[True,False])
def test_image_session_requires_visual_context(tmp_path,monkeypatch,valid):
    path=tmp_path/"photo.jpg"
    Image.new("RGB",(90,80),"green").save(path)
    calls=[]
    monkeypatch.setattr(art.secrets,"randbelow",lambda n:234567)
    monkeypatch.setattr(wire.judge,"_client",lambda:None)
    def request(client,model,messages,**kwargs):
        calls.append((messages,kwargs))
        if len(calls)==1:
            assert "334567" not in messages[1]["content"][0]["text"]
            return response("OK")
        assert kwargs["previous_response_id"]=="root"
        assert not any(isinstance(m["content"],list) for m in messages)
        return response(json.dumps(dict(code="334567" if valid else "")))
    monkeypatch.setattr(wire.judge,"_chat_once_request",request)
    if valid:
        session,_=wire.create_image_session([ImageInfo(str(path),"0")],"mock",[hybrid.GENERAL],side=512,granularity="grid_2x2",round_index=0)
        assert session["verified"] and session["response_id"]=="root"
    else:
        with pytest.raises(wire.judge.RequestConfigurationError,match="续接验证"):
            wire.create_image_session([ImageInfo(str(path),"0")],"mock",[hybrid.GENERAL],side=512,granularity="grid_2x2",round_index=0)
    assert len(calls)==2


def test_full_hybrid_record_and_completed_resume(tmp_path,monkeypatch):
    path=tmp_path/"real.jpg"
    Image.new("RGB",(100,80),"gray").save(path)
    info=ImageInfo(str(path),"0",quality=dict(local_measurement=dict(laplacian_variance=500,needs_review=False,
        highlight_clip_fraction=.01,shadow_clip_fraction=.01,noise_residual_mad=1)))
    calls=[]
    def request(infos,model,stage,profiles,**kwargs):
        pid=scoring.photo_id(path)
        calls.append(kwargs.get("dimension",stage))
        if stage=="classify":
            obj=dict(photo_id=pid,candidates=[dict(genre="general",subject_support=2,structure_support=2,expression_support=2,evidence="中央树木构成形态关系")],
                relation="single",secondary_relation_evidence="",tags=[],visibility="adequate",needs_detail=False,limitations=[])
        else:
            assert kwargs["numeric"] is True
            obj=art.fragment(assessment(pid,kwargs["dimension"],scores=(6,6,6)))
        return {pid:obj},dict(model=model)
    monkeypatch.setattr(wire,"request_batch",request)
    def all_dimensions(infos,model,profiles,*,dimensions,**kwargs):
        values={scoring.photo_id(i.path):{} for i in infos}
        for dim in dimensions:
            rows,meta=request(infos,model,"observe",profiles,dimension=dim,numeric=True,**kwargs)
            for pid,value in rows.items():
                values[pid][dim]=value
        return values,meta
    monkeypatch.setattr(art,"request_all",all_dimensions)
    monkeypatch.setattr(wire,"create_image_session",lambda *a,**k:(dict(response_id="root",scope=hybrid.scheduler_v2.account_identity(),
        model="mock",side=512,granularity="grid_2x2",round_index=0,manifest=[dict(photo_id=scoring.photo_id(path))]),{}))
    checkpoint={}
    def save(k,v):checkpoint[k]=copy.deepcopy(v)
    result=hybrid.score_paths([info],[str(path)],"mock",config=selection.normalize(engine="fast"),checkpoint_cb=save)
    record=result[str(path)]
    assert record["scoring_protocol"]==art.VERSION and record["score_status"]=="scored"
    assert len(record["art_assessments"])==10 and len(record["highlights"])==10
    assert record["dimension_sources"]["D9"]=="local"
    assert record["total_score"]==scoring.displayed(sum(record["scores"][d]*float(scoring.weights(record)[d])/10 for d in contract.DIMENSIONS))
    calls.clear()
    resumed=hybrid.score_paths([info],[str(path)],"mock",config=selection.normalize(engine="fast"),checkpoint=checkpoint)
    assert not calls and resumed[str(path)]==record


def test_local_preview_accepts_numpy_fingerprints(tmp_path,monkeypatch):
    import numpy as np
    from pic_selecter import photo_cache
    monkeypatch.setattr(photo_cache,"ROOT",tmp_path/"previews")
    path=tmp_path/"photo.jpg"
    Image.new("RGB",(100,80),"blue").save(path)
    info=dict(color_hist=np.asarray([1,2,3],dtype=np.float32))
    record=photo_cache.ensure(str(path),info=info)
    assert record["info"]["color_hist"]==[1,2,3]
    assert photo_cache.ensure(str(path),info=info)["info"]==record["info"]
