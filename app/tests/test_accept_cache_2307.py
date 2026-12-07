"""Generated artifacts only: bounded accept work and cache-only concurrency."""
import copy
import hashlib
import io
import json
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

import app as server
from pic_selecter import file_checks, grouper, image_io, photo_cache, rater
from pic_selecter import rating_decisions_v2 as ratings
from test_rating_preferences import score
from test_task_parts import isolated, post
from test_merged_tasks import project, activate


@pytest.fixture(autouse=True)
def operation_isolation(monkeypatch, tmp_path):
    monkeypatch.setattr(server, '_ACCEPT_OPERATIONS', {})
    monkeypatch.setattr(photo_cache, 'ROOT', tmp_path / 'previews')
    grouper._compare_preview.cache_clear()


def generated_pair(folder, name):
    path, raw = folder / (name + '.jpg'), folder / (name + '.ARW')
    Image.new('RGB', (64, 48), 'blue').save(path)
    raw.write_bytes(path.read_bytes())
    return str(path), str(raw)


def decoder(monkeypatch):
    calls = []
    def decode(path, **kwargs):
        calls.append((str(path), kwargs.get('max_side')))
        return Image.open(io.BytesIO(Path(path).read_bytes()))
    monkeypatch.setattr(image_io, 'open_image', decode)
    return calls


@pytest.mark.parametrize('size', [435, 917])
def test_accept_cold_old_cache_has_one_scan_id_and_pair_per_member(tmp_path, monkeypatch, size):
    folder = tmp_path / 'photos'; folder.mkdir()
    paths, companions = [], {}
    for i in range(size):
        path, raw = generated_pair(folder, str(i))
        paths.append(path); companions[path] = [raw]
    for path in paths:
        raw = companions[path][0]
        _, index = saved_cache(path, 'content')
        record=json.loads(index.read_text())
        record.update(companions=[raw], folder=str(folder), sources=[photo_cache.source_record(p) for p in (path,raw)],
                      write_identities={p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in (path,raw)})
        index.write_text(json.dumps(record))
    group = server.GroupState(images=paths, ai_scores={p:dict(score(1), original_ratings={p:0, companions[p][0]:0}) for p in paths})
    state = server.SessionState(folder=str(folder), dry_run=False, groups=[group], companions=companions)
    calls = decoder(monkeypatch)
    scans, ids, stamps = [], [], []
    real_scan, real_id, real_stamp = rater.os.scandir, ratings.photo_id, ratings.file_stamps
    def scan(path):
        scans.append(str(path)); time.sleep(.001)
        return real_scan(path)
    def pid(path):
        ids.append(path); return real_id(path)
    def stamp(*args):
        stamps.append(args[1]); return real_stamp(*args)
    monkeypatch.setattr(rater.os, 'scandir', scan)
    monkeypatch.setattr(ratings, 'photo_id', pid)
    monkeypatch.setattr(ratings, 'file_stamps', stamp)
    # Real old valid caches supply hashes but have no saved pairing proof.
    events = []
    result = ratings.accept(state, 'use_ai', [], progress=lambda **event:events.append(event))
    assert len(result['accepted']) == size and not result['skipped']
    assert len(ids) == size and len(scans) == 1 and len(calls) == 2*size
    assert len(stamps) == 2*size
    assert events[-1] == dict(stage='accepting', processed=size, total=size, accepted=size, skipped=0, unchanged=0)
    assert all(a['processed'] <= b['processed'] for a,b in zip(events,events[1:]))
    versions = [d['version'] for d in group.rating_decisions.values()]
    calls.clear(); ids.clear(); scans.clear()
    assert len(ratings.accept(state, 'use_ai', [])['unchanged']) == size
    assert not calls and not scans and len(ids) == size
    assert versions == [d['version'] for d in group.rating_decisions.values()]


