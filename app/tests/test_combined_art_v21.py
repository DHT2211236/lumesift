import copy
import json
from types import SimpleNamespace as NS

import numpy as np
import pytest
from PIL import Image

from pic_selecter import scoring_art_v21 as art, scoring_pipeline_v42 as wire, scoring_v42 as scoring
from pic_selecter import hybrid_pipeline as hybrid, scoring_contracts_v42 as contract, selection, grouper, photo_cache


def row(info, dimensions=None, index=1):
    dims={d:dict(visibility="adequate",evidence=dict(region="center",description="中央山脊与下方水面形成上下呼应"),
        strengths=[dict(criterion="Q1",impact="山脊轮廓提供清楚的观看落点")],weaknesses=[],
        absence_reason="本维未发现明确缺陷",checks={k:dict(score=6,reason="可见关系基本成立但普通") for k in art.KEYS})
        for d in (dimensions or art.RUBRIC)}
    return dict(photo_id=scoring.photo_id(info.path),rubric_id="general",index=index,
        genre_fit=dict(status="consistent",reason=""),dimensions=dims,issues=[])


@pytest.fixture
def infos(tmp_path,monkeypatch):
    monkeypatch.setattr(wire,"DATA",tmp_path/"audit")
    monkeypatch.setattr(wire.judge,"_client",lambda:None)
    result=[]
    for n in range(2):
        path=tmp_path/f"photo-{n}.jpg"
        Image.new("RGB",(100,80),"green").save(path)
        result.append(grouper.ImageInfo(str(path),"0",quality=dict(local_measurement=dict(laplacian_variance=500,
            needs_review=False,highlight_clip_fraction=.01,shadow_clip_fraction=.01,noise_residual_mad=1))))
    return result


@pytest.mark.parametrize("layout",["single","grid_2x2","grid_3x3"])
def test_one_physical_request_contains_image_and_ten_dimensions(infos,monkeypatch,layout):
    selected=infos[:1] if layout=="single" else infos
    captured=[]
    def transport(client,model,messages,**kwargs):
        captured.append((messages,kwargs))
        rows=[row(i,index=n) for n,i in enumerate(selected,1)]
        return NS(choices=[NS(message=NS(content=json.dumps(dict(results=rows))),finish_reason="stop")])
    monkeypatch.setattr(wire.judge,"_chat_once_request",transport)
    values,meta=art.request_all(selected,"mock",[hybrid.GENERAL]*len(selected),granularity=layout)
    assert len(captured)==1 and meta["image_payload_count"]==1
    assert not captured[0][1].get("previous_response_id")
    assert all(set(v)==set(hybrid.ART) and all(isinstance(f,dict) for f in v.values()) for v in values.values())
    assert "不比较、不排名" in captured[0][0][1]["content"][0]["text"]


def test_bad_dimension_isolated_and_only_missing_dimension_retried(infos,monkeypatch):
    calls=[]
    def classify(batch,model,stage,profiles,**kw):
        return {scoring.photo_id(i.path):dict(photo_id=scoring.photo_id(i.path),candidates=[dict(genre="general",
            subject_support=2,structure_support=2,expression_support=2,evidence="山脊和水面构成关系")],relation="single",
            secondary_relation_evidence="",tags=[],visibility="adequate",needs_detail=False,limitations=[]) for i in batch},{}
    def transport(client,model,messages,**kwargs):
        schema=kwargs["response_schema"]["properties"]["results"]["items"]["properties"]
        dims=list(schema["dimensions"]["properties"])
        calls.append(dims)
        value=row(infos[0],dims)
        if len(calls)==1:
            value["dimensions"]["D4"]["checks"]["Q1"]["score"]=6.25
        return NS(choices=[NS(message=NS(content=json.dumps(dict(results=[value]))),finish_reason="stop")])
    monkeypatch.setattr(wire,"request_batch",classify)
    monkeypatch.setattr(wire.judge,"_chat_once_request",transport)
    checkpoint={}
    result=hybrid.score_paths(infos,[infos[0].path],"mock",config=selection.normalize(engine="fast"),
        checkpoint_cb=lambda k,v:checkpoint.update({k:copy.deepcopy(v)}))
    assert calls==[list(hybrid.ART),["D4"]]
    assert result[infos[0].path]["score_status"]=="scored"
    assert len(checkpoint["v42_stages"][infos[0].path]["dimensions"])==10
    calls.clear()
    hybrid.score_paths(infos,[infos[0].path],"mock",config=selection.normalize(engine="fast"),checkpoint=checkpoint)
    assert calls==[]


