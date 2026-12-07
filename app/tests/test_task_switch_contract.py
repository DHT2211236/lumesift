"""Exercise real Flask routes with controlled concurrent I/O, never a running app."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import app as server

ORIGIN = {"Origin": "http://localhost"}


@pytest.fixture
def tasks(monkeypatch, tmp_path):
    for key in ('JOBS', 'SESSIONS', 'INFOS_BY_JOB', '_WORK_DIR_CACHE', '_SWITCH_REQUESTS', '_TASK_LOCKS', '_TASK_READERS', '_PROJECT_VIEWS'):
        monkeypatch.setattr(server, key, {})
    for key in ('SESSION', 'JOB', 'ACTIVE_JOB', 'LAST_INFOS'):
        monkeypatch.setattr(server, key, None)
    monkeypatch.setattr(server, '_SWITCH_SEQ', 0)
    monkeypatch.setattr(server, '_SWITCH_GENERATION', 0)
    monkeypatch.setattr(server, '_ACTIVATION_ID', '')
    monkeypatch.setattr(server, 'DATA', tmp_path / 'data')
    monkeypatch.setattr(server, '_CACHE_MUTATIONS', 0)
    monkeypatch.setattr(server, '_CACHE_CLEANING', False)
    monkeypatch.setattr(server, '_DATA_SWITCH_TOKEN', '')
    monkeypatch.setattr(server, '_bind_thread_job', server._bind_thread_job)
    server._bind_thread_job(None)
    for jid in ['a', 'b', 'c', *map(str, range(1, 7))]:
        folder = tmp_path / jid
        folder.mkdir()
        path = str(folder / (jid + '.jpg'))
        group = server.GroupState(images=[path], left=path)
        state = server.SessionState(folder=str(folder), dry_run=True, job_id=jid, groups=[group], prescreen_enabled=False)
        job = server.JobState(folder=str(folder), dry_run=True, job_id=jid, status='done', session_phase='selection')
        server.JOBS[jid], server.SESSIONS[jid] = job, state
        server.INFOS_BY_JOB[jid] = []
    server.ACTIVE_JOB = 'a'
    server.JOB, server.SESSION = server.JOBS['a'], server.SESSIONS['a']
    return tmp_path


def activate(jid, seq, rid=None):
    return server.app.test_client().post('/api/activate', json=dict(job_id=jid, switch_seq=seq,
        request_id=rid or 'request-'+str(seq), switch_epoch=server._SWITCH_EPOCH), headers=ORIGIN)


def query(seq):
    return server.app.test_client().get('/api/activate', query_string=dict(request_id='request-'+str(seq), switch_epoch=server._SWITCH_EPOCH))


@pytest.mark.parametrize('order', [[6, 2, 5, 1, 4, 3], [1, 2, 3, 4, 5, 6]])
def test_six_real_parallel_activations_recheck_before_commit(tasks, monkeypatch, order):
    entered = {i: threading.Event() for i in range(1, 7)}
    release = {i: threading.Event() for i in range(1, 7)}
    original = server._prepare_activation
    def slow(jid):
        result = original(jid)
        entered[int(jid)].set()
        assert release[int(jid)].wait(5)
        return result
    monkeypatch.setattr(server, '_prepare_activation', slow)
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {}
        for i in range(1, 7):
            futures[i] = pool.submit(activate, str(i), i)
            assert entered[i].wait(3)
        assert query(6).json['state'] == 'pending'
        for i in order:
            release[i].set()
            result = futures[i].result(3)
            assert result.json['state'] == ('committed' if i == 6 else 'superseded')
    assert server.ACTIVE_JOB == '6'
    assert query(6).json['activation_id']
    assert query(6).json['current_job_id'] == '6'
    assert server.app.test_client().get('/api/activate').json['latest_seq'] == 6


def test_reverse_arrival_and_duplicate_request_id(tasks):
    winner = activate('6', 6)
    for i in [5, 4, 3, 2, 1]:
        assert activate(str(i), i).json['code'] == 'SWITCH_SUPERSEDED'
    assert activate('6', 6).json['activation_id'] == winner.json['activation_id']
    assert activate('b', 6, 'request-6').json['code'] == 'REQUEST_ID_CONFLICT'
    assert server.ACTIVE_JOB == '6'


def test_failed_latest_never_allows_older_slow_request_to_commit(tasks, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = server._prepare_activation
    def slow(jid):
        if jid == 'b':
            entered.set(); assert release.wait(5)
        return original(jid)
    monkeypatch.setattr(server, '_prepare_activation', slow)
    with ThreadPoolExecutor() as pool:
        old = pool.submit(activate, 'b', 1)
        assert entered.wait(3)
        assert activate('missing', 2).json['state'] == 'failed'
        assert server.ACTIVE_JOB == 'a'
        release.set()
        assert old.result(3).json['state'] == 'superseded'
    assert server.ACTIVE_JOB == 'a'
    assert query(2).json['state'] == 'failed'


def test_ack_loss_query_epoch_and_unknown(tasks):
    activate('b', 1)  # Discard transport ACK; status resolves actual commit.
    assert query(1).json['state'] == 'committed'
    assert query(0).json['state'] == 'unknown'
    response = server.app.test_client().get('/api/activate?switch_epoch=old&request_id=request-1')
    assert response.status_code == 409 and response.json['state'] == 'unknown'
    assert activate('a', 2).json['state'] == 'committed'
    assert query(1).json['current_job_id'] == 'a'


@pytest.mark.parametrize('lock_name', ['LOCK', 'task'])
def test_busy_lock_returns_without_waiting_and_retains_active(tasks, lock_name):
    held, release = threading.Event(), threading.Event()
    lock = server.LOCK if lock_name == 'LOCK' else server._task_lock_for('b')
    def holder():
        with lock:
            held.set(); assert release.wait(5)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(holder); assert held.wait(3)
        started = time.monotonic()
        response = activate('b', 1)
        elapsed = time.monotonic()-started
        release.set(); pending.result(3)
    assert response.json['code'] == 'TASK_BUSY' and elapsed < .5
    assert server.ACTIVE_JOB == 'a'


def test_busy_background_target_can_be_viewed_without_loading_snapshot(tasks, monkeypatch):
    job = server.JOBS['b']; job.worker_active = True; job.status = 'hashing'
    server.SESSIONS.pop('b')
    monkeypatch.setattr(server, '_load_session_memory', lambda _: pytest.fail('busy target must not read snapshots'))
    assert activate('b', 1).status_code == 200
    assert server.SESSION is None
    response = server.app.test_client().post('/api/choose', json={'choice':'left'}, headers=dict(ORIGIN, **{'X-Task-ID':'b'}))
    assert response.json['code'] == 'TASK_BUSY'


def test_slow_bound_read_stays_on_target_while_other_task_commits(tasks, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = server._repair_terminal_job
    def slow(job):
        if job.job_id == 'a':
            entered.set(); assert release.wait(5)
        return original(job)
    monkeypatch.setattr(server, '_repair_terminal_job', slow)
    with ThreadPoolExecutor() as pool:
        reading = pool.submit(lambda: server.app.test_client().get('/api/job?job_id=a'))
        assert entered.wait(3)
        assert activate('b', 1).status_code == 200
        release.set(); result = reading.result(3)
    assert result.json['job_id'] == 'a' and result.json['folder'] == str(tasks/'a')
    for route in ['/api/job', '/api/status', '/api/ai_review', '/api/group']:
        result = server.app.test_client().get(route+'?job_id=a')
        assert result.json['job_id'] == 'a'
    assert server.ACTIVE_JOB == 'b'


def test_write_bound_before_switch_finishes_only_on_original_task(tasks, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    writes = []
    original_save = server.save_state
    def slow(state):
        writes.append(state.job_id)
        entered.set(); assert release.wait(5)
        return original_save(state)
    monkeypatch.setattr(server, 'save_state', slow)
    a, b = server.SESSIONS['a'], server.SESSIONS['b']
    a.undo_stack = [{'original': True}]
    b.undo_stack = [{'keep': True}]
    with ThreadPoolExecutor() as pool:
        writing = pool.submit(lambda: server.app.test_client().post('/api/skip_group', json={}, headers=dict(ORIGIN, **{'X-Task-ID':'a'})))
        assert entered.wait(3)
        assert activate('b', 1).status_code == 200
        release.set(); assert writing.result(3).status_code == 200
    assert writes and set(writes) == {'a'}
    assert not a.undo_stack and b.undo_stack == [{'keep': True}]
    assert server.SESSION is b
    refused = server.app.test_client().post('/api/skip_group', json={}, headers=dict(ORIGIN, **{'X-Task-ID':'a'}))
    assert refused.json['code'] == 'TASK_MISMATCH'


def test_smb_slow_snapshot_failure_does_not_hold_global_lock(tasks, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    server.SESSIONS.pop('b')
    def broken(job):
        entered.set(); assert release.wait(5)
        raise OSError(5, 'simulated SMB read failure')
    monkeypatch.setattr(server, '_load_session_memory', broken)
    with ThreadPoolExecutor() as pool:
        slow = pool.submit(activate, 'b', 1); assert entered.wait(3)
        assert server.LOCK.acquire(blocking=False); server.LOCK.release()
        assert activate('c', 2).status_code == 200
        release.set(); assert slow.result(3).json['state'] == 'superseded'
    assert server.ACTIVE_JOB == 'c'


def test_idle_save_is_not_on_switch_path_and_pins_target(tasks, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    original = server._save_session_memory
    def slow(state):
        if state.job_id == 'b':
            entered.set(); assert release.wait(5)
        original(state)
    monkeypatch.setattr(server, '_save_session_memory', slow)
    monkeypatch.setattr(server, '_cache_busy_reason', lambda: '')
    # Only b is a parking candidate; c remains busy but can still be viewed.
    server.JOBS['c'].worker_active = True
    for key in list(server.SESSIONS):
        if key not in {'a', 'b', 'c'}: server.SESSIONS.pop(key)
    with ThreadPoolExecutor() as pool:
        save = pool.submit(server._release_idle_memory); assert entered.wait(3)
        assert activate('c', 1).status_code == 200
        assert activate('b', 2).json['code'] == 'TASK_BUSY'
        release.set()
        try:
            save.result(3)
        except TimeoutError:  # G6：超时时带上各阶段耗时，区分保存、模型拆除和 gc，不放宽 3 秒
            raise AssertionError(f"闲置释放放行后 3 秒未结束：{dict(server.IDLE_RELEASE_TIMINGS)}") from None
    assert server.ACTIVE_JOB == 'c'


def test_idle_save_with_leftover_slow_local_vision_worker(tasks, monkeypatch):
    """G6：全量中前序测试留下本地视觉进程（Mac 上可能仍在导入模型）。同一契约：放行后 3 秒内结束，不放宽。"""
    from pic_selecter import vision

    class SlowWorker:
        closed = threading.Event()

        def close(self):
            time.sleep(4)
            self.closed.set()
    monkeypatch.setattr(vision, "_WORKER", SlowWorker())
    monkeypatch.setattr(vision, "_MODEL_USERS", 0)
    test_idle_save_is_not_on_switch_path_and_pins_target(tasks, monkeypatch)
    assert server.IDLE_RELEASE_TIMINGS["models_released"] is True and vision._WORKER is None


def test_background_thread_local_job_is_not_request_snapshot(tasks):
    server._bind_thread_job(server.JOBS['c'])
    with server.app.test_request_context('/api/status?job_id=a'):
        assert server._bind_request_task() is None
        try:
            assert server._current_thread_job().job_id == 'c'
            assert server._task_view('JOB', server.JOB).job_id == 'a'
        finally: server._unbind_request_task(None)
    server._bind_thread_job(None)
    assert server._current_thread_job().job_id == 'a'
