from types import SimpleNamespace
from pathlib import Path
import os
import threading
import time
import pytest
import app as server
from pic_selecter.task_parts import partition, PartQueue


def scan_result(scans, token):
    for _ in range(200):
        result = scans.get(token)
        if result['status'] != 'running':
            return result
        time.sleep(.005)
    raise AssertionError('scan did not finish')


def test_slow_planning_shares_requests_and_reports_progress():
    from pic_selecter.task_parts import PlanScans
    scans=PlanScans();started=threading.Event();release=threading.Event();calls=[]
    def build(cancel, progress):
        calls.append(1);progress(2,10);started.set();assert release.wait(1)
        return {'plan_id':'verified'}
    first=scans.start(('folder',),build);assert started.wait(1)
    second=scans.start(('folder',),build)
    assert first['scan_id']==second['scan_id']
    assert second['done']==2 and second['total']==10
    release.set()
    assert scan_result(scans,first['scan_id'])['result']=={'plan_id':'verified'}
    assert len(calls)==1


def test_new_scope_cancels_old_scan_before_publishing():
    from pic_selecter.task_parts import PlanScans
    scans=PlanScans();started=threading.Event();release=threading.Event()
    def old(cancel, progress):
        started.set();assert release.wait(1)
        assert cancel()
        return {'plan_id':'obsolete'}
    first=scans.start(('old',),old);assert started.wait(1)
    second=scans.start(('new',),lambda cancel,progress:{'plan_id':'new'})
    release.set()
    assert scan_result(scans,first['scan_id'])['status']=='error'
    assert scan_result(scans,second['scan_id'])['result']=={'plan_id':'new'}


def test_abandoned_scan_expires_and_error_does_not_expose_details():
    from pic_selecter.task_parts import PlanScans
    scans=PlanScans();started=threading.Event();release=threading.Event();expired=threading.Event()
    def build(cancel, progress):
        started.set();assert release.wait(1)
        assert cancel()
        expired.set()
        raise RuntimeError('private content')
    item=scans.start(('folder',),build);assert started.wait(1)
    with scans.lock:
        scans.items[item['scan_id']]['seen']-=121
    release.set()
    assert expired.wait(1)
    result=scan_result(scans,item['scan_id'])
    assert result['status']=='error' and 'private' not in result['error']


def test_plan_request_id_recovers_completed_reply_without_scanning_again():
    from pic_selecter.task_parts import PlanScans
    scans=PlanScans();calls=[]
    def build(cancel,progress):
        calls.append(1)
        return {'plan_id':str(len(calls))}
    first=scans.start(('folder',),build,request_id='a'*32)
    done=scan_result(scans,first['scan_id'])
    assert scans.start(('folder',),build,request_id='a'*32)==done
    assert len(calls)==1
    with pytest.raises(ValueError,match='范围不一致'):
        scans.start(('different',),build,request_id='a'*32)
    fresh=scans.start(('folder',),build,request_id='b'*32)
    assert scan_result(scans,fresh['scan_id'])['result']['plan_id']=='2'


def test_temporary_poll_outage_keeps_scan_alive():
    from pic_selecter.task_parts import PlanScans
    scans=PlanScans();started=threading.Event();release=threading.Event()
    def build(cancel,progress):
        started.set();assert release.wait(1)
        assert not cancel()
        return {'plan_id':'retained'}
    first=scans.start(('folder',),build,request_id='a'*32)
    assert started.wait(1)
    with scans.lock:
        scans.items[first['scan_id']]['seen']-=65
    release.set()
    assert scan_result(scans,first['scan_id'])['status']=='done'


def records(n):
    return [dict(path=f"/{i:04}.HIF", companions=[f"/{i:04}.ARW"]) for i in range(n)]


@pytest.mark.parametrize("size,counts", [(100,[100,100,1]),(150,[150,51]),(0,[201])])
def test_partition_complete_disjoint_and_keeps_companions(size, counts):
    source=records(201)
    parts=partition(source,size)
    assert [len(p) for p in parts] == counts
    assert [r for p in parts for r in p] == source
    assert all(len(r["companions"]) == 1 for p in parts for r in p)


