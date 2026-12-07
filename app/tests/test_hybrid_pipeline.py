import copy
import json
import threading
from types import SimpleNamespace

import pytest
from PIL import Image

from pic_selecter import selection, hybrid_pipeline as hybrid, scoring_v42 as scoring
from pic_selecter import scoring_contracts_v42 as contract
from pic_selecter.grouper import ImageInfo
from test_v42 import observation


def classified(pid, genre="landscape"):
    return dict(photo_id=pid,candidates=[dict(genre=genre,subject_support=2,structure_support=2,expression_support=2,evidence="山脉与层叠云层组织全图")],
        relation="single",secondary_relation_evidence="",tags=[],visibility="adequate",needs_detail=False,limitations=[])


@pytest.fixture
def photos(tmp_path):
    infos=[]
    for index in range(2):
        path=tmp_path/f"{index}.jpg"
        Image.new("RGB",(200,120),(index*60,80,90)).save(path)
        infos.append(ImageInfo(path=str(path),phash="0",quality=dict(local_measurement=dict(
            laplacian_variance=500,needs_review=False,highlight_clip_fraction=.01,shadow_clip_fraction=.01,noise_residual_mad=1))))
    return infos


@pytest.fixture
def fake_wire(monkeypatch):
    calls=[]
    def request(infos,model,stage,profiles,**kwargs):
        dimension=kwargs.get("dimension")
        assert stage=="classify" or stage=="observe" and dimension in hybrid.ART and kwargs["artistic"]
        calls.append(([i.path for i in infos],dimension or "classify",False))
        values={}
        for info,profile in zip(infos,profiles):
            pid=scoring.photo_id(info.path)
            value=classified(pid) if stage=="classify" else observation(pid,profile["profile_id"],states=("y","p","n"),dimension=dimension)
            values[pid]=value
        return values,dict(usage={"total_tokens":100},model=model,image_side=kwargs["side"])
    def session(infos,model,profiles,*,side,granularity,round_index):
        return dict(response_id="root-"+"-".join(scoring.photo_id(i.path) for i in infos)+str(round_index),
            scope=hybrid.scheduler_v2.account_identity(),model=model,side=side,granularity=granularity,
            round_index=round_index,manifest=[dict(photo_id=scoring.photo_id(i.path)) for i in infos]),{}
    monkeypatch.setattr(hybrid.wire,"request_batch",request)
    monkeypatch.setattr(hybrid.wire,"create_image_session",session)
    def all_dimensions(infos,model,profiles,*,dimensions,side,granularity,output_attempt=0):
        values={scoring.photo_id(i.path):{} for i in infos}
        for dim in dimensions:
            rows,meta=hybrid.wire.request_batch(infos,model,"observe",profiles,dimension=dim,side=side,
                granularity=granularity,artistic=True,numeric=True,output_attempt=output_attempt)
            for pid,value in rows.items():
                values[pid][dim]=value
        return values,meta
    monkeypatch.setattr(hybrid.numeric,"request_all",all_dimensions)
    return calls


def test_weights_and_no_faces():
    config=selection.normalize({"preset":"custom","weights":{"sharpness":50,"face":50}})
    assert config["weights"]["sharpness"]==.5
    assert selection.effective(config["weights"],{"sharpness":8,"face":None})=={"sharpness":1}
    with pytest.raises(ValueError):
        selection.normalize({"preset":"custom","weights":{}})
    for value in (float("nan"),True,-1,101):
        with pytest.raises(ValueError):
            selection.normalize({"preset":"custom","weights":{"face":value}})
    assert selection.normalize(engine="fast")["weights"]["aesthetic"]==0


def test_recommend_at_most_two_and_fallback(photos):
    config=selection.normalize(engine="fast")
    assert len(selection.recommend(photos*2,config)["selected"])==2
    photos[0].quality["local_measurement"]["needs_review"]=True
    result=selection.measured(photos[0],config)
    assert result["fallback"] and result["technical_score"]==5