@pytest.mark.parametrize('policy', ['content', 'filename'])
@pytest.mark.parametrize('legacy', [True, False])
def test_valid_cache_proof_survives_lru_restart_and_remains_validated(tmp_path, monkeypatch, policy, legacy):
    folder = tmp_path/'photos'; folder.mkdir()
    path, raw = generated_pair(folder, 'same')
    calls = decoder(monkeypatch)
    record = photo_cache.ensure(path, [raw], folder=str(folder), file_check_mode=policy)
    if legacy:
        index = photo_cache.ROOT/(photo_cache.key(path, policy)+'.json')
        saved = json.loads(index.read_text()); saved.pop('pair_proof', None); saved.pop('pair_proof_version', None)
        index.write_text(json.dumps(saved))
    grouper._compare_preview.cache_clear(); calls.clear()
    group = server.GroupState(images=[path], ai_scores={path:dict(score(1), original_ratings={path:0,raw:0})})
    state = server.SessionState(folder=str(folder), dry_run=False, groups=[group], companions={path:[raw]},
                                selection_config={'file_check_mode':policy})
    assert ratings.accept(state, 'use_ai', [])['accepted']
    assert len(calls) == (2 if policy == 'content' and legacy else 0)
    # Same size/mtime replacement changes ctime: a saved pair proof must not hide it.
    before = Path(raw).stat()
    Path(raw).write_bytes(Path(raw).read_bytes())
    os.utime(raw, ns=(before.st_atime_ns, before.st_mtime_ns))
    group.rating_decisions.clear(); grouper._compare_preview.cache_clear(); calls.clear()
    result = ratings.accept(state, 'use_ai', [])
    if policy == 'content':
        assert result['accepted'] and len(calls) == 2
    else:
        assert result['accepted']  # documented filename size+mtime boundary


def test_reverse_pair_uses_one_lru_entry_and_same_size_change_invalidates(tmp_path, monkeypatch):
    a,b = generated_pair(tmp_path, 'pair'); calls=decoder(monkeypatch)
    assert grouper._same_photo_preview(a,b) and grouper._same_photo_preview(b,a)
    assert len(calls)==2
    before=Path(b).stat(); Path(b).write_bytes(Path(b).read_bytes()); os.utime(b, ns=(before.st_atime_ns,before.st_mtime_ns))
    assert grouper._same_photo_preview(a,b) and len(calls)==4


@pytest.mark.parametrize('change', ['source', 'sidecar', 'candidate'])
def test_final_change_check_rolls_back_acceptance(tmp_path, monkeypatch, change):
    folder=tmp_path/'photos';folder.mkdir(); path,raw=generated_pair(folder,'same')
    decoder(monkeypatch)
    group=server.GroupState(images=[path],ai_scores={path:dict(score(1),original_ratings={path:0,raw:0})})
    state=server.SessionState(folder=str(folder),dry_run=False,groups=[group],companions={path:[raw]})
    def progress(**event):
        if event['stage']=='accepting' and event['processed']==1:
            target = Path(path) if change=='source' else folder/('same.xmp' if change=='sidecar' else 'same.HIF')
            target.write_bytes(b'changed')
    with pytest.raises(ValueError, match='变化'):
        ratings.accept(state,'use_ai',[],progress=progress)
    assert not group.rating_decisions and rater._ACCEPT_RESOLUTION.get() is None


def prepare_cached_ratings(monkeypatch, policy):
    def decode_fixture(path, **_):
        # The merged-project fixture uses a placeholder RAW alongside each real JPEG.
        return Image.open(Path(path).with_suffix('.jpg'))

    with monkeypatch.context() as setup:
        setup.setattr(image_io, 'open_image', decode_fixture)
        setup.setattr(image_io, 'metadata', lambda _: {})
        for jid, job in server.JOBS.items():
            child = server.load_state(job.folder, jid)
            child.selection_config['file_check_mode'] = policy
            job.selection_config['file_check_mode'] = policy
            for group in child.groups:
                for path in group.images:
                    photo_cache.ensure(path, child.companions[path], file_check_mode=policy)
            server.save_state(child)

    grouper._compare_preview.cache_clear()

    def unexpected_source_read(*args, **kwargs):
        pytest.fail('valid analysis cache should supply original ratings and file pairing')

    monkeypatch.setattr(image_io, 'open_image', unexpected_source_read)
    monkeypatch.setattr(image_io, 'metadata', unexpected_source_read)


