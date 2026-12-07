"""多供应商配置、并发快照、故障隔离与断点回归。"""
import copy
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS

import pytest
from PIL import Image

import app as server
from pic_selecter import provider_pool as providers, llm_config, llm_judge as judge
from pic_selecter import llm_runtime as runtime, scheduler_v2 as scheduler, api_budget
from pic_selecter import scoring_ordinal as ordinal, selection
from pic_selecter.grouper import ImageInfo


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for key, value in dict(CONFIG_DIR=tmp_path, CONFIG_FILE=tmp_path/'llm.json',
        KEYS_FILE=tmp_path/'keys.json', LEGACY_KEY_FILE=tmp_path/'old-key').items():
        monkeypatch.setattr(llm_config, key, value)
    monkeypatch.setenv('ARK_API_KEY', '')
    monkeypatch.setenv('ARK_MAX_WORKERS', '4')
    monkeypatch.setenv('PIC_SELECTER_REQUEST_LOG', str(tmp_path/'requests.jsonl'))
    providers.RUNTIME.clear()
    a, b = judge.set_task_config(None), judge.set_thread_config(None)
    yield
    judge.reset_thread_config(b)
    judge.reset_task_config(a)


def add(name='A', **options):
    return providers.save(dict(name=name, **options), config=dict(provider='custom',
        base_url='http://localhost:5100/v1', api_key='test-key-'+name, model='vision-'+name))


def run(items, work, advance=lambda *a:[], **kwargs):
    token = judge.set_task_config(providers.current())
    try:
        scheduler.run(items, work, advance, model='first-control-model', **kwargs)
    finally:
        judge.reset_task_config(token)


def test_same_endpoint_keys_are_independent_and_secret(tmp_path):
    a, b = add(), add('B')
    assert a != b and len(providers.configs()) == 2
    providers.save(dict(id=a, enabled=False))
    assert [r['connection_id'] for r in providers.configs()] == [b]
    assert providers.get(b)['api_key'] == 'test-key-B'
    assert 'test-key' not in json.dumps(providers.public())
    assert providers.path().stat().st_mode & 0o777 == 0o600
    assert llm_config.load_config()['model'] != 'vision-A'


def test_migration_once_and_corruption_never_restores_key():
    llm_config.save_config(provider='custom',base_url='http://localhost:5100/v1',model='old')
    llm_config.save_key('custom','old-test-key','http://localhost:5100/v1')
    before = providers.load()
    assert before[0]['api_key'] == 'old-test-key'
    assert providers.load() == before
    providers.write([])
    assert providers.load() == []
    llm_config._write(providers.path(), {'schema':3,'connections':[]}, 0o600)
    with pytest.raises(ValueError):
        providers.load()


@pytest.mark.parametrize('data', [dict(concurrency=-1),dict(concurrency=True),dict(rpm='1'),
    dict(enabled='yes'),dict(reasoning_effort='invalid'),dict(name='')])
def test_invalid_updates_do_not_touch_configuration(data):
    ident = add()
    before = providers.path().read_bytes()
    with pytest.raises(ValueError):
        providers.save(dict(id=ident, **data))
    assert providers.path().read_bytes() == before


def test_api_edit_blank_key_and_new_supplier_cannot_borrow_key(monkeypatch):
    ident = add()
    monkeypatch.setattr(server,'_submitted_models',lambda cfg:[])
    client=server.app.test_client()
    post=lambda data:client.post('/api/providers',json=data,headers={'Origin':'http://localhost'})
    response=post(dict(id=ident,name='Edited',provider='auto',base_url='http://localhost:5100/v1',key='',model='manual'))
    assert response.status_code == 200
    assert providers.get(ident)['api_key'] == 'test-key-A'
    assert providers.get(ident)['model'] == 'manual'
    assert 'test-key' not in response.text
    assert post(dict(name='New',provider='auto',base_url='http://localhost:5100/v1',key='',model='manual')).status_code == 400
    assert post(dict(id=ident,name='Edited',provider='auto',base_url='http://localhost:5200/v1',key='',model='manual')).status_code == 400


def test_two_suppliers_actually_overlap_and_keep_model_key_snapshot(monkeypatch):
    add(); add('B')
    barrier=threading.Barrier(2)
    seen=[]
    def raw(client,model,messages,*args,**kwargs):
        cfg=judge.active_config()
        assert model == cfg['model']
        assert cfg['api_key'] == 'test-key-'+cfg['connection_name']
        barrier.wait(timeout=3)
        seen.append(cfg['connection_id'])
        return NS(choices=[NS(finish_reason='stop',message=NS(content='{}'))],usage={'total_tokens':100})
    monkeypatch.setattr(judge,'_chat_once_raw',raw)
    run([1,2],lambda _:judge._chat_once_request(None,judge.active_config()['model'],[]),
        control=runtime.TaskControl('first-control-model'), workers=2)
    assert len(set(seen)) == 2
    assert all(r['active']==0 and r['completed']==1 for r in providers.public())


@pytest.mark.parametrize('error_type',[judge.AuthenticationError,judge.BalanceInsufficientError,judge.RequestConfigurationError])
def test_failed_supplier_pauses_only_itself_and_other_finishes(error_type):
    add(); add('B')
    seen=[]
    def work(item):
        if judge.active_config()['connection_name']=='A':
            raise error_type('English failure test-key-A')
        seen.append(item)
        return item
    run(range(6),work,workers=2)
    assert sorted(seen)==list(range(6))
    a=providers.public()[0]
    assert a['blocked'] and 'test-key-A' not in a['error']
    assert providers.public()[1]['completed']==6