@pytest.mark.parametrize("size", [100, 150])
def test_task_boundary_may_cut_a_burst(size):
    source=records(205)
    parts=partition(source,size)
    assert parts[0][-2:] == source[size-2:size]
    assert parts[1][:4] == source[size:size+4]


def test_queue_overlap_pressure_and_single_heavy_lane():
    jobs={str(i):SimpleNamespace(job_id=str(i),status="queued",worker_active=False) for i in range(4)}
    sample=dict(available=5,memory=60,cpu=20,cores=8)
    launched=[]
    q=PartQueue(jobs,lambda j:launched.append(j.job_id),lambda:None,lambda:sample)
    q.pending=list(jobs)
    q.step();q.step()
    assert launched == ["0"]
    q.local_finished("0");q.stagger_until=0
    sample["memory"]=95;q.step();assert launched == ["0"]
    sample["memory"]=60;q.step();assert launched == ["0","1"]
    q.local_finished("1");q.stagger_until=0;q.step()
    assert launched == ["0","1"]  # max2 including API waits
    q.finished("0");q.stagger_until=0
    jobs["2"].status="cancelled";q.step()
    assert launched == ["0","1","3"]


@pytest.fixture
def isolated(monkeypatch,tmp_path):
    monkeypatch.setattr(server,"DATA",tmp_path/"data")
    monkeypatch.setattr(server,"_WORK_DIR_CACHE",{})
    monkeypatch.setattr(server,"JOBS",{})
    monkeypatch.setattr(server,"SESSIONS",{})
    monkeypatch.setattr(server,"INFOS_BY_JOB",{})
    for name in ("JOB","SESSION","ACTIVE_JOB","LAST_INFOS"):
        monkeypatch.setattr(server,name,None)
    server._bind_thread_job(None)
    return tmp_path


def post(path, data):
    if path == "/api/start" and server.sys.platform == "darwin" and data.get("mode", "copy") in {"copy", "move"} and data.get("folder"):
        root = Path(data["folder"]).parent / "test-archive"
        root.mkdir(exist_ok=True)
        data = {"archive_root": str(root), "archive_layout": "selected_root_v1", **data}
    return server.app.test_client().post(path,json=data,headers={"Origin":"http://localhost"})


def test_background_plan_api_returns_immediately_and_keeps_pair_checks(isolated, monkeypatch):
    from pic_selecter.task_parts import PlanScans
    scans=PlanScans();monkeypatch.setattr(server,'_PART_PLAN_SCANS',scans)
    folder=isolated/'photos';folder.mkdir()
    (folder/'same.JPG').write_bytes(b'image');(folder/'same.ARW').write_bytes(b'raw')
    started=threading.Event();release=threading.Event()
    def verify(*args):
        started.set();assert release.wait(1);return True
    monkeypatch.setattr(server.grouper,'_same_photo_preview',verify)
    data=dict(folder=str(folder),part_size=100,background=True,prefer_preview=True,
              selection_config={'file_check_mode':'content'})
    response=post('/api/task_parts/plan',data)
    assert response.status_code==200 and response.json['status']=='running'
    assert started.wait(1)
    assert post('/api/task_parts/plan',data).json['scan_id']==response.json['scan_id']
    release.set()
    result=scan_result(scans,response.json['scan_id'])
    assert result['status']=='done' and result['result']['count']==1
    import json
    saved=json.loads((isolated/'data'/'part_plans'/(result['result']['plan_id']+'.json')).read_text())
    assert saved['parts'][0][0]['companions']==[str(folder/'same.ARW')]
    assert server.app.test_client().get('/api/task_parts/plan/'+response.json['scan_id']).json['status']=='done'