@pytest.mark.parametrize("layout",["single","grid_2x2","grid_3x3"])
@pytest.mark.parametrize("side",[384,512])
def test_ten_art_dimensions_classification_and_no_high_score_review(photos,fake_wire,layout,side):
    config=selection.normalize(engine="fast")
    result=hybrid.score_paths(photos,[i.path for i in photos],"mock",config=config,granularity=layout,image_side=side)
    assert set(d for _,d,_ in fake_wire)==set(hybrid.ART)|{"classify"}
    assert sum(len(paths) for paths,phase,_ in fake_wire if phase=="classify")==2
    for info in photos:
        r=result[info.path]
        assert r["score_status"]=="scored" and r["stars"] in {1,2,3,4}
        assert r["primary"]=="landscape" and len(r["rounds"])==1
        w=scoring.weights(r)
        expected=sum(r["scores"][d]*float(w[d])/10 for d in contract.DIMENSIONS)
        assert r["total_score"]==scoring.displayed(expected)
        assert r["dimension_sources"]["D9"]=="local" and len(r["rounds"][0]["dimensions"])==10


def test_resume_only_missing_dimensions_and_same_identity(photos,fake_wire,monkeypatch):
    checkpoint={}
    config=selection.normalize(engine="fast")
    def save(k,v):
        checkpoint[k]=copy.deepcopy(v)
    hybrid.score_paths(photos,[photos[0].path],"mock",config=config,checkpoint=checkpoint,checkpoint_cb=save)
    state=checkpoint["v42_stages"][photos[0].path]
    state.pop("result")
    state["rounds"]=[]
    del state["dimensions"]["D12"]
    fake_wire.clear()
    result=hybrid.score_paths(photos,[photos[0].path],"changed-model",config=config,checkpoint=checkpoint)
    assert [d for _,d,_ in fake_wire]==["D12"]
    assert result[photos[0].path]["evaluation_id"]==state["evaluation_id"]


def test_prompt_wording_update_preserves_completed_checkpoint(photos,fake_wire,monkeypatch):
    checkpoint={}
    config=selection.normalize(engine="fast")
    def save(k,v):
        checkpoint[k]=copy.deepcopy(v)
    first=hybrid.score_paths(photos,[photos[0].path],"mock",config=config,checkpoint_cb=save)
    fake_wire.clear()
    monkeypatch.setattr(hybrid.wire,"PROMPT_GUARD_VERSION","test-next-guard")
    monkeypatch.setattr(hybrid.wire,"SCORING_GUARD_SYSTEM","updated wording")
    resumed=hybrid.score_paths(photos,[photos[0].path],"mock",config=config,checkpoint=checkpoint)
    assert fake_wire==[]
    assert resumed[photos[0].path]==first[photos[0].path]


def test_invalid_response_split_and_three_single_attempts(photos,fake_wire,monkeypatch):
    original=hybrid.wire.request_batch
    failures=[]
    monkeypatch.setattr(hybrid.time,"monotonic",lambda:0)
    # 不等待退避，验证请求次数与失败隔离。
    original_run=hybrid.scheduler_v2.run
    def run(*a,**kw):
        kw.pop("ready_at_fn",None)
        return original_run(*a,**kw)
    monkeypatch.setattr(hybrid.scheduler_v2,"run",run)
    def request(infos,*a,**kw):
        values,meta=original(infos,*a,**kw)
        if kw.get("dimension")=="D4":
            for info in infos:
                if info.path==photos[0].path:
                    values[scoring.photo_id(info.path)]=contract.ContractError("缺项")
                    failures.append(len(infos))
        return values,meta
    monkeypatch.setattr(hybrid.wire,"request_batch",request)
    result=hybrid.score_paths(photos,[i.path for i in photos],"mock",config=selection.normalize(engine="fast"))
    assert failures==[2,1,1,1]
    assert result[photos[0].path]["total_score"] is None
    assert result[photos[1].path]["score_status"]=="scored"


