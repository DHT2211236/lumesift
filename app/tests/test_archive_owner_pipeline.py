"""Real JPEG/start/worker/prescreen/thread/archive flow; only model/API boundaries stubbed."""
import time
from pathlib import Path
import pytest
import app as server
from pic_selecter import hybrid_pipeline, llm_judge, provider_pool, vision
from test_archive_destination import env, picture, post
from test_rating_preferences import score

FIELDS = ('archive_parent', 'archive_owner', 'archive_root', 'archive_layout')


def wait_for(predicate):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if predicate(): return
        time.sleep(.02)
    pytest.fail('fixture worker did not settle')


@pytest.fixture
def pipeline(env, monkeypatch):
    # JPEG decoding, scans, API handlers, threads and file transfers are real.
    monkeypatch.setattr(server, '_require_engine', lambda _: None)
    monkeypatch.setattr(vision, 'enrich_isolated', lambda info, *a, **kw: info)
    monkeypatch.setattr(provider_pool, 'path', lambda: env[0] / 'no-pool')
    monkeypatch.setattr(llm_judge, 'active_config', lambda: dict(provider='mock', base_url='https://mock.invalid', api_key=''))
    monkeypatch.setattr(server.sys, 'platform', 'darwin')
    monkeypatch.setattr(server, '_GROUPING', dict(status='idle', groups=[], total=0, multi=0, error=None))
    monkeypatch.setattr(server, '_PART_GROUPINGS', {})
    monkeypatch.setattr(server, '_TASK_LOCKS', {})
    monkeypatch.setattr(server, '_TASK_READERS', {})
    def local_scoring(infos, **kwargs):
        return [dict(images=[i.path], best=i.path, scores={i.path:score(n, '123')}) for n,i in enumerate(infos)]
    monkeypatch.setattr(hybrid_pipeline, 'run', local_scoring)
    folder = env[0]
    originals = [picture(folder / f'{n}.jpg') for n in range(3)]
    return folder, {p:Path(p).read_bytes() for p in originals}


def start(pipeline, engine, mode):
    folder, _ = pipeline
    response = post('/api/start', dict(folder=str(folder), archive_parent=str(folder), engine=engine,
        mode=mode, dry_run=False, history_choice='restart', llm_model='fixture', face_aware=False,
        selection_config=dict(preset='custom', weights=dict(exposure=100), archive_layout='levels_0123', star_mapping='123')))
    assert response.status_code == 200, response.json
    job = server.JOBS[response.json['job_id']]
    wait_for(lambda:not job.worker_active)
    assert job.status.startswith('done'), (job.status, job.error)
    state = server.SESSIONS[job.job_id]
    assert state.archive_owner == job.archive_owner and state.archive_owner
    return job, state


def confirm(state):
    response = server.app.test_client().post('/api/confirm_prescreen', json={},
        headers={'Origin':'http://localhost', 'X-Task-ID':state.job_id})
    assert response.status_code == 200 and response.json['async'], response.json
    wait_for(lambda:server._grouping_state(state.job_id)['status'] != 'running')
    return server.SESSIONS[state.job_id]


def assert_outputs(job, state, originals, mode):
    assert all(g.applied for g in state.groups)
    receipts = [e for g in state.groups for e in g.move_log if e.get('kind') in {'winner','loser','score'}]
    assert len(receipts) == len(originals)
    assert {e['src'] for e in receipts} == set(originals)
    for entry in receipts:
        assert Path(entry['dst']).is_file()
        assert Path(entry['dst']).is_relative_to(Path(job.archive_root))
        if state.engine != 'tycoon': assert Path(entry['dst']).read_bytes() == originals[entry['src']]
        assert Path(entry['src']).exists() == (mode == 'copy')
    if mode == 'copy': assert all(Path(p).read_bytes() == original for p,original in originals.items())
    assert len(list(Path(job.archive_root).rglob('*.jpg'))) == len(originals)
    assert tuple(getattr(job,n) for n in FIELDS) == tuple(getattr(state,n) for n in FIELDS)
    assert job.session_phase == 'complete'


@pytest.mark.parametrize('engine', ['fast', 'expert', 'tycoon'])
@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_actual_start_worker_prescreen_archive_reload(pipeline, engine, mode):
    job, initial = start(pipeline, engine, mode)
    before = pipeline[1]
    if engine != 'tycoon':
        assert not initial.groups
        assert set(initial.prescreen_rejected) == set(before)
        state = confirm(initial)
        assert server._grouping_state(job.job_id)['status'] == 'done'
    else:
        # Deep mode has no prescreen; use the real review/accept/archive endpoints.
        accepted = post('/api/ai_review/scores/accept', dict(job_id=job.job_id, policy='use_ai'))
        assert accepted.status_code == 200, accepted.json
        applied = post('/api/ai_review/apply', {})
        assert applied.status_code == 200 and applied.json['ok'], applied.json
        state = server.SESSIONS[job.job_id]
    assert_outputs(job,state,before,mode)
    disk = server.load_state(job.folder, job.job_id)
    server._save_session_memory(state)
    memory, _ = server._load_session_memory(job)
    for restored in (disk,memory):
        assert tuple(getattr(restored,n) for n in FIELDS) == tuple(getattr(job,n) for n in FIELDS)
        assert all(g.applied and g.move_log for g in restored.groups)
    server.SESSIONS.pop(job.job_id)
    server.SESSION = None
    response = post('/api/activate', {'job_id':job.job_id})
    assert response.status_code == 200
    assert server.SESSION.archive_owner == job.archive_owner
    assert_outputs(job,server.SESSION,before,mode)