def test_background_plan_ack_does_not_touch_network_path(isolated,monkeypatch):
    from pic_selecter.task_parts import PlanScans
    scans=PlanScans();monkeypatch.setattr(server,'_PART_PLAN_SCANS',scans)
    def no_path(*args,**kwargs):
        raise AssertionError('filesystem access before background acknowledgement')
    monkeypatch.setattr(server,'Path',no_path)
    monkeypatch.setattr(server,'_build_part_plan',lambda *args,**kwargs:{'plan_id':'ready'})
    data=dict(folder='/network/photos',part_size=100,background=True,request_id='c'*32)
    response=post('/api/task_parts/plan',data)
    assert response.status_code==200
    assert scan_result(scans,response.json['scan_id'])['status']=='done'
    assert post('/api/task_parts/plan',data).json['scan_id']==response.json['scan_id']
    assert post('/api/task_parts/plan',{**data,'request_id':'invalid'}).status_code==400


@pytest.mark.parametrize("engine", ["fast", "expert", "tycoon"])
def test_plan_and_start_are_idempotent_and_frozen(isolated,monkeypatch,engine):
    monkeypatch.setattr(server.grouper, '_same_photo_preview', lambda *args: True)
    folder=isolated/"photos";folder.mkdir()
    for i in range(201):
        (folder/f"{i:04}.JPG").write_bytes(b"photo")
    (folder/"0000.ARW").write_bytes(b"raw")
    plan=post("/api/task_parts/plan",dict(folder=str(folder),part_size=100,file_types=["jpg","raw"],prefer_preview=True)).json
    assert [p["count"] for p in plan["parts"]] == [100,100,1]
    assert [[p["name"] for p in part["previews"]] for part in plan["parts"]] == [
        ["0000.JPG", "0001.JPG", "0002.JPG"], ["0100.JPG", "0101.JPG", "0102.JPG"], ["0200.JPG"]]
    queued=[]
    monkeypatch.setattr(server.PART_QUEUE,"enqueue",lambda j:queued.append(j.job_id))
    from pic_selecter import llm_judge
    monkeypatch.setattr(llm_judge,"active_config",lambda:dict(provider="custom",base_url="https://invalid.local/v1",api_key="qa"))
    monkeypatch.setattr(server.llm_config, "load_config", lambda: {})
    from pic_selecter import provider_pool
    monkeypatch.setattr(provider_pool,"path",lambda:isolated/"no-pool")
    payload=dict(folder=str(folder),part_plan_id=plan["plan_id"],engine=engine,llm_model="qa",mode="copy",file_types=["jpg","raw"],prefer_preview=True,start_request_id="one",history_choice="restart",selection_config={})
    first=post("/api/start",payload)
    assert first.status_code == 200,first.json
    assert len(queued) == 3
    children=list(server.JOBS.values())
    assert len({j.project_id for j in children}) == 1
    assert [len(j.input_manifest) for j in children] == [100,100,1]
    assert children[0].input_manifest[0]["companions"] == [str(folder/"0000.ARW")]
    assert len({id(j.wall_groups) for j in children}) == 3
    listed = {j["part_index"]: j for j in server.app.test_client().get('/api/jobs').json["jobs"]}
    assert [p["name"] for p in listed[2]["previews"]] == ["0100.JPG", "0101.JPG", "0102.JPG"]
    repeat=post("/api/start",payload)
    assert repeat.json["job_id"] == first.json["job_id"]
    assert len(queued) == 3
    (folder/"0001.JPG").write_bytes(b"changed")
    payload["start_request_id"]="two"
    assert post("/api/start",payload).status_code == 409


def test_part_cover_is_scoped_and_independent_of_active_task(isolated, monkeypatch):
    from PIL import Image
    from urllib.parse import urlsplit, parse_qs
    folder=isolated/"photos";folder.mkdir()
    path=folder/"sample.JPG"
    Image.new("RGB",(24,18),"red").save(path)
    monkeypatch.setattr(server,"SESSION",SimpleNamespace(folder=str(isolated/"other")))
    cover=server._part_previews(str(folder),[dict(path=str(path))])[0]
    token=parse_qs(urlsplit(cover["url"]).query)["token"][0]
    assert server._FOLDER_PREVIEW_SIGNER.loads(token)["path"] == str(path)
    response=server.app.test_client().get(cover["url"])
    assert response.status_code == 200 and response.content_type == "image/jpeg"
    assert server.app.test_client().get(cover["url"]+"tampered").status_code == 403