def test_strictness_is_task_local(monkeypatch,photos):
    from pic_selecter import fast_clustering
    seen=[]
    monkeypatch.setattr(fast_clustering,"_complete_linkage",lambda indices,dist,threshold,forced_groups: seen.append((threshold,forced_groups)) or [[i] for i in indices])
    for value in ("strict","loose","standard"):
        fast_clustering.cluster(photos,strictness=value)
    assert seen[0][0] < seen[2][0] < seen[1][0] and all(not forced for _,forced in seen)


def test_combined_wire_contract_and_no_extra_classification(photos,monkeypatch,tmp_path):
    wire=hybrid.wire
    monkeypatch.setattr(wire,"DATA",tmp_path/"audit")
    monkeypatch.setattr(wire.judge,"_client",lambda:None)
    captured=[]
    def transport(client,model,messages,**kwargs):
        captured.append((messages,kwargs))
        values=[]
        for info in photos:
            pid=scoring.photo_id(info.path)
            obj=observation(pid,"general",dimension="D1")
            obj["classification"]=classified(pid)
            values.append(obj)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"results":values})),finish_reason="stop")])
    monkeypatch.setattr(wire.judge,"_chat_once_request",transport)
    values,_=wire.request_batch(photos,"mock","observe",[hybrid.GENERAL]*2,dimension="D1",side=384,
        granularity="grid_2x2",artistic=True,hybrid_start=True)
    assert all(not isinstance(v,Exception) and v["_classification"] for v in values.values())
    schema=captured[0][1]["response_schema"]["properties"]["results"]["items"]
    assert "classification" in schema["required"]
    prompt=captured[0][0][1]["content"][0]["text"]
    assert "严格返回JSON对象" not in prompt and "D1" in prompt
    wire.request_batch(photos,"mock","observe",[hybrid.GENERAL]*2,dimension="D1",side=384,
        granularity="grid_2x2",artistic=True,hybrid_start=True,output_attempt=2)
    assert captured[-1][1]["base_max_tokens"]==2400*2*4


def test_nine_photo_failure_shrinks_to_four_then_single(photos,fake_wire,monkeypatch):
    from pathlib import Path
    infos=[]
    for index in range(9):
        path=Path(photos[0].path).parent/f"batch-{index}.jpg"
        Image.new("RGB",(32,32),(index*20,80,90)).save(path)
        info=copy.deepcopy(photos[0]); info.path=str(path); infos.append(info)
    request=hybrid.wire.request_batch
    sizes=[]
    def failing_batch(infos,*args,**kwargs):
        values,meta=request(infos,*args,**kwargs)
        if kwargs.get("dimension")=="D4":
            sizes.append(len(infos))
            if len(infos)>1:
                return {pid:contract.ContractError("拆分重试") for pid in values},meta
        return values,meta
    monkeypatch.setattr(hybrid.wire,"request_batch",failing_batch)
    run=hybrid.scheduler_v2.run
    def no_backoff(*a,**kw):
        kw.pop("ready_at_fn",None)
        return run(*a,**kw)
    monkeypatch.setattr(hybrid.scheduler_v2,"run",no_backoff)
    result=hybrid.score_paths(infos,[i.path for i in infos],"mock",config=selection.normalize(engine="fast"),granularity="grid_3x3")
    assert sizes[0]==9 and 4 in sizes and 1 in sizes
    assert all(r["score_status"]=="scored" for r in result.values())


def test_stream_publishes_only_stable_segments_and_overlaps(photos,fake_wire,monkeypatch):
    from pic_selecter import vision
    reached_api=threading.Event()
    original=hybrid.wire.request_batch
    def request(*a,**kw):
        reached_api.set()
        return original(*a,**kw)
    monkeypatch.setattr(hybrid.wire,"request_batch",request)
    monkeypatch.setattr(hybrid.clustering,"_split_by_time_gaps",lambda infos:[[0],[1]])
    def enrich(info,config):
        if info.path==photos[1].path:
            assert reached_api.wait(3),"后续本地段运行时，API应已消费前段推荐"
        return info
    monkeypatch.setattr(selection,"enrich",enrich)
    monkeypatch.setattr(hybrid.grouper,"group_infos",lambda source,**kw:[source])
    out=hybrid.run(photos,"mock",config=selection.normalize(engine="fast"))
    assert len(out)==2 and all(len(g["scores"])==1 for g in out)


