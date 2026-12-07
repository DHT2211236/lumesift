"""多接口去重、持久化、物理用量与恢复的边界回归，不连接真实API。"""
import itertools
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS

import pytest

from pic_selecter import api_budget as budget, llm_config, llm_judge as judge
from pic_selecter import llm_runtime as runtime, provider_pool as providers, scheduler_v2 as scheduler
from pic_selecter import task_statistics as stats


@pytest.fixture(autouse=True)
def isolated(monkeypatch,tmp_path):
    for key,value in dict(CONFIG_DIR=tmp_path,CONFIG_FILE=tmp_path/'llm.json',
                          KEYS_FILE=tmp_path/'keys.json',LEGACY_KEY_FILE=tmp_path/'old-key').items():
        monkeypatch.setattr(llm_config,key,value)
    monkeypatch.setenv('ARK_API_KEY','')
    monkeypatch.setenv('ARK_MAX_WORKERS','4')
    monkeypatch.setattr(scheduler,'_ROUTES',itertools.count())
    providers.RUNTIME.clear()
    providers.write([])
    a,b=judge.set_task_config(None),judge.set_thread_config(None)
    yield
    judge.reset_thread_config(b); judge.reset_task_config(a)
    deadline=time.monotonic()+2
    while any(s.active for s in scheduler._SCOPES.values()) and time.monotonic()<deadline:
        time.sleep(.01)
    assert not any(s.active for s in scheduler._SCOPES.values())


def add(name='A',**options):
    return providers.save(dict(name=name,**options),config=dict(provider='custom',
        base_url='https://no-network.invalid/v1',api_key='isolated-key-'+name,model='same-model'))


def run(control,work,items=('photo',),advance=lambda *_:[],**options):
    token=judge.set_task_config(providers.current())
    try:
        scheduler.run(items,work,advance,model='same-model',control=control,workers=1,
                      key_fn=lambda item:item,**options)
    finally:
        judge.reset_task_config(token)


def value(account='account',cost=200,**extra):
    ticket=scheduler.ticket_for(account,'same-model')
    ticket.update(estimated_tokens=cost,**extra)
    return ticket


def test_oversized_estimate_is_never_clamped_or_reserved():
    ticket=value(cost=1500)
    assert budget.reserve(ticket,[2,2,2],tpm=1000)=='oversized'
    with budget._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]==0
        assert db.execute('SELECT COUNT(*) FROM attempts').fetchone()[0]==0


@pytest.mark.parametrize('second_supplier',[False,True])
def test_cancel_resume_claims_original_before_routing_and_budget(second_supplier):
    add()
    if second_supplier: add('B')
    started,finish=threading.Event(),threading.Event()
    calls,results=[],[]
    def work(_):
        calls.append(judge.active_config()['connection_name']); started.set()
        assert finish.wait(5)
        return 'saved'
    ctrl=runtime.TaskControl('same-model')
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(run,ctrl,work)
        try:
            assert started.wait(2)
            ctrl.cancel()
            with pytest.raises(runtime.TaskStopped): first.result(1)
            resumed=pool.submit(run,runtime.TaskControl('same-model'),work,
                                advance=lambda item,result:results.append(result))
            time.sleep(.15)
            assert calls==['A'] and not resumed.done()
            with budget._connect() as db:
                assert db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]==1
                assert db.execute('SELECT COUNT(*) FROM attempts').fetchone()[0]==1
        finally: finish.set()
        resumed.result(2)
    assert results==['saved']


def test_changed_grid_membership_reuses_per_photo_outcome():
    add(); add('B')
    started,finish=threading.Event(),threading.Event()
    calls,results=[],[]
    def batch(items):
        calls.append(list(items)); started.set(); assert finish.wait(5)
        return [dict(photo=item) for item in items]
    ctrl=runtime.TaskControl('same-model')
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(run,ctrl,lambda _:None,items=('one','two'),batch_work=batch,
                          batch_key=lambda _:0,batch_limit=lambda _:2)
        try:
            assert started.wait(2)
            ctrl.cancel()
            with pytest.raises(runtime.TaskStopped): first.result(1)
            resumed=pool.submit(run,runtime.TaskControl('same-model'),lambda _:pytest.fail('不能重发'),
                items=('two',),advance=lambda item,result:results.append((item,result)))
            time.sleep(.1)
            assert calls==[['one','two']] and not resumed.done()
        finally: finish.set()
        resumed.result(2)
    assert results==[('two',dict(photo='two'))]


def test_returned_but_uncommitted_response_survives_memory_clear():
    add()
    started,finish=threading.Event(),threading.Event()
    def work(_): started.set(); assert finish.wait(5); return dict(reason='saved')
    ctrl=runtime.TaskControl('same-model')
    with ThreadPoolExecutor(max_workers=1) as pool:
        first=pool.submit(run,ctrl,work)
        try:
            assert started.wait(2); ctrl.cancel()
            with pytest.raises(runtime.TaskStopped): first.result(1)
        finally: finish.set()
    deadline=time.monotonic()+2
    while scheduler._FLIGHTS and time.monotonic()<deadline: time.sleep(.01)
    assert not scheduler._FLIGHTS
    scheduler._SCOPES.clear()
    got=[]
    run(runtime.TaskControl('same-model'),lambda _:pytest.fail('返回结果已落盘，不应重发'),
        advance=lambda item,result:got.append(result))
    assert got==[dict(reason='saved')]