def test_moved_part_cover_uses_only_its_own_saved_thumbnail(isolated):
    from PIL import Image

    folder = isolated / "photos"
    folder.mkdir()
    photo = folder / "moved.JPG"
    thumb = isolated / "data" / "work" / "cover.jpg"
    thumb.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (24, 18), "red").save(thumb)
    member = {"path": str(photo), "thumb": str(thumb)}
    job = server.JobState(folder=str(folder), dry_run=True, job_id="part", project_id="p")
    job.photo_items = [member]
    server.JOBS[job.job_id] = job
    client = server.app.test_client()

    def cover(item, job_id):
        return client.get(server._part_previews(str(folder), [item], job_id=job_id)[0]["url"])

    assert cover(member, job.job_id).data == thumb.read_bytes()
    assert cover(member, None).status_code == 404
    assert cover({"path": str(folder / "another.JPG")}, job.job_id).status_code == 404
    assert cover({"path": str(thumb)}, job.job_id).status_code == 403


def test_child_results_and_output_paths_do_not_collide(isolated):
    folder=str(isolated)
    a=server.JobState(folder=folder,dry_run=True,job_id="a",project_id="p")
    b=server.JobState(folder=folder,dry_run=True,job_id="b",project_id="p")
    server.JOBS.update(a=a,b=b)
    for job in (a,b):
        server._bind_thread_job(job)
        state=server.SessionState(folder=folder,dry_run=True,job_id=job.job_id)
        state.groups=[server.GroupState(images=[job.job_id])]
        server.save_state(state)
    assert server.state_path(folder,"a") != server.state_path(folder,"b")
    assert server.load_state(folder,"a").groups[0].images == ["a"]
    assert server.load_state(folder,"b").groups[0].images == ["b"]
    assert server.infos_cache_path(folder,"a") != server.infos_cache_path(folder,"b")
    assert server._load_session_memory(a)[0].job_id == "a"
    server._bind_thread_job(None)


def test_project_pause_does_not_cancel_another_project(isolated):
    for jid,project in (("a","p"),("b","p"),("c","other")):
        server.JOBS[jid]=server.JobState(folder=str(isolated),dry_run=True,job_id=jid,project_id=project,status="queued")
    assert post("/api/task_parts/control",dict(project_id="p",action="pause")).status_code == 200
    assert [j.status for j in server.JOBS.values()] == ["part-paused","part-paused","queued"]
    assert server._job_to_registry(server.JOBS["a"])["part_hold"] is True


def test_stale_window_cannot_modify_other_child(isolated,monkeypatch):
    monkeypatch.setattr(server,"ACTIVE_JOB","second")
    reply=server.app.test_client().post("/api/choose",json={},headers={"Origin":"http://localhost","X-Task-ID":"first"})
    assert reply.status_code == 409


def test_post_prescreen_progress_is_independent(isolated,monkeypatch):
    monkeypatch.setattr(server,"_PART_GROUPINGS",{})
    for jid in ("a","b"):
        server.JOBS[jid]=server.JobState(folder=str(isolated),dry_run=True,job_id=jid,project_id="p")
    server._grouping_state("a")["status"]="running"
    server._grouping_state("b")["status"]="done"
    client=server.app.test_client()
    assert client.get('/api/grouping_progress?job_id=a').json['status']=="running"
    assert client.get('/api/grouping_progress?job_id=b').json['status']=="done"