def test_global_admission_and_distinct_account_limits(monkeypatch):
    monkeypatch.setattr(runtime,'worker_ceiling',lambda:2)
    a=scheduler.ticket_for('a','model')
    b=scheduler.ticket_for('b','model')
    c=scheduler.ticket_for('c','model')
    assert scheduler.admit('a','model',1,ticket=a)
    assert scheduler.admit('b','model',2,ticket=b)
    assert not scheduler.admit('c','model',3,ticket=c)
    scheduler.leave('a','model',ticket=a)
    assert scheduler.admit('c','model',3,ticket=c)
    scheduler.leave('b','model',ticket=b)
    scheduler.leave('c','model',ticket=c)


def test_disable_during_flight_affects_only_following_photos():
    a=add(); add('B')
    calls=[]
    def work(item):
        cfg=judge.active_config()
        calls.append((item,cfg['connection_id']))
        return item
    def advance(item,result):
        if item==0: providers.save(dict(id=a,enabled=False))
    run(range(5),work,advance,workers=1)
    assert all(cid != a for item,cid in calls if item>0)


def test_cancel_returns_and_releases_inflight_permits():
    add(); add('B')
    start,finish=threading.Event(),threading.Event()
    control=runtime.TaskControl('first-control-model')
    def work(item):
        start.set(); assert finish.wait(3); return item
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(run,[1,2,3],work,control=control,workers=2)
        try:
            assert start.wait(2)
            control.cancel()
            with pytest.raises(runtime.TaskStopped): future.result(1)
        finally: finish.set()
    for _ in range(30):
        if not any(r['active'] for r in providers.public()): break
        time.sleep(.02)
    assert not any(r['active'] for r in providers.public())


def test_resume_uses_pool_without_directory_request_and_preserves_completed(monkeypatch,tmp_path):
    add(); add('B')
    monkeypatch.setattr(server,'_submitted_models',lambda *_:pytest.fail('不能依赖首个接口的目录'))
    assert {m['id'] for m in server._resume_llm_models(providers.current())} == {'vision-A','vision-B'}
    infos=[]
    for n in range(3):
        p=tmp_path/f'{n}.jpg'; Image.new('RGB',(100,100),(40*n,80,80)).save(p)
        infos.append(ImageInfo(path=str(p),phash='0'))
    def request(images, model, *args):
        cfg=judge.active_config()
        return {ordinal.scoring_v42.photo_id(i.path):dict(reason='Visible relationships',prediction=1,confidence=.8) for i in images},dict(model=model,connection_id=cfg['connection_id'],connection_name=cfg['connection_name'])
    monkeypatch.setattr(ordinal,'request',request)
    checkpoint={}
    cfg=selection.normalize(dict(scoring_protocol=ordinal.PROTOCOL,experiment_id='bilingual_reason'))
    token=judge.set_task_config(providers.current())
    try:
        result=ordinal.score_paths(infos,[i.path for i in infos],'first-control-model',config=cfg,
            checkpoint_cb=lambda k,v:checkpoint.update({k:copy.deepcopy(v)}))
        providers.save(dict(id=providers.load()[0]['id'],enabled=False))
        monkeypatch.setattr(ordinal,'request',lambda *a:pytest.fail('已完成照片不重评'))
        resumed=ordinal.score_paths(infos,[i.path for i in infos],'new-model',config=cfg,checkpoint=checkpoint)
    finally: judge.reset_task_config(token)
    assert resumed==result
    assert all(r['connection_id'] and r['connection_name'] and r['model'].startswith('vision-') for r in result.values())


def test_empty_pool_blocks_before_job_creation(monkeypatch,tmp_path):
    providers.write([])
    monkeypatch.setattr(server,'JOBS',{})
    response=server.app.test_client().post('/api/start',json=dict(folder=str(tmp_path),engine='tycoon',mode='rate'),
        headers={'Origin':'http://localhost'})
    assert response.status_code==400 and not server.JOBS


@pytest.mark.parametrize('mapping',['123','345'])
def test_supplier_statistics_count_ordinal_photos_and_tokens(mapping):
    from pic_selecter import task_statistics as stats
    job=NS(job_id='pool-statistics',folder='/photos',llm_model='vision-A',worker_active=True,status='grouping')
    stats.begin(job)
    for n in range(3):
        cid='supplier-'+str(n%2)
        value=dict(score_status='scored',review_required=False,scoring_protocol=ordinal.protocol('bilingual_reason'),
            experiment_id='bilingual_reason',evaluation_id=str(n),total_score=None,model='vision-A',
            ordinal_result=dict(prediction=n,reason='Visible relationships',confidence=.8),
            stars=n+(1 if mapping=='123' else 3),star_mapping=mapping,aesthetic_level=('low','middle','high')[n],
            connection_id=cid,connection_name=cid)
        stats.photo(job.job_id,'/photos/'+str(n),value)
        stats.request_record(dict(attempt_id=str(n),timestamp=time.time(),job_id=job.job_id,model='vision-A',
            connection_id=cid,connection_name=cid,usage=dict(prompt_tokens=120,completion_tokens=40,total_tokens=160)))
    out=stats.read(stats.DATABASE)[0]
    assert out['new_scored']==out['new_completed']==3
    assert out['usage']['total_tokens']==480
    assert sum(p['completed'] for p in out['providers'])==3
    assert sum(p['usage']['total_tokens'] for p in out['providers'])==480
    # Older statistics omitted star_mapping; recover the display without changing ratings.
    with stats.connect() as db:
        for row in db.execute('SELECT path,data FROM photos').fetchall():
            value=json.loads(row['data']);value.pop('star_mapping')
            db.execute('UPDATE photos SET data=? WHERE path=?',(json.dumps(value),row['path']))
    assert stats.read(stats.DATABASE)[0]['new_scored']==3
