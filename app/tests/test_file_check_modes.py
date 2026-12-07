"""Generated photos only: saved analysis identities stay separate from operations."""
import copy
import json
import os
import threading
import time
from dataclasses import asdict
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

import app as server
from pic_selecter import (edition, file_checks, file_transfers, grouper, image_io,
                         photo_cache, rater, rating_decisions_v2 as ratings,
                         selection, scoring_pipeline_v42 as wire, grouping_v23,
                         local_models_v23)
from test_archive_destination import env, post
from test_rating_preferences import score


@pytest.fixture(autouse=True)
def checks_isolated(tmp_path, monkeypatch):
    token = file_checks.bind('content')
    monkeypatch.setattr(photo_cache, 'ROOT', tmp_path / 'previews')
    monkeypatch.setattr(edition, 'LEGACY_REGISTRY', tmp_path / 'no-legacy')
    yield
    server._bind_thread_job(None)
    file_checks._MODE.reset(token)


def picture(path, pattern=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new('RGB', (160, 120), 'white')
    draw = ImageDraw.Draw(image)
    if pattern:
        draw.ellipse((15, 5, 150, 105), fill='black')
        draw.rectangle((0, 50, 90, 120), fill='red')
    else:
        draw.rectangle((0, 0, 70, 80), fill='black')
        draw.line((0, 115, 155, 0), fill='blue', width=12)
    image.save(path, 'JPEG')
    return str(path)


def prepared_job(env, policy='filename', *, pair=True):
    folder, _ = env
    path = picture(folder / 'one.jpg')
    companions = []
    if pair:
        raw = folder / 'one.ARW'
        raw.write_bytes(b'generated-raw-placeholder')
        companions.append(str(raw))
    candidate = server._input_record(path, companions, file_check_mode=policy)
    job = server.JobState(folder=str(folder), dry_run=True, job_id='checks', project_id='parts',
        selection_config=selection.normalize({'file_check_mode':policy}),
        input_candidates=[candidate], pairing_complete=False)
    server.JOBS[job.job_id] = job
    server._bind_thread_job(job)
    return job, path, companions


def state_fixture(env, policy, *, pair=False, original=False):
    folder, root = env
    path = picture(folder / 'one.jpg')
    companions = []
    if pair:
        raw = folder / 'one.ARW';raw.write_bytes(b'generated-raw-placeholder')
        companions.append(str(raw))
    if original:
        assert rater.write_rating(path, 2)[0] is None
        if companions:
            assert rater.write_rating(companions[0], 5)[0] is None
    record = photo_cache.ensure(path, companions, folder=folder, file_check_mode=policy)
    group = server.GroupState(images=[path], ai_scores={path:score(1)}, finished=True)
    config = {'file_check_mode':policy, 'star_mapping':'123'}
    state = server.SessionState(folder=str(folder), dry_run=False, mode='copy', engine='tycoon',
        tycoon_ai=True, job_id='checks', archive_root=str(root), archive_layout='selected_root_v1',
        selection_config=config, companions={path:companions}, groups=[group])
    server.SESSIONS[state.job_id] = state
    server.JOBS[state.job_id] = server.JobState(folder=str(folder), dry_run=False, job_id=state.job_id,
        selection_config=config, archive_root=str(root), archive_layout='selected_root_v1')
    result = ratings.accept(state, 'use_ai', [])
    assert result['accepted'], result
    return state, group, path, record


def versions(group):
    return {ratings.photo_id(p):d['version'] for p,d in group.rating_decisions.items()}


def test_enum_defaults_and_invalid_rejected():
    assert selection.normalize()['file_check_mode'] == 'filename'
    assert selection.normalize({'file_check_mode':'content'})['file_check_mode'] == 'content'
    assert file_checks.saved({}) == 'content'
    assert selection.normalize({'file_check_mode':'filename'})['file_check_mode'] == 'filename'
    for value in ('fast', '', None, False, [], {}):
        with pytest.raises(ValueError):
            selection.normalize({'file_check_mode':value})


def test_filename_scan_roles_conflicts_case_and_directory(env, monkeypatch):
    folder, _ = env
    for name in ('a.ARW','a.JPG','a.HIF','b.ARW','b.JPG','b.jpeg','C.ARW','c.JPG','d.ARW','sub/d.JPG'):
        p=folder/name;p.parent.mkdir(exist_ok=True);p.write_bytes(b'fixture')
    monkeypatch.setattr(grouper, '_same_photo_preview', lambda *a:pytest.fail('filename must not pHash pairs'))
    pairs = grouper.scan_folder(str(folder), file_check_mode='filename')
    merged = [(Path(p).name, sorted(Path(c).name for c in cs)) for p,cs in pairs if cs]
    assert merged == [('a.HIF',['a.ARW','a.JPG'])]
    assert len(pairs) == 8
    assert sorted(p for p,cs in pairs for p in (p,*cs)) == sorted(str(p) for p in folder.rglob('*') if p.is_file())


def test_real_preparation_analysis_and_model_fallback_never_hash_pair_or_content(env, monkeypatch):
    job,path,companions=prepared_job(env)
    calls=[]
    monkeypatch.setattr(grouper, '_same_photo_preview', lambda *a:pytest.fail('unexpected content pairing'))
    monkeypatch.setattr(photo_cache, '_source_hashes', lambda *a:pytest.fail('unexpected full source SHA'))
    monkeypatch.setattr(ratings, 'identity', lambda *a:pytest.fail('unexpected content identity'))
    real_read=Path.read_bytes
    def no_whole_read(p):
        assert str(p) not in {path,*companions}, 'preparation must not read a whole original for a digest/rating'
        return real_read(p)
    monkeypatch.setattr(Path,'read_bytes',no_whole_read)
    server._prepare_part_inputs(job)
    assert job.pairing_complete and len(job.input_manifest)==1
    cached=photo_cache.lookup(path, companions, file_check_mode='filename')
    assert cached['identity_kind']=='filename_attributes_v1' and not cached['write_identities']
    assert cached['fingerprint'].startswith('filename:')
    infos,skipped=grouper.compute_infos(job.folder, workers=1, engine='tycoon',
        file_pairs=[(path,companions)], file_check_mode='filename')
    assert not skipped and infos[0].file_check_mode=='filename'
    assert not infos[0].companions_verified
    assert wire.fingerprint(infos[0])==cached['fingerprint']
    assert grouping_v23._key(infos[0])
    with local_models_v23._rgb(infos[0]) as image:
        assert image.size==(160,120)
    assert wire.image_preview(path,tuple(companions),cached['fingerprint'],256,'filename').startswith('data:image/')
    # No cache: explicit info mode must also reach image_io's companion fallback.
    monkeypatch.setattr(photo_cache,'ROOT',photo_cache.ROOT/'empty')
    with grouper._load_image_for_analysis(companions[0],[path],file_check_mode='filename') as image:
        assert image.size==(160,120)
    config=selection.normalize({'preset':'light','file_check_mode':'filename'})
    selection.enrich(infos[0],config,expert=False)
    assert photo_cache.lookup(path,companions,file_check_mode='filename')['info']['file_check_mode']=='filename'


def test_content_real_phash_384_splits_different_frames_and_hashes_sources(env, monkeypatch):
    job,path,companions=prepared_job(env,'content')
    other=picture(Path(job.folder)/'other.jpg',1)
    raw=companions[0];real_open=image_io.open_image;decoded=[]
    def decode(p,**kw):
        decoded.append((str(p),kw.get('max_side')))
        return real_open(other if str(p)==raw else p,**kw)
    monkeypatch.setattr(image_io,'open_image',decode)
    hashed=[];source_hashes=photo_cache._source_hashes
    def hashes(p,cs):
        hashed.append((p,list(cs)))
        return source_hashes(p,cs)
    monkeypatch.setattr(photo_cache,'_source_hashes',hashes)
    grouper._compare_preview.cache_clear()
    server._prepare_part_inputs(job)
    assert len(job.input_manifest)==2
    assert (raw,384) in decoded and (path,384) in decoded
    assert {p for p,_ in hashed}=={path,raw}
    for p in (path,raw):
        record=photo_cache.lookup(p,[],file_check_mode='content')
        assert record['identity_kind']=='content_sha256' and len(record['write_identities'][p])==64
    combined=source_hashes(path,[raw])[1]
    assert {path,raw,str(rater.sidecar_path(path))} <= combined.keys()


@pytest.mark.parametrize('change',['size','mtime','sidecar_add','sidecar_edit','sidecar_remove','companion_add','companion_remove'])
def test_filename_attribute_and_set_changes_invalidate_cache_and_block_operations(env, monkeypatch, change):
    folder,_=env
    path=picture(folder/'one.jpg');raw=folder/'one.ARW';raw.write_bytes(b'raw')
    side=rater.sidecar_path(path)
    if change in {'sidecar_edit','sidecar_remove'}:side.write_bytes(rater.xmp_packet(1).encode())
    photo_cache.ensure(path,[str(raw)],folder=folder,file_check_mode='filename')
    baseline=file_checks.weak_identity(path,[str(raw)])
    if change=='size':Path(path).write_bytes(b'changed')
    elif change=='mtime':os.utime(path,ns=(1,2))
    elif change=='sidecar_add':side.write_bytes(b'new')
    elif change=='sidecar_edit':side.write_bytes(b'changed')
    elif change=='sidecar_remove':side.unlink()
    elif change=='companion_add':(folder/'one.HIF').write_bytes(b'new')
    elif change=='companion_remove':raw.unlink()
    assert photo_cache.lookup(path,[str(raw)],file_check_mode='filename') is None
    with pytest.raises(ValueError):photo_cache.source_fingerprint(path,[str(raw)],file_check_mode='filename')
    state=server.SessionState(folder=str(folder),dry_run=False,selection_config={'file_check_mode':'filename'},companions={path:[str(raw)]})
    d={'weak_identity':baseline,'file_check_mode':'filename'}
    with pytest.raises(ValueError):ratings.verified_identities(state,path,d)
    with pytest.raises(ValueError):ratings.acceptance_identity(state,path)


def test_weak_limit_is_explicit_and_strict_detects_same_size_mtime_replacement(env):
    state,g,path,_=state_fixture(env,'filename')
    d=g.rating_decisions[path]
    old=Path(path).stat();data=bytearray(Path(path).read_bytes());data[-10]^=1
    Path(path).write_bytes(data);os.utime(path,ns=(old.st_atime_ns,old.st_mtime_ns))
    assert ratings.verified_identities(state,path,d)==d['weak_identity']
    state.selection_config['file_check_mode']='content'
    d['file_identities']={path:'0'*64,str(rater.sidecar_path(path)):None}
    with pytest.raises(ValueError):ratings.verified_identities(state,path,d)


def test_mode_cache_and_features_isolated_and_filename_to_content_reverifies(env, monkeypatch):
    folder,_=env;path=picture(folder/'one.jpg')
    fast=photo_cache.ensure(path,file_check_mode='filename')
    assert photo_cache.lookup(path,file_check_mode='content') is None
    strict=photo_cache.ensure(path,file_check_mode='content')
    assert fast['image']!=strict['image'] and fast['fingerprint']!=strict['fingerprint']
    infos=[grouper.ImageInfo(path=path,phash='',file_check_mode=m) for m in ('content','filename')]
    assert grouping_v23._key(infos[0])!=grouping_v23._key(infos[1])
    assert wire.fingerprint(infos[0])!=wire.fingerprint(infos[1])
    cache=folder/'infos.json'
    grouper._save_infos_cache(str(cache),'tycoon','standard',True,[infos[1]])
    calls=[];process=grouper._process_one
    def one(*args):calls.append(args[-1]);return process(*args)
    monkeypatch.setattr(grouper,'_process_one',one)
    result,errors=grouper.compute_infos(str(folder),workers=1,engine='tycoon',file_pairs=[(path,[])],cache_path=str(cache),file_check_mode='content')
    assert not errors and calls==['content'] and result[0].file_check_mode=='content'


@pytest.mark.parametrize('policy',['filename','content'])
def test_plan_start_parts_registry_state_memory_and_reanalysis_info_keep_mode(env, monkeypatch, policy):
    folder,_=env
    for n in range(101):picture(folder/f'{n:03}.jpg')
    plan=post('/api/task_parts/plan',dict(folder=str(folder),part_size=100,defer_preparation=True,
        selection_config={'file_check_mode':policy})).json
    assert plan['file_check_mode']==policy and [p['count'] for p in plan['parts']]==[100,1]
    queued=[];monkeypatch.setattr(server.PART_QUEUE,'enqueue',lambda j:queued.append(j))
    payload=dict(folder=str(folder),part_plan_id=plan['plan_id'],mode='rate',engine='fast',history_choice='restart',
        selection_config={'file_check_mode':policy})
    result=post('/api/start',payload)
    assert result.status_code==200,result.json
    assert result.json['file_check_mode']==policy and len(queued)==2
    assert all(j.file_check_mode==policy and j.input_manifest is None for j in queued)
    monkeypatch.delenv('PIC_SELECTER_NO_REGISTRY',raising=False)
    server.save_jobs_registry(force=True,strict=True)
    server.JOBS.clear();server.load_jobs_registry()
    for job in server.JOBS.values():
        assert job.file_check_mode==policy
        server._bind_thread_job(job)
        assert server._resume_plan(job)['can_resume']
    job=next(iter(server.JOBS.values()));path=job.input_candidates[0]['path']
    state=server.SessionState(folder=str(folder),dry_run=False,mode='rate',job_id=job.job_id,
        selection_config=copy.deepcopy(job.selection_config),groups=[server.GroupState(images=[path])])
    server.save_state(state)
    assert server.load_state(str(folder),job.job_id).file_check_mode==policy
    server._save_session_memory(state)
    saved,_=server._load_session_memory(job)
    assert saved.file_check_mode==policy
    assert server._infos_from_state(saved)[0].file_check_mode==policy
    response=server.app.test_client().get('/api/job',query_string={'job_id':job.job_id})
    assert response.json['file_check_mode']==policy
    wrong=copy.deepcopy(payload);wrong['selection_config']['file_check_mode']='content' if policy=='filename' else 'filename'
    assert post('/api/start',wrong).status_code==409


def test_filename_preparation_checkpoint_reload_and_mode_mismatch(env,monkeypatch):
    job,path,cs=prepared_job(env)
    monkeypatch.setattr(photo_cache,'_source_hashes',lambda *a:pytest.fail('full SHA on fast resume'))
    monkeypatch.setattr(grouper,'_same_photo_preview',lambda *a:pytest.fail('pair hash on fast resume'))
    server._prepare_part_inputs(job)
    cp=server._task_dir(job.folder,job.job_id)/'preparation.json'
    assert json.loads(cp.read_text())['file_check_mode']=='filename'
    monkeypatch.delenv('PIC_SELECTER_NO_REGISTRY',raising=False)
    server.save_jobs_registry(force=True,strict=True);server.JOBS.clear();server.load_jobs_registry()
    restored=server.JOBS[job.job_id];server._bind_thread_job(restored)
    server._prepare_part_inputs(restored)
    assert restored.input_manifest==job.input_manifest
    restored.selection_config['file_check_mode']='content'
    with pytest.raises(ValueError,match='检查方式'):server._prepare_part_inputs(restored)


def test_historical_content_checkpoints_and_preview_remain_usable(env):
    folder,_=env;path=picture(folder/'one.jpg')
    info=grouper.ImageInfo(path=path,phash='abc')
    config={'engine':'tycoon','selection_config':{'preset':'light'}}
    old_hash=server._checkpoint_fingerprint(config,[info])
    current=copy.deepcopy(config);current['selection_config']['file_check_mode']='content'
    assert server._checkpoint_fingerprint(current,[info])==old_hash
    current['selection_config']['file_check_mode']='filename'
    assert server._checkpoint_fingerprint(current,[info])!=old_hash
    state=server.SessionState(folder=str(folder),dry_run=True,job_id='old',groups=[server.GroupState(images=[path])])
    server.save_state(state)
    statefile=server.state_path(str(folder),'old');data=json.loads(statefile.read_text())
    data.pop('file_check_mode',None);data['selection_config'].pop('file_check_mode',None)
    statefile.write_text(json.dumps(data))
    assert server.load_state(str(folder),'old').file_check_mode=='content'
    record=photo_cache.ensure(path,file_check_mode='content');record.pop('image_path')
    for k in ('file_check_mode','identity_kind','weak_identity'):record.pop(k,None)
    (photo_cache.ROOT/(photo_cache.key(path,'content')+'.json')).write_text(json.dumps(record))
    assert photo_cache.lookup(path,file_check_mode='content')
    assert not photo_cache.lookup(path,file_check_mode='filename')


@pytest.mark.parametrize('policy',['filename','content'])
@pytest.mark.parametrize('pair',[False,True])
def test_rating_write_readback_undo_write_archive_receipt_chain(env,monkeypatch,policy,pair):
    monkeypatch.setattr(grouper,'_same_photo_preview',lambda *a:True)
    state,g,path,cache=state_fixture(env,policy,pair=pair,original=True)
    originals=copy.deepcopy(g.rating_decisions[path]['original_ratings'])
    saved=[]
    def save(s):
        saved.append(copy.deepcopy(g.rating_writes.get(path,{})))
        server.save_state(s)
    result=ratings.write(state,save,versions(g));assert result['written'],result
    assert saved[0]['status']=='writing' and saved[-1]['status']=='written'
    assert all(rater.read_rating(p)==g.rating_decisions[path]['effective_stars'] for p in [path,*state.companions[path]])
    assert g.rating_writes[path]['undo_kind']=='rating_fields_v1'
    undone=ratings.undo(state,save);assert undone['restored'],undone
    assert {p:rater.read_rating(p) for p in originals}==originals
    assert g.rating_decisions[path]['original_ratings']==originals
    assert ratings.write(state,save,versions(g))['written']
    # Persist/reload both decision baseline and the actual byte receipt before archive.
    restored=server.load_state(state.folder,state.job_id)
    assert restored.file_check_mode==policy
    g=restored.groups[0]
    result=server._apply_scored_group(g,restored)
    assert result['archived'] and not result['failed'],result
    dst=Path(result['archived'][0]['to'])
    assert dst.is_file() and Path(path).is_file()
    assert dst.read_bytes()==Path(path).read_bytes()
    assert g.rating_decisions[path]['original_ratings']==originals


@pytest.mark.parametrize('policy',['filename','content'])
@pytest.mark.parametrize('change',['receipt','content','owner'])
def test_invalid_write_receipt_modified_bytes_or_owner_blocks_archive(env,monkeypatch,policy,change):
    state,g,path,_=state_fixture(env,policy)
    assert ratings.write(state,server.save_state,versions(g))['written']
    if change=='receipt':g.rating_writes[path]['rating_fields'][0]['after_hash']='0'*64
    elif change=='content':Path(path).write_bytes(b'externally changed')
    else:
        state.archive_layout='task_root_v2';state.archive_parent=state.archive_root;state.archive_owner='invalid'
    result=server._apply_scored_group(g,state)
    assert result['failed'] and not result['archived'],result
    assert Path(path).is_file()
    assert not list(Path(state.archive_root).rglob('*.jpg'))


@pytest.mark.parametrize('policy',['filename','content'])
@pytest.mark.parametrize('transfer_mode',['copy','move'])
def test_transfer_size_mismatch_retains_source_for_both_policies(env,monkeypatch,policy,transfer_mode):
    state,g,path,_=state_fixture(env,policy)
    state.mode=transfer_mode
    monkeypatch.setattr(file_transfers,'_same_volume',lambda *a:False)
    with monkeypatch.context() as patch:
        patch.setattr(file_transfers.shutil,'copyfileobj',lambda src,dst,*a:dst.write(b'corrupt-transfer'))
        result=server._apply_scored_group(g,state)
        assert result['failed'] and not result['archived'] and Path(path).is_file(),result
    result=server._apply_scored_group(g,state)
    assert result['archived'] and not result['failed'],result
    assert Path(path).exists()==(transfer_mode=='copy')


def test_filename_missing_or_malformed_identity_never_passes(env):
    state,g,path,_=state_fixture(env,'filename')
    for value in (None,{}, {'kind':'filename_attributes_v1'}):
        g.rating_decisions[path]['weak_identity']=value
        with pytest.raises(ValueError):ratings.verified_identities(state,path,g.rating_decisions[path])


def test_content_empty_sha_is_not_valid_identity(env):
    state,g,path,_=state_fixture(env,'content')
    g.rating_decisions[path]['file_identities'][path]=''
    assert ratings.write(state,lambda s:None,versions(g))['failed']


@pytest.mark.parametrize('mode',['rate','copy'])
def test_filename_local_arena_cannot_bypass_saved_identity(env,mode):
    state,g,path,_=state_fixture(env,'filename')
    state.tycoon_ai=False;state.mode=mode;state.pipeline_version=selection.VERSION
    g.winner=path;g.review_status='confirmed';g.ai_picked=False
    Path(path).write_bytes(b'external replacement')
    result=server.apply_group(g,state.folder,False,mode,state)
    assert result['failed'] and not g.applied
    assert Path(path).read_bytes()==b'external replacement'
    assert not list(Path(state.archive_root).rglob('*.jpg'))


@pytest.mark.parametrize('policy', ['default', 'filename', 'content'])
@pytest.mark.parametrize('parts', [False, True])
def test_fresh_start_reaches_real_grouping_ready(env, monkeypatch, policy, parts):
    from pic_selecter import fast_clustering, task_parts
    folder, root = env
    paths = {picture(folder / f'{n}.jpg', n % 2) for n in range(3)}
    expected = 'filename' if policy == 'default' else policy
    config = {} if policy == 'default' else {'file_check_mode': policy}
    monkeypatch.setattr(server, '_TASK_LOCKS', {})
    monkeypatch.setattr(server, '_TASK_READERS', {})
    queue = task_parts.PartQueue(server.JOBS, server._launch_part,
        lambda: server.save_jobs_registry(force=True),
        sample=lambda: dict(available=16, memory=40, cpu=20, cores=8),
        prepare=server._launch_preparation)
    monkeypatch.setattr(server, 'PART_QUEUE', queue)
    grouped, clustered = [], []
    real_group, real_cluster = grouper.group_infos, fast_clustering.cluster
    def group(infos, *args, **kwargs):
        assert len(infos) == 3
        assert {i.file_check_mode for i in infos} == {expected}
        result = real_group(infos, *args, **kwargs)
        grouped.append(result)
        return result
    def cluster(infos, *args, **kwargs):
        result = real_cluster(infos, *args, **kwargs)
        clustered.append(result)
        return result
    monkeypatch.setattr(server, 'group_infos', group)
    monkeypatch.setattr(fast_clustering, 'cluster', cluster)
    finished = threading.Event()
    real_run = server._run_job
    def run(*args, **kwargs):
        try:
            return real_run(*args, **kwargs)
        finally:
            finished.set()
    monkeypatch.setattr(server, '_run_job', run)
    data = dict(folder=str(folder), engine='fast', mode='copy', dry_run=True,
        archive_root=str(root), archive_layout='selected_root_v1',
        history_choice='restart', face_aware=False, prescreen_enabled=False,
        file_types=['jpg'], prefer_preview=False, recursive=True, selection_config=config)
    if parts:
        plan = post('/api/task_parts/plan', dict(folder=str(folder), file_types=['jpg'],
            prefer_preview=False, recursive=True, selection_config=config,
            part_size=0, defer_preparation=True, background=False))
        assert plan.status_code == 200, plan.json
        assert plan.json['file_check_mode'] == expected
        data['part_plan_id'] = plan.json['plan_id']
    response = post('/api/start', data)
    assert response.status_code == 200, response.json
    job = server.JOBS[response.json['job_id']]
    assert finished.wait(30), (job.status, job.error)
    deadline = time.monotonic() + 5
    while queue.thread is not None and time.monotonic() < deadline:
        time.sleep(.02)
    assert queue.thread is None
    assert job.status == 'done' and not job.error, (job.status, job.error)
    assert grouped and clustered  # Delegated to real dispatcher and real clustering, including multi-image work.
    assert response.json['file_check_mode'] == job.file_check_mode == expected
    state = server.SESSIONS[job.job_id]
    assert state.file_check_mode == expected
    assert {p for g in state.groups for p in g.images} == paths
    assert not state.prescreen_enabled
    assert server.load_state(job.folder, job.job_id).file_check_mode == expected
    ready = server.app.test_client().get('/api/preview_groups', headers={'X-Task-ID': job.job_id})
    assert ready.status_code == 200 and ready.json['total'] == len(state.groups), ready.json
    if parts:
        assert job.project_id and job.pairing_complete and len(job.input_manifest) == 3