def test_registry_restores_part_manifest_without_scanning(isolated,monkeypatch):
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY",raising=False)
    job=server.JobState(folder=str(isolated),dry_run=True,job_id="a",project_id="p",part_index=1,part_count=2,status="queued",input_manifest=records(3))
    server.JOBS["a"]=job
    server.save_jobs_registry(force=True,strict=True)
    server.JOBS.clear()
    monkeypatch.setattr(server.grouper,"scan_folder",lambda *a,**k:pytest.fail("restoration must not scan"))
    server.load_jobs_registry()
    restored=server.JOBS["a"]
    assert restored.status == "part-paused" and restored.part_hold
    assert restored.input_manifest == records(3)


def test_project_statistics_count_requests_once(isolated):
    from flask import Flask
    from pic_selecter import task_statistics as stats
    jobs={}
    for jid in ("a","b"):
        job=server.JobState(folder=str(isolated),dry_run=True,job_id=jid,project_id="p",part_index=1 if jid=="a" else 2,part_count=2,status="done")
        jobs[jid]=job
        run=stats.begin(job)
        stats.activity(run,False,end=True)
        record=dict(job_id=jid,attempt_id=jid,timestamp=1,usage=dict(total_tokens=11,prompt_tokens=10,completion_tokens=1))
        stats.request_record(record);stats.request_record(record)
    app=Flask("parts-statistics")
    stats.install(app,jobs,{},"2.3")
    result=app.test_client().get('/api/statistics').json
    rows=result["editions"]["2.3"]
    job_ids = {row["job_id"] for row in rows["jobs"]}
    assert {"all", "project:p", "a", "b"} <= job_ids
    assert sum(job_id.startswith("date:") for job_id in job_ids) == 1
    assert sum(job_id.startswith("month:") for job_id in job_ids) == 1
    assert len(rows["jobs"]) == len(job_ids) == 6
    assert rows["selected"]["usage"]["total_tokens"] == 22
    assert rows["selected"]["job_id"] == "all"
    for status in ("scoring", "queued", "part-paused", "error", "done(ai-review)", "done(prescreen)"):
        jobs["b"].status = status
        parent = app.test_client().get('/api/statistics?v2_3=project:p').json["editions"]["2.3"]["selected"]
        assert parent["task_state"]["status"] == status


def test_deferred_plan_never_decodes_or_binds_before_task_starts(isolated, monkeypatch):
    folder = isolated / "photos"; folder.mkdir()
    (folder / "same.JPG").write_bytes(b"jpg")
    (folder / "same.ARW").write_bytes(b"raw")
    monkeypatch.setattr(server.grouper, "_same_photo_preview", lambda *a: pytest.fail("planning must not decode"))
    plan = post("/api/task_parts/plan", dict(folder=str(folder), part_size=100,
                file_types=["jpg", "raw"], prefer_preview=True, defer_preparation=True)).json
    assert plan["preparation_pending"] and plan["count"] == 1
    queued = []
    monkeypatch.setattr(server.PART_QUEUE, "enqueue", lambda job: queued.append(job))
    monkeypatch.setattr(server, "_require_engine", lambda *a: None)
    response = post("/api/start", dict(folder=str(folder), part_plan_id=plan["plan_id"], engine="fast",
        file_types=["jpg", "raw"], prefer_preview=True, history_choice="restart"))
    assert response.status_code == 200, response.json
    job = queued[0]
    assert not job.pairing_complete and job.input_manifest is None
    assert job.input_candidates[0]["companions"] == [str(folder / "same.ARW")]
    listed = server.app.test_client().get("/api/jobs").json["jobs"][0]
    assert listed["preparation_pending"] and listed["photo_count"] == 1
    assert server.app.test_client().get(f"/api/job/photos?job_id={job.job_id}").json["total"] == 1


def preparing_job(folder, n=3):
    folder.mkdir()
    for i in range(n):
        (folder / f"{i}.JPG").write_bytes(b"jpg")
        (folder / f"{i}.ARW").write_bytes(b"raw")
    candidates = [server._input_record(str(folder / f"{i}.JPG"), [str(folder / f"{i}.ARW")]) for i in range(n)]
    return server.JobState(folder=str(folder), dry_run=True, job_id="prepare", project_id="p",
        pairing_complete=False, input_candidates=candidates, worker_active=True)