def test_operation_poll_replay_failure_and_restart_unknown(project, monkeypatch):
    prepare_cached_ratings(monkeypatch, 'content')
    state=activate(); entered=threading.Event(); release=threading.Event(); count=[]
    original=ratings.acceptance_identity
    def slow(*args):
        count.append(1); entered.set(); assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(ratings,'acceptance_identity',slow)
    data=dict(job_id=state.job_id,operation_id='test-operation',policy='use_ai')
    def query(jid=state.job_id):
        return server.app.test_client().get('/api/ai_review/scores/accept/status',query_string=dict(job_id=jid,operation_id=data['operation_id']))
    with ThreadPoolExecutor() as pool:
        running=pool.submit(post,'/api/ai_review/scores/accept',data)
        try:
            assert entered.wait(3)
            q=query(); assert q.status_code==200 and q.json['status']=='running' and q.json['stage']=='identity'
            assert q.json['total']==2 and q.json['processed']==0 and q.json['elapsed_ms']>=0
            replay=post('/api/ai_review/scores/accept',data)
            assert replay.status_code==202 and replay.json['operation_id']==data['operation_id']
            assert post('/api/ai_review/scores/accept',{**data,'policy':'preserve_manual'}).json['code']=='OPERATION_CONFLICT'
            assert query('other').status_code==404
        finally:
            release.set()
        response=running.result(5)
    assert response.status_code==200 and response.json['accepted']==2
    versions=[d['version'] for g in state.groups for d in g.rating_decisions.values()]
    assert query().json==response.json
    replay=post('/api/ai_review/scores/accept',data)
    assert replay.json==response.json and len(count)==2
    assert versions==[d['version'] for g in state.groups for d in g.rating_decisions.values()]
    server._ACCEPT_OPERATIONS.clear()
    assert query().status_code==404 and query().json['code']=='OPERATION_NOT_FOUND'
    assert not server._TASK_OPERATIONS and not any(server._TASK_READERS.values())
    assert server.app.test_client().get('/api/ai_review',query_string=dict(job_id=state.job_id)).status_code==200


@pytest.mark.parametrize('unexpected', [False,True])
def test_exception_rolls_back_and_failed_operation_is_replayable(project,monkeypatch,unexpected):
    state=activate(); old=copy.deepcopy([g.rating_decisions for g in state.groups])
    def broken(*args):
        raise RuntimeError('unexpected') if unexpected else OSError('save failed')
    monkeypatch.setattr(server,'save_state',broken)
    data=dict(job_id=state.job_id,operation_id='failed',policy='use_ai')
    result=post('/api/ai_review/scores/accept',data)
    assert result.status_code==(500 if unexpected else 409) and result.json['status']=='failed'
    assert result.json['code']=='ACCEPT_FAILED'
    assert [g.rating_decisions for g in state.groups]==old
    assert post('/api/ai_review/scores/accept',data).json==result.json
    assert not server._TASK_OPERATIONS and not any(server._TASK_READERS.values())


def saved_cache(source, policy):
    photo_cache.ROOT.mkdir(exist_ok=True)
    image=photo_cache.ROOT/(photo_cache.key(source,policy)+'.jpg')
    Image.new('RGB',(20,20),'blue').save(image)
    index=photo_cache.ROOT/(photo_cache.key(source,policy)+'.json')
    index.write_text(json.dumps(dict(version=1,path=source,file_check_mode=policy,image=image.name,preview_stat=photo_cache.source_record(image))))
    return image,index


