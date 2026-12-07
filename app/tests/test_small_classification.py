"""小图分类、同题材拼图、已上传图像复用的离线链路验证。"""
import base64
import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from pic_selecter import hybrid_pipeline as hybrid, scoring_pipeline_v42 as wire, selection
from pic_selecter import scoring_v42 as scoring, llm_judge as judge, llm_runtime, task_statistics as stats
from test_hybrid_pipeline import photos, fake_wire, classified
from test_v42 import PROFILE, observation


def test_only_uncertain_photo_is_enlarged_and_genres_never_mixed(photos,fake_wire,monkeypatch):
    original=wire.request_batch
    calls=[]
    roots=[]
    create=hybrid.numeric.request_all
    def session(infos,model,profiles,**kw):
        roots.append([p["profile_id"] for p in profiles])
        return create(infos,model,profiles,**kw)
    def request(infos,model,stage,profiles,**kw):
        calls.append((stage,[i.path for i in infos],kw["side"]))
        values,meta=original(infos,model,stage,profiles,**kw)
        if stage=="classify":
            for info in infos:
                value=values[scoring.photo_id(info.path)]
                if info is photos[1]:
                    value["candidates"][0]["genre"]="portrait"
                    if kw["side"]==256:
                        value.update(visibility="limited",needs_detail=True,limitations=["小图中人物与环境关系不清"])
        return values,meta
    monkeypatch.setattr(hybrid.numeric,"request_all",session)
    monkeypatch.setattr(wire,"request_batch",request)
    checkpoint={}
    def save(k,v): checkpoint[k]=copy.deepcopy(v)
    result=hybrid.score_paths(photos,[i.path for i in photos],"mock",config=selection.normalize(),checkpoint_cb=save)
    assert all(v["score_status"]=="scored" for v in result.values())
    classified_calls=[(paths,side) for stage,paths,side in calls if stage=="classify"]
    assert classified_calls==[([i.path for i in photos],256),([photos[1].path],384)]
    assert roots==[["landscape"],["portrait"]]
    assert [h["side"] for h in checkpoint["v42_stages"][photos[1].path]["classification_history"]]==[256,384]


@pytest.mark.parametrize("error",[judge.LLMJudgeError("网络超时"),ValueError("JSON不完整")])
def test_transport_or_format_failure_does_not_enlarge(photos,fake_wire,monkeypatch,error):
    original=wire.request_batch
    sides=[]
    def request(infos,model,stage,profiles,**kw):
        if stage=="classify":
            sides.append(kw["side"])
            if len(sides)==1:
                if isinstance(error,ValueError):
                    return {scoring.photo_id(i.path):error for i in infos},{}
                raise error
        return original(infos,model,stage,profiles,**kw)
    run=hybrid.scheduler_v2.run
    def no_wait(*a,**kw):
        kw.pop("ready_at_fn",None)
        return run(*a,**kw)
    monkeypatch.setattr(hybrid.scheduler_v2,"run",no_wait)
    monkeypatch.setattr(wire,"request_batch",request)
    result=hybrid.score_paths(photos,[photos[0].path],"mock",config=selection.normalize())
    assert sides==[256,256]
    assert result[photos[0].path]["score_status"]=="scored"


def test_server_minimum_size_upgrades_without_repeating_success(photos,fake_wire,monkeypatch):
    original=wire.request_batch
    sides=[]
    def request(infos,model,stage,profiles,**kw):
        if stage=="classify":
            sides.append(kw["side"])
            if kw["side"]<512:
                raise judge.ImageSizeTooSmallError("image must be at least 512 pixels")
        return original(infos,model,stage,profiles,**kw)
    monkeypatch.setattr(wire,"request_batch",request)
    result=hybrid.score_paths(photos,[photos[0].path],"mock",config=selection.normalize())
    assert sides==[256,384,512]
    assert result[photos[0].path]["score_status"]=="scored"


def test_learned_server_floor_survives_checkpoint(photos,fake_wire,monkeypatch):
    checkpoint={}
    def save(k,v): checkpoint[k]=copy.deepcopy(v)
    original=wire.request_batch
    sides=[]
    def request(infos,model,stage,profiles,**kw):
        if stage=="classify":
            sides.append(kw["side"])
            if kw["side"]<384:
                raise judge.ImageSizeTooSmallError("image minimum 384")
        return original(infos,model,stage,profiles,**kw)
    monkeypatch.setattr(wire,"request_batch",request)
    config=selection.normalize()
    hybrid.score_paths(photos,[photos[0].path],"mock",config=config,checkpoint_cb=save)
    hybrid.score_paths(photos,[i.path for i in photos],"mock",config=config,checkpoint=checkpoint)
    assert sides==[256,384,384]