def test_preparation_resumes_saved_pairs_after_cancel_and_registry_reload(isolated, monkeypatch):
    job = preparing_job(isolated / "photos")
    server.JOBS[job.job_id] = job
    server._bind_thread_job(job)
    verified, cached = [], set()
    def verify(path, companions, **kw):
        verified.append(path)
        return [(path, companions)]
    def cache(path, companions, **kw):
        cached.add(path)
        if len(cached) == 1:
            job.cancel_requested = True
    monkeypatch.setattr(server.grouper, "verify_pair", verify)
    monkeypatch.setattr(server.photo_cache, "ensure", cache)
    with pytest.raises(server.CancelledError):
        server._prepare_part_inputs(job)
    assert len(verified) == 1 and job.input_manifest is None and not job.pairing_complete
    assert server._resume_plan(job)["can_resume"]
    monkeypatch.delenv("PIC_SELECTER_NO_REGISTRY", raising=False)
    server.save_jobs_registry(force=True, strict=True)
    server.JOBS.clear(); server.load_jobs_registry()
    restored = server.JOBS["prepare"]
    assert not restored.pairing_complete and restored.input_candidates == job.input_candidates
    restored.cancel_requested = False
    server._bind_thread_job(restored)
    monkeypatch.setattr(server.photo_cache, "ensure", lambda path, *a, **kw: cached.add(path))
    server._prepare_part_inputs(restored)
    assert restored.pairing_complete and len(restored.input_manifest) == 3
    assert len(verified) == 3 and len(cached) == 3
    assert restored.preparation_progress["done"] == 3
    server._bind_thread_job(None)


def test_preparation_separates_wrong_pair_and_rechecks_only_modified_group(isolated, monkeypatch):
    job = preparing_job(isolated / "photos", 2)
    server.JOBS[job.job_id] = job; server._bind_thread_job(job)
    calls = []
    monkeypatch.setattr(server.grouper, "_same_photo_preview", lambda *a: calls.append(a) or False)
    monkeypatch.setattr(server.photo_cache, "ensure", lambda *a, **kw: None)
    server._prepare_part_inputs(job)
    assert len(job.input_manifest) == 4
    assert all(not row["companions"] for row in job.input_manifest)
    (isolated / "photos" / "1.ARW").write_bytes(b"changed")
    job.pairing_complete = False
    server._prepare_part_inputs(job)
    assert len(calls) == 3  # Two original checks, only one changed group.
    server._bind_thread_job(None)