@pytest.mark.parametrize('policy', ['content', 'filename'])
def test_cache_lookup_accepts_copied_preview_after_data_directory_change(tmp_path, monkeypatch, policy):
    folder = tmp_path / 'photos'
    folder.mkdir()
    path, raw = generated_pair(folder, 'same')
    decoder(monkeypatch)
    photo_cache.ensure(path, [raw], folder=str(folder), file_check_mode=policy)
    old_root = photo_cache.ROOT
    new_root = tmp_path / 'relocated-data' / old_root.name
    shutil.copytree(old_root, new_root, copy_function=shutil.copy2)
    monkeypatch.setattr(photo_cache, 'ROOT', new_root)

    record = photo_cache.lookup(path, [raw], file_check_mode=policy)
    preview = Path(record['image_path'])
    assert preview.parent == new_root
    assert Path(record['preview_stat']['path']).parent == old_root
    assert preview.read_bytes() == (old_root / preview.name).read_bytes()

    preview.unlink()
    preview.symlink_to(old_root / preview.name)
    assert photo_cache.lookup(path, [raw], file_check_mode=policy) is None


@pytest.mark.parametrize('policy',['content','filename'])
def test_parallel_cache_gets_during_accept(project,monkeypatch,policy):
    prepare_cached_ratings(monkeypatch, policy)
    state = activate()
    path = state.groups[0].images[0]
    entered,release=threading.Event(),threading.Event()
    original=ratings.acceptance_identity
    def slow(*args):
        entered.set();assert release.wait(5);return original(*args)
    monkeypatch.setattr(ratings,'acceptance_identity',slow)
    real_send = server.send_file
    barrier = threading.Barrier(2)
    def concurrent_send(*args, **kwargs):
        barrier.wait(3)
        return real_send(*args, **kwargs)
    monkeypatch.setattr(server, 'send_file', concurrent_send)
    def image():
        r=server.app.test_client().get('/api/image',query_string=dict(job_id=state.job_id,path=path))
        result=(r.status_code,r.mimetype,r.data);r.close();return result
    with ThreadPoolExecutor(max_workers=4) as pool:
        running=pool.submit(post,'/api/ai_review/scores/accept',dict(job_id=state.job_id,policy='use_ai',operation_id='cache-test'))
        try:
            assert entered.wait(3)
            a,b=pool.submit(image),pool.submit(image)
            assert a.result(3)[:2]==b.result(3)[:2]==(200,'image/jpeg')
        finally:
            monkeypatch.setattr(server, 'send_file', real_send)
            release.set()
        response = running.result(5)
        assert response.status_code == 200
        assert response.json['accepted'] == 2 and response.json['skipped'] == 0
    # A published grant is independent of later live mutations and task activation.
    old=state._review_image_snapshot
    state.groups=[];state.photo_items=[]
    assert old[2].get(path) and image()[:2]==(200,'image/jpeg')
    denied=server.app.test_client().get('/api/image',query_string=dict(job_id='part-1',path=path))
    assert denied.headers['X-Image-Status']=='failed'
    assert not server._TASK_OPERATIONS and not any(server._TASK_READERS.values())