def test_modern_groups_publish_before_picking_and_restore_without_local_rework(photos, monkeypatch):
    from pic_selecter import grouping_v23
    config = selection.normalize(engine="expert")
    config["grouping_protocol"] = grouping_v23.PROTOCOL
    checkpoint = {}
    events = []
    monkeypatch.setattr(selection, "enrich", lambda info, config: info)
    monkeypatch.setattr(hybrid.grouper, "group_infos", lambda source, **kw: [source])
    def recommend(group, config, cancelled):
        assert any(detail.get("groups") == [[i.path for i in photos]] for _, detail in events)
        return dict(images=[i.path for i in group], best=group[0].path, runner_up=None,
                    selected=[group[0].path], pick_reason="本地推荐", scores={})
    monkeypatch.setattr(grouping_v23, "recommend", recommend)
    def score(infos, paths, model, *, poll_paths, **kwargs):
        selected = []
        for _ in range(100):
            additions, finished = poll_paths()
            selected.extend(additions)
            if finished:
                break
            threading.Event().wait(.01)
        else:
            pytest.fail("本地推荐没有发布完毕")
        assert selected == [photos[0].path]
        return {}
    monkeypatch.setattr(hybrid, "score_paths", score)
    def save(key, value):
        checkpoint[key] = copy.deepcopy(value)
    progress = lambda stage, done, total, label, detail: events.append((stage, detail))
    hybrid.run(photos, "mock", config=config, checkpoint=checkpoint, checkpoint_cb=save, progress_cb=progress)
    assert any(stage == "picking" and d.get("best") == photos[0].path for stage, d in events)
    assert any(d.get("selected") == [photos[0].path] for _, d in events)
    assert events[-1][1]["local_phase"] == "completed"
    events.clear()
    monkeypatch.setattr(selection, "enrich", lambda *args: pytest.fail("断点恢复不应重做本地测量"))
    monkeypatch.setattr(grouping_v23, "recommend", lambda *args: pytest.fail("断点恢复不应重新选优"))
    hybrid.run(photos, "mock", config=config, checkpoint=checkpoint, progress_cb=progress)
    assert any(d.get("groups") == [[i.path for i in photos]] for _, d in events)
    assert any(d.get("best") == photos[0].path for _, d in events)
    assert any(d.get("selected") == [photos[0].path] for _, d in events)


def test_new_start_persists_parameters_and_prompts_history(tmp_path,monkeypatch):
    import app
    monkeypatch.setattr(app,"JOBS",{})
    monkeypatch.setattr(app,"SESSIONS",{})
    monkeypatch.setattr(app,"SESSION",None)
    monkeypatch.setattr(app,"JOB",None)
    monkeypatch.setattr(app,"ACTIVE_JOB",None)
    monkeypatch.setattr(app,"_run_job",lambda *a:None)
    monkeypatch.setattr(app,"DATA",tmp_path/"data")
    monkeypatch.setattr(app,"_WORK_DIR_CACHE",{})
    app._bind_thread_job(None)
    folder=tmp_path/"photos";folder.mkdir()
    destination=tmp_path/"archive";destination.mkdir()
    data=dict(folder=str(folder),engine="fast",mode="copy",archive_parent=str(destination),selection_config=dict(preset="portrait",strictness="strict"))
    client=app.app.test_client()
    headers={"Origin":"http://localhost"}
    response=client.post("/api/start",json=data,headers=headers).get_json()
    job=app.JOBS[response["job_id"]]
    assert job.pipeline_version==selection.VERSION and job.selection_config["weights"]["face"]==.5
    assert app._job_to_registry(job)["selection_config"]==job.selection_config
    assert app._checkpoint_config_for_job(job)["selection_config"]==job.selection_config
    response=client.post("/api/start",json=data,headers=headers).get_json()
    assert response["needs_history_choice"] and len(app.JOBS)==1
    data["history_choice"]="restart"
    response=client.post("/api/start",json=data,headers=headers).get_json()
    assert len(app.JOBS)==2 and app.JOBS[response["job_id"]].restart_requested