def test_index_mismatch_does_not_contaminate_other_photo(infos,monkeypatch):
    rows=[row(i,index=n) for n,i in enumerate(infos,1)]
    rows[1]["index"]=1
    monkeypatch.setattr(wire.judge,"_chat_once_request",lambda *a,**k:NS(choices=[NS(
        message=NS(content=json.dumps(dict(results=rows))),finish_reason="stop")]))
    values,_=art.request_all(infos,"mock",[hybrid.GENERAL]*2)
    assert all(isinstance(v,dict) for v in values[rows[0]["photo_id"]].values())
    assert all(isinstance(v,contract.ContractError) for v in values[rows[1]["photo_id"]].values())


def test_only_empty_compatibility_field_can_be_normalized(infos):
    value=row(infos[0])
    value["dimensions"]["D1"]["issues"]=[]
    assert art.expand_dimension(value,"D1")["checks"]["Q1"]["score"]==6
    value["dimensions"]["D1"]["issues"]=["must not discard"]
    with pytest.raises(contract.ContractError):
        art.expand_dimension(value,"D1")


@pytest.mark.parametrize("count",[1,2])
def test_missing_dimensions_boundary_is_inserted_without_changing_any_values(infos,monkeypatch,count):
    rows=[row(i,index=n) for n,i in enumerate(infos[:count],1)]
    raw=json.dumps(dict(results=rows),ensure_ascii=False,separators=(",",":"))
    broken=raw.replace('},"issues":',',"issues":')
    fixed,positions=art.close_dimensions_before_issues(broken)
    assert len(positions)==count and fixed==raw
    monkeypatch.setattr(wire.judge,"_chat_once_request",lambda *a,**k:NS(choices=[NS(
        message=NS(content=broken),finish_reason="stop")]))
    values,_=art.request_all(infos[:count],"mock",[hybrid.GENERAL]*count)
    assert all(isinstance(f,dict) for dims in values.values() for f in dims.values())


def test_boundary_compatibility_does_not_guess_values_or_rewrite_evidence(infos):
    raw=json.dumps(dict(results=[row(infos[0])]),ensure_ascii=False)
    assert art.close_dimensions_before_issues(raw)==(raw,[])
    malformed=raw.replace('"score": 6','"score": invalid',1)
    fixed,positions=art.close_dimensions_before_issues(malformed)
    assert fixed==malformed and positions==[]
    # A per-dimension nonempty issues field remains subject to strict rejection.
    value=row(infos[0]);value['dimensions']['D1']['issues']=[{'evidence':'保留这条真实问题'}]
    raw=json.dumps(dict(results=[value]),ensure_ascii=False)
    assert art.close_dimensions_before_issues(raw)==(raw,[])


def test_fast_cache_preserves_numpy_and_invalidates_only_changed_file(infos,tmp_path,monkeypatch):
    calls=[]
    def process(path,*args):
        calls.append(path)
        return grouper.ImageInfo(path,"0",color_hist=np.array([1,2],np.float32),
            orb_descs=np.zeros((8,32),np.uint8),orb_kps=np.ones((8,2),np.float32))
    monkeypatch.setattr(grouper,"_process_one",process)
    cache=str(tmp_path/"infos.json")
    pairs=[(i.path,[]) for i in infos]
    first,_=grouper.compute_infos(str(tmp_path),file_pairs=pairs,engine="fast",workers=1,cache_path=cache)
    assert len(calls)==2
    calls.clear()
    warmed,_=grouper.compute_infos(str(tmp_path),file_pairs=pairs,engine="fast",workers=1,cache_path=cache)
    assert calls==[] and warmed[0].orb_descs.dtype==np.uint8
    with open(infos[0].path,"ab") as stream:
        stream.write(b"changed")
    grouper.compute_infos(str(tmp_path),file_pairs=pairs,engine="fast",workers=1,cache_path=cache)
    assert calls==[infos[0].path]


def test_enrich_reuses_features_when_only_weights_or_group_strictness_change(infos,tmp_path,monkeypatch):
    from pic_selecter import local_technical
    monkeypatch.setattr(local_technical,"analyze",lambda image:dict(laplacian_variance=500,needs_review=False,
        highlight_clip_fraction=.01,shadow_clip_fraction=.01,noise_residual_mad=1))
    monkeypatch.setattr(photo_cache,"ROOT",tmp_path/"cache")
    calls=[]
    original=selection._enrich_local
    def measured(*args,**kwargs):
        calls.append(1)
        return original(*args,**kwargs)
    monkeypatch.setattr(selection,"_enrich_local",measured)
    selection.enrich(infos[0],selection.normalize(engine="fast"),expert=False)
    changed=selection.normalize(dict(preset="custom",strictness="strict",weights=dict(sharpness=50,exposure=50)),engine="fast")
    selection.enrich(infos[0],changed,expert=False)
    assert calls==[1]
    assert infos[0].quality["selection_result"]["effective_weights"]==dict(sharpness=.5,exposure=.5)