@pytest.mark.parametrize('policy', ['content', 'filename'])
def test_917_saved_offline_cache_grants_survive_session_reload(isolated, monkeypatch, policy):
    folder = isolated/'offline-source'  # Never created: no source bytes are available.
    all_paths = []
    for n in range(10):
        jid=f'part-{n}'
        paths=[str(folder/f'{n}-{i}.jpg') for i in range(92 if n<7 else 91)]
        all_paths.extend(paths)
        config={'file_check_mode':policy}
        server.JOBS[jid]=server.JobState(folder=str(folder), job_id=jid, dry_run=False,
            engine='tycoon', mode='rate', project_id='p', part_index=n+1, part_count=10,
            status='done(ai-review)', selection_config=config,
            input_manifest=[dict(path=p,size=100,mtime_ns=1,companions=[]) for p in paths])
        state=server.SessionState(folder=str(folder),job_id=jid,dry_run=False,engine='tycoon',
            mode='rate',tycoon_ai=True,prescreen_reviewed=True,selection_config=config,
            groups=[server.GroupState(images=paths)],photo_items=[dict(path=p) for p in paths])
        for path in paths:saved_cache(path,policy)
        server.save_state(state)
    server.SESSIONS.clear();server._WORK_DIR_CACHE.clear()
    for method in ('stat','open'):
        original=getattr(Path,method)
        def guarded(path,*args,_original=original,**kwargs):
            assert path!=folder and folder not in path.parents, 'source I/O'
            return _original(path,*args,**kwargs)
        monkeypatch.setattr(Path,method,guarded)
    def forbidden(*a,**kw):raise AssertionError('source cache lookup')
    monkeypatch.setattr(photo_cache,'lookup',forbidden)
    monkeypatch.setattr(server,'_release_idle_memory',lambda:[])
    state=activate();assert len(state._review_image_snapshot[2])==917
    assert len(state._review_image_snapshot[1])==10
    client=server.app.test_client()
    review=client.get('/api/ai_review',query_string=dict(job_id=state.job_id))
    assert review.status_code==200 and len(review.json['photo_items'])==917
    assert all('job_id=project%3Ap' in p['url'] for p in review.json['photo_items'])
    for path in all_paths:
        response=client.get('/api/image',query_string=dict(job_id=state.job_id,path=path))
        assert response.status_code==200 and response.mimetype=='image/jpeg'
        with Image.open(io.BytesIO(response.data)) as image:assert image.size==(20,20)
        response.close()
    assert not server._TASK_OPERATIONS and not any(server._TASK_READERS.values())


@pytest.mark.parametrize('damage',['missing_index','bad_json','json_array','wrong_mode','wrong_path','wrong_stat','wrong_mtime','wrong_preview_name','image_escape','image_symlink','index_symlink'])
def test_invalid_cache_never_falls_back_to_source(project,monkeypatch,damage):
    state=activate(); path=state.groups[0].images[0]; image,index=saved_cache(path,'content')
    record=json.loads(index.read_text()); outside=project.parent/'outside.jpg';outside.write_bytes(image.read_bytes())
    if damage=='missing_index':index.unlink()
    elif damage=='bad_json':index.write_text('invalid')
    elif damage=='json_array':index.write_text('[]')
    elif damage=='image_symlink':image.unlink();image.symlink_to(outside)
    elif damage=='index_symlink':
        outside_json=outside.with_suffix('.json');outside_json.write_text(index.read_text());index.unlink();index.symlink_to(outside_json)
    else:
        if damage=='wrong_mode':record['file_check_mode']='filename'
        elif damage=='wrong_path':record['path']='outside'
        elif damage=='wrong_stat':record['preview_stat']['size']+=1
        elif damage=='wrong_mtime':record['preview_stat']['mtime_ns']+=1
        elif damage=='wrong_preview_name':record['preview_stat']['path']=str(image.with_name('wrong.jpg'))
        elif damage=='image_escape':record['image']=str(outside)
        index.write_text(json.dumps(record))
    def forbidden(*a,**kw):raise AssertionError('source I/O')
    monkeypatch.setattr(photo_cache,'lookup',forbidden);monkeypatch.setattr(server,'_safe_open_image',forbidden)
    response=server.app.test_client().get('/api/image',query_string=dict(job_id=state.job_id,path=path))
    assert response.headers['X-Image-Status']=='failed'