def test_checkpoint_preserves_real_model_arrays_and_config(photos,tmp_path,monkeypatch):
    import app
    import numpy as np
    monkeypatch.setattr(app,"_work_dir_for",lambda folder:tmp_path/"work")
    job=app.JobState(job_id="arrays",folder=str(tmp_path),dry_run=True,engine="tycoon",pipeline_version=selection.VERSION,
                     selection_config=selection.normalize({'file_check_mode':'content'}))
    config=app._checkpoint_config_for_job(job)
    photos[0].dinov2=np.array([.1,.2,.3],dtype=np.float32)
    photos[0].face_embeddings=[np.array([.4,.5],dtype=np.float32)]
    state={"local_groups":{"segment":{"qualities":{photos[0].path:photos[0].quality}}}}
    for _ in range(2):
        app.save_ai_checkpoint(str(tmp_path),config,photos,state,job_id="arrays")
    saved=app._read_job_checkpoint(str(tmp_path),"arrays")
    assert saved["config"]["selection_config"]==config["selection_config"]
    assert saved["config"]["pipeline_version"]==selection.VERSION
    assert np.array_equal(saved["inputs"][0]["info"]["dinov2"],photos[0].dinov2)
    assert app.load_ai_checkpoint(str(tmp_path),config,photos,job_id="arrays")==state
    assert np.array_equal(app._saved_input_infos(job)[photos[0].path]["info"]["face_embeddings"][0],photos[0].face_embeddings[0])


def test_failed_checkpoint_cannot_hide_worker_error(photos,tmp_path,monkeypatch):
    import app
    job=app.JobState(job_id="save-failure",folder=str(tmp_path),dry_run=True,engine="tycoon",worker_active=True,
        pipeline_version=selection.VERSION,selection_config=selection.normalize(),
        input_manifest=[app._input_record(i.path) for i in photos])
    monkeypatch.setattr(app,"JOBS",{job.job_id:job})
    monkeypatch.setattr(app,"setup_logger",lambda *a:None)
    monkeypatch.setattr(app,"_open_job_log",lambda *a:None)
    monkeypatch.setattr(app,"_require_engine",lambda *a:None)
    monkeypatch.setattr(app,"_prepare_photo_items",lambda *a,**kw:None)
    monkeypatch.setattr(app.grouper,"compute_infos",lambda *a,**kw:(photos,[]))
    def save(*a,**kw):
        if kw["status"]=="失败":
            raise OSError("disk unavailable")
    def fail(*a,**kw):
        raise RuntimeError("original failure")
    monkeypatch.setattr(app,"save_ai_checkpoint",save)
    monkeypatch.setattr(hybrid,"run",fail)
    app._run_job(job.job_id,str(tmp_path),True,"rate",False,10,6,300,False,"standard",engine="tycoon")
    assert not job.worker_active and job.status=="error" and job.error=="original failure"
    assert job.autosave_status=="保存失败"