def test_pooled_quota_and_retry_wait_are_recorded(monkeypatch):
    add()
    original=budget.reserve
    seen,denials=[],[]
    def reserve(*args,**kwargs):
        if len(denials)<3: denials.append(1); return 'tokens'
        return original(*args,**kwargs)
    monkeypatch.setattr(budget,'reserve',reserve)
    run(runtime.TaskControl('same-model'),lambda _:seen.append(dict(runtime.LOCAL.admission)))
    assert seen[0]['queue_wait_seconds']>=.25
    assert .25<=seen[0]['quota_wait_seconds']<=seen[0]['queue_wait_seconds']
    assert seen[0]['retry_wait_seconds']==0


def test_renaming_and_restart_preserve_auth_block_but_new_key_releases_it():
    ident=add()
    providers.finished(providers.configs()[0],judge.AuthenticationError('bad key'))
    providers.save(dict(id=ident,name='renamed',concurrency=3))
    providers.RUNTIME.clear()
    assert providers.public()[0]['blocked'] and not providers.configs()
    cfg=providers.get(ident)
    providers.save(dict(id=ident),config={**cfg,'api_key':'new-isolated-key'})
    assert not providers.public()[0]['blocked']


def test_balance_block_is_shared_by_account_and_retry_is_single_probe():
    add(quota_group='shared'); add('B',quota_group='shared')
    cfg=providers.configs()[0]
    providers.finished(cfg,judge.BalanceInsufficientError('balance'))
    assert not providers.configs()
    providers.retry(cfg)
    candidates=providers.configs()
    assert len(candidates)==2
    def candidate(row):
        return value(account=providers.account_identity(row),connection=row['connection_id'],
            max_concurrency=2,probe_scopes=row['probe_scopes'])
    a,b=map(candidate,candidates)
    assert budget.reserve(a,[4,4,4]) is None
    assert budget.reserve(b,[4,4,4])=='cooldown'
    a['reserved']=True; budget.release(a)
    providers.finished(cfg,None,started_at=time.time(),ticket_id=a['id'])
    assert all(not row['probing'] for row in providers.public())


@pytest.mark.parametrize(('error_type', 'kind', 'detail'), [
    (judge.AuthenticationError, 'api_authentication', 'HTTP 401'),
    (judge.BalanceInsufficientError, 'api_balance', 'HTTP 402: API 余额或额度不足'),
])
def test_exhausted_pool_preserves_account_failure_kind_and_public_detail(error_type, kind, detail):
    add()
    notices = []

    def on_pause(message):
        notices.append((control.error_kind, message))
        control.cancel()

    def work(_):
        raise error_type(detail + ' isolated-key-A')

    control = runtime.TaskControl('same-model', on_pause=on_pause)
    with pytest.raises(runtime.TaskStopped):
        run(control, work)

    assert len(notices) == 1
    assert notices[0][0] == kind
    assert detail in notices[0][1]
    assert 'isolated-key-A' not in notices[0][1]


def test_same_account_has_consistent_limits_independent_of_card():
    add(quota_group='shared',concurrency=1,rpm=20,tpm=2000)
    add('B',quota_group='shared',concurrency=3,rpm=60,tpm=4000)
    rows=providers.configs()
    assert all((r['account_concurrency'],r['account_rpm'],r['account_tpm'])==(1,20,2000) for r in rows)
    assert all(r['quota_warning'] for r in rows)
    for row in rows:
        providers.save(dict(id=row['id'],rpm=0,tpm=0))
    token=judge.set_task_config(providers.current())
    seen=[]
    try:
        scheduler.run(range(4),lambda _:seen.append(dict(runtime.LOCAL.admission)),lambda *_:[],
                      model='same-model',workers=3)
    finally: judge.reset_task_config(token)
    assert max(row['in_flight_at_start'] for row in seen)==1


def test_parameter_fallback_keeps_separate_attempt_timestamps_and_usage(monkeypatch):
    ticket=value(cost=600)
    assert budget.reserve(ticket,[2,2,2],now=100) is None
    ticket['reserved']=True
    monkeypatch.setattr(budget,'time',NS(time=lambda:100))
    budget.start_attempt(ticket,'first'); budget.record_usage(ticket,'first',100)
    monkeypatch.setattr(budget,'time',NS(time=lambda:140))
    assert budget.extra_attempt(ticket,tpm=1000)
    budget.start_attempt(ticket,'second'); budget.record_usage(ticket,'second',None)
    ticket.update(physical_attempts=2,used_tokens=100,unknown_attempts=1)
    budget.release(ticket)
    with budget._connect() as db:
        assert db.execute('SELECT created,tokens,known FROM attempts ORDER BY created').fetchall()==[(100,100,1),(140,600,0)]
        assert db.execute('SELECT created FROM leases').fetchone()[0]==100
    assert budget.reserve(value(cost=400),[2,2,2],now=161,tpm=1000) is None