def test_cache_failure_keeps_verified_pair_checkpoint_without_publishing_manifest(isolated, monkeypatch):
    import errno
    job = preparing_job(isolated / "photos", 1)
    server.JOBS[job.job_id] = job; server._bind_thread_job(job)
    calls = []
    monkeypatch.setattr(server.grouper, "verify_pair", lambda p, c, **kw: calls.append(p) or [(p, c)])
    monkeypatch.setattr(server.photo_cache, "ensure", lambda *a, **kw: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    with pytest.raises(OSError):
        server._prepare_part_inputs(job)
    assert job.input_manifest is None and not job.pairing_complete
    assert job.preparation_progress["done"] == 0
    monkeypatch.setattr(server.photo_cache, "ensure", lambda *a, **kw: None)
    server._prepare_part_inputs(job)
    assert job.pairing_complete and len(calls) == 1
    server._bind_thread_job(None)


def test_preparation_disk_loss_never_marks_complete(isolated, monkeypatch):
    job = preparing_job(isolated / "photos", 1)
    server.JOBS[job.job_id] = job; server._bind_thread_job(job)
    (isolated / "photos" / "0.ARW").unlink()
    with pytest.raises(OSError, match="离线"):
        server._prepare_part_inputs(job)
    assert not job.pairing_complete
    server._bind_thread_job(None)


def test_single_decode_failure_continues_and_is_retried_on_prepare_resume(isolated, monkeypatch):
    job = preparing_job(isolated / 'photos')
    server.JOBS[job.job_id] = job; server._bind_thread_job(job)
    monkeypatch.setattr(server.grouper, 'verify_pair', lambda p, c, **kw: [(p, c)])
    failed = job.input_candidates[1]['path']
    cached = []
    def cache(path, *args, **kw):
        if path == failed:
            raise server.image_io.ImageDecodeError('unsupported variant')
        cached.append(path)
    monkeypatch.setattr(server.photo_cache, 'ensure', cache)
    server._prepare_part_inputs(job)
    assert job.pairing_complete and len(job.input_manifest) == 3
    assert len(cached) == 2 and job.preparation_progress['done'] == 3
    assert job.skipped[0][0] == failed
    assert job.preparation_progress['failures'] == job.skipped
    page = server.app.test_client().get('/api/job/photos?job_id=prepare').json
    assert 'unsupported variant' in page['items'][1]['thumb_error']
    job.pairing_complete = False
    monkeypatch.setattr(server.photo_cache, 'ensure', lambda *args, **kw: None)
    server._prepare_part_inputs(job)
    assert not job.skipped and not job.preparation_progress['failures']
    assert job.preparation_progress['cached'] == 3
    server._bind_thread_job(None)


def test_source_disappearing_during_decode_is_not_skipped(isolated, monkeypatch):
    job = preparing_job(isolated / 'photos', 1)
    server.JOBS[job.job_id] = job; server._bind_thread_job(job)
    monkeypatch.setattr(server.grouper, 'verify_pair', lambda p, c, **kw: [(p, c)])
    def fail(path, *args, **kw):
        from pathlib import Path
        Path(path).unlink()
        raise server.image_io.ImageDecodeError('read failed')
    monkeypatch.setattr(server.photo_cache, 'ensure', fail)
    with pytest.raises(OSError, match='连接中断'):
        server._prepare_part_inputs(job)
    assert not job.skipped and not job.pairing_complete
    server._bind_thread_job(None)


def test_decoder_upgrade_rechecks_old_pairing_but_keeps_cached_inputs(isolated, monkeypatch):
    import json
    job = preparing_job(isolated / 'photos', 1)
    server.JOBS[job.job_id] = job; server._bind_thread_job(job)
    calls = []
    monkeypatch.setattr(server.grouper, 'verify_pair', lambda p, c, **kw: calls.append(p) or [(p,c)])
    monkeypatch.setattr(server.photo_cache, 'ensure', lambda *args, **kw: None)
    server._prepare_part_inputs(job)
    journal = server._task_dir(job.folder, job.job_id) / 'preparation.json'
    saved = json.loads(journal.read_text())
    next(iter(saved['entries'].values())).pop('decoder_version')
    journal.write_text(json.dumps(saved))
    job.pairing_complete = False
    server._prepare_part_inputs(job)
    assert len(calls) == 2
    assert job.pairing_complete and len(job.input_manifest) == 1
    server._bind_thread_job(None)


def test_queue_overlaps_preparation_local_and_api_but_limits_same_disk():
    jobs = {str(i): SimpleNamespace(job_id=str(i), status="queued", worker_active=False,
        folder="/same", pairing_complete=False, cancel_requested=False) for i in range(4)}
    local, prep = [], []
    q = PartQueue(jobs, lambda j: local.append(j.job_id), lambda: True,
                  lambda: dict(available=16, memory=40, cpu=20), prepare=lambda j: prep.append(j.job_id))
    q._device = lambda j: j.folder
    q.pending = list(jobs)
    q.step(); q.step()
    assert prep == ["0"]  # The same disk has one preparation reader.
    jobs["0"].pairing_complete = True; q.prepared("0")
    q.step(); q.step()
    assert local == ["0"] and prep == ["0", "1"]
    jobs["2"].folder = "/other"
    q.step()
    assert prep == ["0", "1", "2"]
    q.step(); assert len(q.running) == 3
    jobs["1"].pairing_complete = True; q.prepared("1")
    q.step(); assert local == ["0"]  # Heavy local stage is still occupied.
    q.local_finished("0"); q.stagger_until = 0; q.step()
    assert local == ["0", "1"]  # Task 0 may wait on API while task 1 computes.
    assert q.preparing == {"2": "/other"}


def test_preparation_display_does_not_reuse_old_scanning_progress():
    job = server.JobState(folder="/qa", dry_run=True, pairing_complete=False,
        input_candidates=records(10), status="checking", scan_done=10, scan_total=10,
        preparation_progress=dict(done=2, cached=3, label="第一步 · 配对核验", path="/2.HIF"))
    progress = server._processing_progress(job)
    assert (progress["stage"], progress["done"], progress["total"], progress["unit"]) == ("preparation", 2, 10, "组")
    assert "已缓存 3 张" in progress["label"]


def test_preparation_thumbnails_appear_as_cache_finishes_without_mutating_candidates(isolated, monkeypatch):
    import copy
    job = preparing_job(isolated / "photos", 1)
    server.JOBS[job.job_id] = job
    before = copy.deepcopy(job.input_candidates)
    monkeypatch.setattr(server.photo_cache, "lookup", lambda *a, **kw: dict(
        source_metadata=dict(exif_summary=dict(iso=100, width=6000, height=4000))))
    page = server.app.test_client().get('/api/job/photos?job_id=prepare').json
    assert page["items"][0]["thumb_ready"]
    assert page["items"][0]["metadata"]["width"] == 6000
    assert job.input_candidates == before


def test_cancel_during_pair_decode_never_caches_false_mismatch(isolated, monkeypatch):
    from PIL import Image
    job = preparing_job(isolated / "photos", 1)
    group = job.input_candidates[0]
    cancelled = [False]
    calls = []
    def decode(path, **kw):
        calls.append(path)
        if len(calls) == 1:
            cancelled[0] = True
            raise InterruptedError("cancelled")
        return Image.new('RGB', (64, 64), 'red')
    monkeypatch.setattr(server.grouper.image_io, 'open_image', decode)
    server.grouper._compare_preview.cache_clear()
    with pytest.raises(server.CancelledError):
        server.grouper.verify_pair(group['path'], group['companions'], cancel_check=lambda: cancelled[0])
    cancelled[0] = False
    pairs = server.grouper.verify_pair(group['path'], group['companions'], cancel_check=lambda: cancelled[0])
    assert pairs == [(group['path'], group['companions'])]
    assert len(calls) == 3
    server.grouper._compare_preview.cache_clear()


@pytest.mark.parametrize("header,kind,prefix", [
    (b"jpg", "header_corrupt", "文件开头不符合任何已知图像格式，无法解码（unsupported variant"),  # G6：原因按实际写
    (b"\xff\xd8\xff", None, "缓存读取失败：unsupported variant"),  # 与夹具同长，JPEG 签名
])
def test_decode_failure_reason_is_classified_by_file_header(isolated, monkeypatch, header, kind, prefix):
    """CP21-G4：准备阶段解码失败后读文件头；签名都对不上才归入 header_corrupt 类，并保留原异常细节（G6 起原因文字按实际写）。"""
    job = preparing_job(isolated / 'photos')
    server.JOBS[job.job_id] = job; server._bind_thread_job(job)
    monkeypatch.setattr(server.grouper, 'verify_pair', lambda p, c, **kw: [(p, c)])
    failed = job.input_candidates[1]['path']
    stat = os.stat(failed)
    Path(failed).write_bytes(header)  # 同长度改写并恢复 mtime，不触发“照片在读取期间发生变化”
    os.utime(failed, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    def cache(path, *args, **kw):
        if path == failed:
            raise server.image_io.ImageDecodeError('unsupported variant')
    monkeypatch.setattr(server.photo_cache, 'ensure', cache)
    server._prepare_part_inputs(job)
    assert job.pairing_complete and job.skipped[0][0] == failed
    assert job.skipped[0][1].startswith(prefix)
    assert server._skipped_sample(job.skipped)[0]['kind'] == kind
    server._bind_thread_job(None)