@pytest.mark.parametrize("engine",["fast","expert"])
@pytest.mark.parametrize("prescreen",[False,True])
def test_local_modes_use_parameters_through_prescreen(photos,tmp_path,monkeypatch,engine,prescreen):
    import app
    config=selection.normalize(dict(preset="light",strictness="strict"),engine)
    job=app.JobState(job_id="local",folder=str(tmp_path),dry_run=True,engine=engine,worker_active=True,
        pipeline_version=selection.VERSION,selection_config=config,mode="rate",file_types=["jpg"],
        input_manifest=[app._input_record(i.path) for i in photos])
    monkeypatch.setattr(app,"JOBS",{job.job_id:job})
    monkeypatch.setattr(app,"SESSIONS",{})
    monkeypatch.setattr(app,"ACTIVE_JOB",job.job_id)
    monkeypatch.setattr(app,"SESSION",None)
    for name in ("setup_logger","_require_engine","_prepare_photo_items","save_state","_release_idle_memory"):
        monkeypatch.setattr(app,name,lambda *a,**kw:None)
    monkeypatch.setattr(app,"_open_job_log",lambda *a:None)
    monkeypatch.setattr(app.grouper,"compute_infos",lambda *a,**kw:(photos,[]))
    measured=[]
    monkeypatch.setattr(selection,"enrich",lambda info,c,**kw:measured.append((info.path,c,kw)))
    def group(infos,**kwargs):
        assert kwargs["strictness"]=="strict" and kwargs["engine"]==engine
        return [infos]
    monkeypatch.setattr(app,"group_infos",group)
    app._run_job(job.job_id,str(tmp_path),True,"rate",False,10,6,300,prescreen,"standard",engine=engine,file_types=["jpg"])
    assert job.status=="done" and len(measured)==2 and all(m[1]==config for m in measured)
    if prescreen:
        class ImmediateThread:
            def __init__(self,target,args,**kwargs):
                self.target,self.args=target,args
            def start(self):
                self.target(*self.args)
        monkeypatch.setattr(app.threading,"Thread",ImmediateThread)
        response=app.app.test_client().post("/api/confirm_prescreen",headers={"Origin":"http://localhost"})
        assert response.status_code==200 and app._GROUPING["status"]=="done"
    session=app.SESSIONS[job.job_id]
    assert session.job_id==job.job_id and session.selection_config==config and session.file_types==["jpg"]
    assert session.groups[0].ai_suggested_winner in [i.path for i in photos]


@pytest.mark.parametrize("mode",["copy","move"])
def test_archive_per_score_skips_unscored_and_can_undo(photos,tmp_path,monkeypatch,mode):
    import app
    from pic_selecter import rating_decisions_v2 as ratings
    paths=[i.path for i in photos]
    group=app.GroupState(images=paths,winner=paths[0],finished=True,review_status="confirmed",ai_picked=True)
    group.ai_scores[paths[1]]=dict(score_status="scored",total_score=81.,stars=4,evaluation_id="e2")
    state=app.SessionState(folder=str(tmp_path),dry_run=False,mode=mode,engine="tycoon",tycoon_ai=True,
        pipeline_version=selection.VERSION,selection_config=selection.normalize({'file_check_mode':'content'}),groups=[group])
    monkeypatch.setattr(app,"save_state",lambda s:None)
    monkeypatch.setattr(app,"_work_dir_for",lambda f:tmp_path/"output")
    ratings.accept(state,"use_ai",[])
    result=app.apply_group(group,str(tmp_path),False,mode,state)
    assert not result["failed"] and result["skipped_paths"]==[paths[0]]
    assert "4星" in result["archived"][0]["to"]
    assert photos[0].path in group.images and (tmp_path/"0.jpg").is_file()
    again=app.apply_group(group,str(tmp_path),False,mode,state)
    assert len(group.move_log)==1 and again["archived"][0]["already_applied"]
    if mode=="move":
        monkeypatch.setattr(app,"SESSION",state)
        original=app.app.test_client().get("/api/image_original",query_string={"path":paths[1]})
        assert original.status_code==200 and original.mimetype=="image/jpeg"
        assert app._validate_path_under_folder(paths[1])==__import__("pathlib").Path(result["archived"][0]["to"])
    # 部分有效结果允许撤销，未评分照片不产生写盘记录。
    app.reopen_group(group,str(tmp_path),mode,state)
    assert all(__import__("pathlib").Path(p).is_file() for p in paths)