@pytest.mark.parametrize('mutation', ['candidate', 'qualified_xmp', 'source_symlink', 'xmp_symlink', 'dangling_xmp'])
def test_preparation_rechecks_real_candidates_xmp_and_links(tmp_path, monkeypatch, mutation):
    folder=tmp_path/'photos';folder.mkdir();path,raw=generated_pair(folder,'same')
    decoder(monkeypatch)
    if mutation in {'source_symlink','xmp_symlink'}:
        actual=tmp_path/'target'
        actual.write_bytes(Path(raw).read_bytes() if mutation=='source_symlink' else rater.xmp_packet(1).encode())
        link=Path(raw) if mutation=='source_symlink' else folder/'same.xmp'
        link.unlink(missing_ok=True);link.symlink_to(actual)
    original=photo_cache._write
    def changed(*args,**kwargs):
        if mutation=='candidate':(folder/'same.HIF').write_bytes(Path(path).read_bytes())
        elif mutation=='qualified_xmp':(folder/'same.jpg.xmp').write_text(rater.xmp_packet(1))
        elif mutation in {'source_symlink','xmp_symlink'}:
            target=link.readlink();link.unlink();link.symlink_to(target)
        elif mutation=='dangling_xmp':(folder/'same.xmp').symlink_to(folder/'absent')
        return original(*args,**kwargs)
    monkeypatch.setattr(photo_cache,'_write',changed)
    with pytest.raises(ValueError,match='变化'):
        photo_cache.ensure(path,[raw],folder=str(folder))
    assert rater._ACCEPT_RESOLUTION.get() is None
    assert not (photo_cache.ROOT/(photo_cache.key(path)+'.json')).exists()
    assert photo_cache.lookup(path,[raw]) is None
    assert not list(photo_cache.ROOT.glob('*.jpg'))
    assert not list(photo_cache.ROOT.glob('*.pending'))


@pytest.mark.parametrize('damage',['mode','stamp','path','shape'])
def test_malformed_pair_proof_is_never_trusted(tmp_path,monkeypatch,damage):
    folder=tmp_path/'photos';folder.mkdir();path,raw=generated_pair(folder,'same')
    calls=decoder(monkeypatch)
    photo_cache.ensure(path,[raw],folder=str(folder))
    index=photo_cache.ROOT/(photo_cache.key(path)+'.json');record=json.loads(index.read_text())
    assert record['pair_proof']
    if damage=='mode':record['pair_proof'][0]['file_check_mode']='filename'
    elif damage=='stamp':record['pair_proof'][0]['stamps'][0][0]+=1
    elif damage=='path':record['pair_proof'][0]['paths'][0]=str(tmp_path/'other.ARW')
    elif damage=='shape':record['pair_proof']=[None,{'paths':[]}]
    index.write_text(json.dumps(record));calls.clear();grouper._compare_preview.cache_clear()
    group=server.GroupState(images=[path],ai_scores={path:dict(score(1),original_ratings={path:0,raw:0})})
    state=server.SessionState(folder=str(folder),dry_run=False,groups=[group],companions={path:[raw]})
    assert ratings.accept(state,'use_ai',[])['accepted'] and len(calls)==2


def test_new_same_stem_candidate_cannot_be_hidden_by_saved_pair_proof(tmp_path,monkeypatch):
    from PIL import ImageDraw
    folder=tmp_path/'photos';folder.mkdir();path,raw=generated_pair(folder,'same')
    calls=decoder(monkeypatch)
    photo_cache.ensure(path,[raw],folder=str(folder))
    added=folder/'same.HIF'
    image=Image.new('RGB',(160,120),'white');draw=ImageDraw.Draw(image)
    draw.rectangle((0,0,70,80),fill='black');draw.line((0,115,155,0),fill='blue',width=12)
    image.save(added,'JPEG')
    calls.clear();grouper._compare_preview.cache_clear()
    group=server.GroupState(images=[path],ai_scores={path:dict(score(1),original_ratings={path:0,raw:0})})
    state=server.SessionState(folder=str(folder),dry_run=False,groups=[group],companions={path:[raw]})
    assert ratings.accept(state,'use_ai',[])['accepted']
    decision=group.rating_decisions[path]
    assert str(folder/'same.jpg.xmp') in decision['file_stamps']
    assert any(p==str(added) and size==384 for p,size in calls)
    assert len(calls)>=2


@pytest.mark.parametrize('operation_id',[None, '', [], {}, 'a b', 'x'*129])
def test_invalid_operation_ids_are_rejected_without_registering(project, operation_id):
    state=activate()
    response=post('/api/ai_review/scores/accept',dict(job_id=state.job_id,operation_id=operation_id,policy='use_ai'))
    assert response.status_code==400 and response.json['code']=='INVALID_OPERATION_ID'
    assert not server._ACCEPT_OPERATIONS and not server._TASK_OPERATIONS