def test_resume_reuses_classification_and_session_only_missing_dimension(photos,fake_wire,monkeypatch):
    checkpoint={}
    def save(k,v): checkpoint[k]=copy.deepcopy(v)
    config=selection.normalize()
    hybrid.score_paths(photos,[photos[0].path],"mock",config=config,checkpoint_cb=save)
    state=checkpoint["v42_stages"][photos[0].path]
    evaluation=state["evaluation_id"]
    state.pop("result"); state["rounds"]=[]; del state["dimensions"]["D12"]
    fake_wire.clear()
    monkeypatch.setattr(wire,"create_image_session",lambda *a,**k:pytest.fail("有效会话不重复上传"))
    result=hybrid.score_paths(photos,[photos[0].path],"mock",config=config,checkpoint=checkpoint)
    assert [d for _,d,_ in fake_wire]==["D12"]
    assert result[photos[0].path]["evaluation_id"]==evaluation


def test_production_scoring_never_creates_image_session(photos,fake_wire,monkeypatch):
    monkeypatch.setattr(wire,"create_image_session",lambda *a,**kw:pytest.fail("生产评分不建立图片会话"))
    result=hybrid.score_paths(photos,[photos[0].path],"mock",config=selection.normalize())
    assert [d for _,d,_ in fake_wire].count("D1")==1
    assert [d for _,d,_ in fake_wire].count("classify")==1
    assert result[photos[0].path]["score_status"]=="scored"


@pytest.mark.parametrize("side",[128,192,256,384,512])
def test_classification_encodes_actual_small_images(tmp_path,monkeypatch,side):
    path=tmp_path/"landscape.jpg"
    Image.new("RGB",(1600,900)).save(path)
    info=NS(path=str(path),companions=[])
    monkeypatch.setattr(wire,"DATA",tmp_path/"audit")
    monkeypatch.setattr(wire.judge,"_client",lambda:None)
    captured=[]
    def transport(client,model,messages,**kw):
        captured.append(messages)
        return NS(choices=[NS(message=NS(content=json.dumps({"results":[classified(scoring.photo_id(info.path))]})),finish_reason="stop")])
    monkeypatch.setattr(wire.judge,"_chat_once_request",transport)
    wire.request_batch([info],"mock","classify",[None],side=side,granularity="separate_images")
    content=captured[0][1]["content"]
    url=next(c["image_url"]["url"] for c in content if c["type"]=="image_url")
    with Image.open(io.BytesIO(base64.b64decode(url.split(",",1)[1]))) as image:
        assert max(image.size)==side
        assert image.width/image.height==pytest.approx(16/9,rel=.02)
    assert "本次仅识别题材" in captured[0][0]["content"]


def test_scoring_questions_reference_one_uploaded_grid_and_keep_subset_positions(photos,monkeypatch,tmp_path):
    monkeypatch.setattr(wire,"DATA",tmp_path/"audit")
    monkeypatch.setattr(wire.judge,"_client",lambda:None)
    calls=[]
    current=[None]
    def transport(client,model,messages,**kw):
        calls.append((messages,kw))
        if not kw.get("previous_response_id"):
            return NS(id="image-root",choices=[NS(message=NS(content="已接收"),finish_reason="stop")])
        values=[observation(scoring.photo_id(i.path),PROFILE["profile_id"],dimension=current[0]) for i in photos[1:]]
        return NS(id="answer-"+current[0],choices=[NS(message=NS(content=json.dumps({"results":values})),finish_reason="stop")])
    monkeypatch.setattr(wire.judge,"_chat_once_request",transport)
    session,_=wire.create_legacy_image_session(photos,"mock",[PROFILE]*2,side=384,granularity="grid_2x2",round_index=0)
    monkeypatch.setattr(wire,"image_preview",lambda *a:pytest.fail("已上传图片不重新读取编码"))
    for dim in ("D1","D2"):
        current[0]=dim
        values,meta=wire.request_batch(photos[1:],"mock","observe",[PROFILE],side=384,granularity="grid_2x2",
            dimension=dim,artistic=True,image_session=session)
        assert all(not isinstance(v,Exception) for v in values.values())
        audit=json.loads(Path(meta["contract_audit_path"]).read_text())
        assert audit["manifest"][0]["grid_index"]==2
        assert meta["image_payload_count"]==0
    assert sum(c["type"]=="image_url" for messages,_ in calls for m in messages
               if isinstance(m["content"],list) for c in m["content"])==1
    assert all(kw["responses_mode"] for _,kw in calls)
    assert all(kw.get("previous_response_id")=="image-root" for _,kw in calls[1:])