def test_archive_checks_changes_after_rating_write(photos,tmp_path,monkeypatch):
    import app
    from pic_selecter import rating_decisions_v2 as ratings
    path=photos[0].path
    group=app.GroupState(images=[path],ai_scores={path:dict(score_status="scored",total_score=81.,stars=4,evaluation_id="e")})
    state=app.SessionState(folder=str(tmp_path),dry_run=False,mode="copy",engine="tycoon",tycoon_ai=True,
        pipeline_version=selection.VERSION,groups=[group])
    monkeypatch.setattr(app,"save_state",lambda s:None)
    monkeypatch.setattr(app,"_work_dir_for",lambda f:tmp_path/"output")
    monkeypatch.setattr(ratings,"DATA",tmp_path/"backups")
    ratings.accept(state,"use_ai",[])
    decision=group.rating_decisions[path]
    assert ratings.write(state,lambda s:None,{ratings.photo_id(path):decision["version"]})["written"]
    with open(path,"ab") as stream:
        stream.write(b"external change")
    result=app.apply_group(group,str(tmp_path),False,"copy",state)
    assert result["failed"] and not result["archived"] and not group.move_log


def test_partial_archive_undo_retains_changed_destination(photos,tmp_path,monkeypatch):
    import app
    from pathlib import Path
    from pic_selecter import rating_decisions_v2 as ratings
    paths=[i.path for i in photos]
    group=app.GroupState(images=paths,ai_scores={paths[0]:dict(score_status="scored",total_score=81.,stars=4,evaluation_id="e")})
    state=app.SessionState(folder=str(tmp_path),dry_run=False,mode="copy",engine="tycoon",tycoon_ai=True,
        pipeline_version=selection.VERSION,groups=[group])
    monkeypatch.setattr(app,"save_state",lambda s:None)
    monkeypatch.setattr(app,"_work_dir_for",lambda f:tmp_path/"output")
    ratings.accept(state,"use_ai",[])
    result=app.apply_group(group,str(tmp_path),False,"copy",state)
    dest=Path(result["archived"][0]["to"])
    with dest.open("ab") as stream:
        stream.write(b"external edit")
    assert app.reopen_group(group,str(tmp_path),"copy",state)["failed"]
    assert dest.is_file() and group.move_log and not group.applied


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_new_rating_sidecar_follows_hif_raw_archive_and_undo(tmp_path, monkeypatch, mode):
    from pic_selecter import grouper
    monkeypatch.setattr(grouper, '_same_photo_preview', lambda *args: True)
    import app
    from pathlib import Path
    from pic_selecter import rating_decisions_v2 as ratings, rater
    hif, raw = tmp_path/"pair.HIF", tmp_path/"pair.ARW"
    hif.write_bytes(b"test-hif-original")
    raw.write_bytes(b"test-raw-original")
    path = str(hif)
    group = app.GroupState(images=[path], ai_scores={path:dict(
        score_status="scored", total_score=72., stars=3, evaluation_id="test-only")})
    state = app.SessionState(folder=str(tmp_path), dry_run=False, mode=mode,
        engine="tycoon", tycoon_ai=True, pipeline_version=selection.VERSION,
        companions={path:[str(raw)]}, groups=[group])
    monkeypatch.setattr(app, "save_state", lambda s:None)
    monkeypatch.setattr(app, "_work_dir_for", lambda f:tmp_path/"output")
    monkeypatch.setattr(ratings, "DATA", tmp_path/"backups")
    assert ratings.accept(state, "use_ai", [])["accepted"]
    decision = group.rating_decisions[path]
    assert ratings.write(state, lambda s:None, {ratings.photo_id(path):decision["version"]})["written"]
    assert str(hif.with_suffix(".xmp")) not in state.companions[path]
    result = app.apply_group(group, str(tmp_path), False, mode, state)
    assert not result["failed"]
    destination = Path(result["archived"][0]["to"])
    assert destination.with_suffix(".ARW").read_bytes() == b"test-raw-original"
    assert rater.read_rating(str(destination)) == rater.read_rating(str(destination.with_suffix(".ARW"))) == 3
    assert destination.with_suffix(".xmp").is_file()
    assert not app.reopen_group(group, str(tmp_path), mode, state)["failed"]
    assert hif.is_file() and raw.is_file()
    assert not ratings.undo(state, lambda s:None)["failed"]
    assert not hif.with_suffix(".xmp").exists()