@pytest.mark.parametrize('mode',['copy','move'])
def test_async_archive_failure_never_reports_group_done_or_adopts_missing_owner(pipeline, mode):
    job, state = start(pipeline,'fast',mode)
    state.archive_owner = ''  # Previously corrupt snapshot must not adopt job's identity.
    rebuilt = confirm(state)
    progress = server._grouping_state(job.job_id)
    assert progress['status']=='error' and '归档未完成' in progress['error']
    assert rebuilt.archive_owner == '' and not any(g.applied or g.move_log for g in rebuilt.groups)
    response=server.app.test_client().get('/api/group',query_string={'job_id':job.job_id})
    assert response.status_code==409 and response.json['code']=='ARCHIVE_INCOMPLETE'
    assert response.json['done'] is False and len(response.json['pending_groups'])==3
    assert job.session_phase=='write'
    assert not list(Path(job.archive_root).rglob('*.jpg'))
    assert all(Path(p).read_bytes()==before for p,before in pipeline[1].items())
    assert server.load_state(job.folder,job.job_id).archive_owner == ''


@pytest.mark.parametrize('engine',['fast','expert'])
@pytest.mark.parametrize('mode',['copy','move'])
def test_original_target_failure_retry_survives_reload_without_duplicate_transfers(pipeline,monkeypatch,engine,mode):
    job, initial = start(pipeline,engine,mode)
    original_transfer=server._do_transfer
    failed={'active':True,'path':sorted(pipeline[1])[1]}
    def transient(src,dst,action):
        if failed['active'] and src==failed['path']:
            return False,'fixture destination temporarily unavailable'
        return original_transfer(src,dst,action)
    monkeypatch.setattr(server,'_do_transfer',transient)
    state=confirm(initial)
    assert server._grouping_state(job.job_id)['status']=='error'
    assert sum(g.applied for g in state.groups)==2
    committed=[dict(e) for g in state.groups for e in g.move_log]
    owner=state.archive_owner
    server._save_session_memory(state)
    server.SESSIONS.pop(job.job_id);server.SESSION=None
    assert post('/api/activate',{'job_id':job.job_id}).status_code==200
    assert server.SESSION.archive_owner==owner
    failed['active']=False
    retried=server.app.test_client().post('/api/confirm_prescreen',json={},
        headers={'Origin':'http://localhost','X-Task-ID':job.job_id})
    assert retried.status_code==200 and retried.json['async'] is False,retried.json
    assert server._grouping_state(job.job_id)['status']=='done'
    assert_outputs(job,server.SESSION,pipeline[1],mode)
    assert all(e in [entry for g in server.SESSION.groups for entry in g.move_log] for e in committed)
    assert post('/api/confirm_prescreen',{}).status_code==200
    assert len(list(Path(job.archive_root).rglob('*.jpg')))==3
    assert server.app.test_client().get('/api/group').json['done'] is True


@pytest.mark.parametrize('mode',['copy','move'])
def test_partition_children_run_prescreen_and_merge_keep_same_saved_owner(pipeline,monkeypatch,mode):
    import json
    import threading
    import uuid
    from types import SimpleNamespace
    folder,before=pipeline
    pairs=server.grouper.scan_folder(str(folder),verify_companions=False)
    records=[server._input_record(p,c) for p,c in pairs]
    token=uuid.uuid4().hex
    plan=dict(folder=str(folder),file_types=['jpg','hif','raw'],prefer_preview=False,recursive=True,
              parts=[records[:1],records[1:]],part_size=100,created_at=time.time(),preparation_pending=False)
    server._atomic_json_write(server.DATA/'part_plans'/(token+'.json'),plan)
    queued=[]
    queue=SimpleNamespace(enqueue=lambda j:queued.append(j),finished=lambda _:None,local_finished=lambda _:None,
                          prioritize=lambda _:True,heavy=None,lock=threading.Lock())
    def local_finished(jid):
        with queue.lock:
            if queue.heavy == jid:
                queue.heavy = None
    queue.local_finished = local_finished
    monkeypatch.setattr(server,'PART_QUEUE',queue)
    response=post('/api/start',dict(folder=str(folder),archive_parent=str(folder),engine='fast',mode=mode,
        dry_run=False,history_choice='restart',part_plan_id=token,face_aware=False,
        selection_config=dict(preset='custom',weights=dict(exposure=100),file_check_mode='content')))
    assert response.status_code==200 and len(queued)==2,response.json
    owner=queued[0].archive_owner
    assert owner and all(j.archive_owner==owner for j in queued)
    for job in queued:
        job.worker_active=True
        server._launch_part(job)
        wait_for(lambda:not job.worker_active)
        assert job.status.startswith('done'),job.error
        assert post('/api/activate',dict(job_id=job.job_id)).status_code==200
        rebuilt=confirm(server.SESSIONS[job.job_id])
        assert rebuilt.archive_owner==owner and all(g.applied for g in rebuilt.groups)
    # Registry reload plus merged activation use real child snapshots and the same owner.
    monkeypatch.delenv('PIC_SELECTER_NO_REGISTRY',raising=False)
    server.save_jobs_registry(force=True,strict=True)
    ids=[j.job_id for j in queued]
    project_id=queued[0].project_id
    server.JOBS.clear();server.SESSIONS.clear();server.SESSION=server.JOB=server.ACTIVE_JOB=None
    server.load_jobs_registry()
    assert all(server.JOBS[jid].archive_owner==owner for jid in ids)
    merged=post('/api/activate',dict(job_id='project:'+project_id))
    assert merged.status_code==200,merged.json
    assert server.JOB.archive_owner==owner and server.SESSION.archive_owner==owner
    assert all(child.archive_owner==owner for child in server.SESSION._part_sessions.values())
    assert_outputs(server.JOB,server.SESSION,before,mode)