def test_responses_transport_and_statistics_without_network(monkeypatch):
    captured=[]
    def create(**kwargs):
        captured.append(kwargs)
        return NS(status="completed",id="root-1",output_text="已接收",output=[],
            usage={"input_tokens":20,"output_tokens":2,"total_tokens":22})
    client=NS(responses=NS(create=create))
    response=judge._responses_once_raw(client,"vision",[
        {"role":"system","content":"独立观察"},
        {"role":"user","content":[{"type":"image_url","image_url":{"url":"data:image/jpeg;base64,YWJj"}}]}],1024)
    assert response.id=="root-1" and response.choices[0].message.content=="已接收"
    judge._responses_once_raw(client,"vision",[{"role":"user","content":"只问D2"}],1024,previous_response_id="root-1")
    assert captured[0]["store"] and captured[0]["input"][0]["content"][0]["type"]=="input_image"
    assert captured[1]["previous_response_id"]=="root-1" and "input_image" not in json.dumps(captured[1])
    with stats.connect() as db:
        records=[json.loads(r[0]) for r in db.execute("SELECT data FROM requests")]
    assert stats.usage_summary(records)["image_payload_count"]==1
    assert stats.usage_summary(records)["image_bytes"]==3
    assert stats.usage_summary(records)["total_tokens"]==44
    assert stats.usage_summary([{}])["image_payload_count"] is None


def test_actual_sdk_full_pipeline_uploads_one_scoring_grid(photos,monkeypatch,tmp_path):
    from pic_selecter import scoring_art_v21 as art
    from test_combined_art_v21 import row
    monkeypatch.setattr(art.secrets,"randbelow",lambda n:234567)
    try:
        import httpx2 as httpx
    except ImportError:
        import httpx
    from openai import OpenAI
    sent=[]
    pids=[scoring.photo_id(i.path) for i in photos]
    profile=scoring.route(classified(pids[0]))["profile_id"]
    def handle(request):
        body=json.loads(request.content)
        sent.append((request.url.path,body))
        assert request.url.path.endswith("/chat/completions")
        if len(sent)==1:
            rows=[classified(pid) for pid in pids]
        else:
            assert "previous_response_id" not in body
            rows=[row(info,index=n) for n,info in enumerate(photos,1)]
            for item in rows:item["rubric_id"]=profile
        content=json.dumps({"results":rows})
        value=dict(id="reply",object="chat.completion",created=1,model="mock",
            choices=[dict(index=0,message=dict(role="assistant",content=content),finish_reason="stop")],
            usage=dict(prompt_tokens=20,completion_tokens=5,total_tokens=25))
        return httpx.Response(200,json=value)
    client=OpenAI(api_key="offline-test",base_url="https://offline.test/v1",max_retries=0,
                  http_client=httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(judge,"_client",lambda:client)
    monkeypatch.setattr(judge,"active_config",lambda:dict(provider="custom",base_url="https://offline.test/v1",api_key="offline-test"))
    monkeypatch.setattr(wire,"DATA",tmp_path/"audit")
    try:
        result=hybrid.score_paths(photos,[i.path for i in photos],"mock",config=selection.normalize(),granularity="grid_2x2")
    finally:
        client.close()
    assert all(v["score_status"]=="scored" for v in result.values())
    assert len(sent)==2
    assert all("previous_response_id" not in body for _,body in sent)
    assert sum(item["type"]=="image_url" for message in sent[1][1]["messages"] if isinstance(message["content"],list) for item in message["content"])==1
    with stats.connect() as db:
        records=[json.loads(r[0]) for r in db.execute("SELECT data FROM requests")]
    assert stats.usage_summary(records)["image_payload_count"]==3  # 两张分类小图＋一张评分拼图。


@pytest.mark.parametrize("message,previous,task,expected",[
    ("route not found",None,"observation_v42",judge.RequestConfigurationError),
    ("previous_response_id expired","root","observation_v42",judge.ImageSessionExpiredError),
    ("image minimum width is 384",None,"classification_v42",judge.ImageSizeTooSmallError)])
def test_capability_expiry_and_minimum_errors_are_distinct(monkeypatch,message,previous,task,expected):
    class APIError(Exception):
        status_code=400 if task=="classification_v42" else 404
    def fail(*a,**kw): raise APIError(message)
    monkeypatch.setattr(judge,"_responses_once_raw",fail)
    monkeypatch.setattr(judge,"_chat_once_raw",fail)
    monkeypatch.setattr(llm_runtime.LOCAL,"shared_admitted",True,raising=False)
    monkeypatch.setattr(llm_runtime.LOCAL,"control",None,raising=False)
    with pytest.raises(expected):
        judge._chat_once_request(None,"mock",[],task_type=task,responses_mode=task!="classification_v42",
                                previous_response_id=previous)