def test_dead_owner_keeps_unknown_request_until_original_deadline():
    a=value(flight_keys=['logical'],request_timeout=1)
    assert budget.reserve(a,[4,4,4],now=100) is None
    with budget._connect() as db: db.execute('UPDATE leases SET pid=99999999')
    assert budget.reserve(value(flight_keys=['logical']),[4,4,4],now=101)=='flight'
    assert budget.reserve(value(flight_keys=['logical']),[4,4,4],now=117) is None


def test_oversized_card_does_not_stop_suitable_card_and_all_oversized_is_actionable():
    add(tpm=100); add('B',tpm=10000)
    used=[]
    run(runtime.TaskControl('same-model'),lambda _:used.append(judge.active_config()['connection_name']))
    assert used==['B']
    providers.save(dict(id=providers.load()[1]['id'],enabled=False))
    with pytest.raises(judge.RequestConfigurationError,match='Token上限'):
        run(runtime.TaskControl('same-model'),lambda _:pytest.fail('不能发送'))


def test_different_jobs_never_share_one_evaluation():
    add(); add('B')
    started=threading.Barrier(2)
    calls=[]
    def work(_): calls.append(1); started.wait(2); return 'ok'
    a,b=runtime.TaskControl('same-model'),runtime.TaskControl('same-model')
    a.statistics_job='job-a'; b.statistics_job='job-b'
    with ThreadPoolExecutor(max_workers=2) as pool:
        x=pool.submit(run,a,work); y=pool.submit(run,b,work)
        x.result(3); y.result(3)
    assert len(calls)==2


def test_cooldown_persists_and_recovers_with_one_probe(monkeypatch):
    ticket=value()
    assert scheduler.admit('account','same-model',1,ticket=ticket)
    error=judge.RateLimitError('rate'); error.retry_after=30
    scheduler.leave('account','same-model',error,ticket=ticket)
    scheduler._SCOPES.clear()
    next_ticket=value()
    assert not scheduler.admit('account','same-model',2,ticket=next_ticket)
    assert next_ticket['waiting_reason']=='cooldown'
    for scope in scheduler._SCOPES.values(): scope.cooldown=time.monotonic()-.01
    assert scheduler.admit('account','same-model',2,ticket=next_ticket)
    assert not scheduler.admit('account','same-model',3,ticket=value())
    scheduler.leave('account','same-model',ticket=next_ticket)
    assert all(not s.cooldown for s in scheduler._SCOPES.values())


def test_statistics_keeps_estimated_unknown_usage_separate():
    report=stats.usage_summary([dict(usage=dict(total_tokens=100),estimated_tokens=200),
                              dict(usage={},estimated_tokens=300)])
    assert report['total_tokens']==100 and report['estimated_unknown_tokens']==300
    assert report['usage_coverage']==.5 and report['unknown_usage_requests']==1


@pytest.mark.parametrize('error',[judge.AuthenticationError('bad'),judge.RateLimitError('rate')])
def test_managed_compatibility_entry_never_adds_another_retry_layer(monkeypatch,error):
    calls=[]
    def fail(*args,**kwargs): calls.append(1); raise error
    monkeypatch.setattr(runtime.LOCAL,'shared_admitted',True,raising=False)
    monkeypatch.setattr(judge,'_chat_once_request',fail)
    monkeypatch.setattr(judge,'retry_wait',lambda *a:pytest.fail('不得在工作线程叠加重试等待'))
    with pytest.raises(type(error)):
        judge._chat_once(None,'same-model',[],task_type='classification_v42')
    assert calls==[1]


def test_model_permission_blocks_only_that_model_and_retry_does_not_edit_config():
    from app import app
    ident=add()
    other=add('B')
    cfg=providers.get(ident)
    providers.save(dict(id=other),config={**cfg,'model':'another-model'})
    providers.finished(providers.configs()[0],judge.ModelAccessError('model permission'))
    assert [r['connection_id'] for r in providers.configs()]==[other]
    before=providers.path().read_bytes()
    response=app.test_client().patch('/api/providers/'+ident,json=dict(action='retry'),headers={'Origin':'http://localhost'})
    assert response.status_code==200 and providers.path().read_bytes()==before
    assert len(providers.configs())==2


def test_clearing_learned_history_does_not_erase_server_cooldown():
    ticket=value()
    assert scheduler.admit('account','same-model',1,ticket=ticket)
    error=judge.RateLimitError('rate'); error.retry_after=30
    scheduler.leave('account','same-model',error,ticket=ticket)
    scheduler.history_path().unlink()
    scheduler._SCOPES.clear()
    pending=value()
    assert not scheduler.admit('account','same-model',2,ticket=pending)
    assert pending['waiting_reason']=='cooldown'