def test_replayed_operation_still_checks_origin(project):
    state=activate();data=dict(job_id=state.job_id,operation_id='origin-test',policy='use_ai')
    assert post('/api/ai_review/scores/accept',data).status_code==200
    response=server.app.test_client().post('/api/ai_review/scores/accept',json=data,headers={'Origin':'https://foreign.invalid'})
    assert response.status_code==403


@pytest.mark.parametrize('mutation',['candidate','xmp','same_size_mtime_source'])
@pytest.mark.parametrize('existing',[False,True])
def test_prepare_rejected_publication_never_replaces_old_index(tmp_path,monkeypatch,mutation,existing):
    folder=tmp_path/'photos';folder.mkdir();path,raw=generated_pair(folder,'same')
    decoder(monkeypatch)
    index=photo_cache.ROOT/(photo_cache.key(path)+'.json')
    previous=None
    old_images={}
    if existing:
        record=photo_cache.ensure(path,[raw],folder=str(folder))
        previous=index.read_bytes()
        old_images={p:p.read_bytes() for p in photo_cache.ROOT.glob('*.jpg')}
        assert photo_cache.lookup(path,[raw])
    real_lookup=photo_cache.lookup
    real_write=photo_cache._write
    # Simulate rebuilding a preview while a prior valid generation remains on disk.
    monkeypatch.setattr(photo_cache,'lookup',lambda *a,**kw:None)
    def mutate_then_stage(*args,**kwargs):
        if mutation=='candidate':(folder/'same.HIF').write_bytes(Path(path).read_bytes())
        elif mutation=='xmp':(folder/'same.xmp').write_text(rater.xmp_packet(1))
        else:
            before=Path(raw).stat();payload=bytearray(Path(raw).read_bytes())
            payload[-4]^=1
            Path(raw).write_bytes(payload);os.utime(raw,ns=(before.st_atime_ns,before.st_mtime_ns))
        return real_write(*args,**kwargs)
    monkeypatch.setattr(photo_cache,'_write',mutate_then_stage)
    with pytest.raises(ValueError,match='变化'):
        photo_cache.ensure(path,[raw],folder=str(folder))
    assert index.read_bytes()==previous if existing else not index.exists()
    assert {p:p.read_bytes() for p in photo_cache.ROOT.glob('*.jpg')}==old_images
    assert not list(photo_cache.ROOT.glob('*.pending'))
    if not existing:assert real_lookup(path,[raw]) is None
    assert rater._ACCEPT_RESOLUTION.get() is None


@pytest.mark.parametrize('mutation',['candidate','xmp','same_size_mtime_source'])
def test_decode_time_mutation_cannot_publish_usable_index(tmp_path,monkeypatch,mutation):
    folder=tmp_path/'photos';folder.mkdir();path,raw=generated_pair(folder,'same')
    injected=[]
    def mutate_decode(name,**kwargs):
        image=Image.open(io.BytesIO(Path(name).read_bytes()))
        if kwargs.get('max_side')==2048 and not injected:
            injected.append(1)
            if mutation=='candidate':(folder/'same.HIF').write_bytes(Path(path).read_bytes())
            elif mutation=='xmp':(folder/'same.xmp').write_text(rater.xmp_packet(1))
            else:
                before=Path(path).stat();payload=bytearray(Path(path).read_bytes())
                payload[13]^=1  # JPEG JFIF header remains decodable, same byte count.
                Path(path).write_bytes(payload);os.utime(path,ns=(before.st_atime_ns,before.st_mtime_ns))
        return image
    monkeypatch.setattr(image_io,'open_image',mutate_decode)
    with pytest.raises((ValueError,OSError),match='变化'):
        photo_cache.ensure(path,[raw],folder=str(folder))
    assert injected
    assert not (photo_cache.ROOT/(photo_cache.key(path)+'.json')).exists()
    assert photo_cache.lookup(path,[raw]) is None
    assert not list(photo_cache.ROOT.glob('*.jpg'))
