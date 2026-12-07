"""Merged task persistence and bounded archive preparation; generated fixtures only."""
import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

import app as server
from pic_selecter import archive_progress, grouper, photo_cache, selection
from pic_selecter import rating_decisions_v2 as ratings
from test_archive_progress_2308 import archive, post, query
from test_merged_tasks import project, activate
from test_task_parts import isolated
from test_rating_preferences import score


def test_merged_flag_and_single_summary_survive_registry_reload(project, monkeypatch):
    monkeypatch.delenv('PIC_SELECTER_NO_REGISTRY')
    monkeypatch.setattr(server, '_jobs_registry_path', lambda: project.parent / 'registry.json')
    activate()
    response = server.app.test_client().get('/api/jobs').json
    parent = response['projects']['p']['task']
    assert parent['job_id'] == 'project:p' and parent['merged']
    assert set(parent['child_job_ids']) == {'part-0', 'part-1'}
    assert parent['photo_count'] == 2
    assert all(j['project_merged'] for j in response['jobs'])
    server.JOBS.clear()
    server.load_jobs_registry()
    assert all(j.project_merged for j in server.JOBS.values())
    assert server.app.test_client().get('/api/jobs').json['projects']['p']['merged']
    activate()
    assert len(server.SESSION.groups) == 2


def test_failed_merge_flag_save_does_not_publish_merged_task(project, monkeypatch):
    monkeypatch.setattr(server, 'save_jobs_registry', lambda **kw: (_ for _ in ()).throw(OSError('disk full')))
    response = server.app.test_client().post('/api/activate', json={'job_id': 'project:p'}, headers={'Origin': 'http://localhost'})
    assert response.status_code == 409
    assert all(not j.project_merged for j in server.JOBS.values())
    assert server.ACTIVE_JOB != 'project:p'


def test_merged_idle_rerate_is_readable_while_archive_owns_all_part_locks(project):
    activate()
    lock = server._task_lock_for('project:p')
    entered, release = threading.Event(), threading.Event()
    def hold():
        with lock:
            entered.set()
            assert release.wait(5)
    with ThreadPoolExecutor() as pool:
        running = pool.submit(hold)
        assert entered.wait(2)
        try:
            started = time.monotonic()
            response = server.app.test_client().get('/api/ai_review/rerate?job_id=project:p')
            assert time.monotonic() - started < 1
            assert response.status_code == 200 and response.json['task']['status'] == 'idle'
            blocked = server.app.test_client().post('/api/ai_review/rerate', json={'job_id': 'project:p'}, headers={'Origin': 'http://localhost'})
            assert blocked.status_code == 409
        finally:
            release.set()
            running.result(2)


def test_preparation_does_not_resolve_unused_sidecars_and_counts_only_accepted(archive, monkeypatch):
    state, group, paths, data = archive
    group.rating_decisions.pop(paths[-1])
    seen = []
    def no_sidecar(*a, **kw):
        raise AssertionError('unused sidecar resolution during preparation')
    monkeypatch.setattr(server, 'sidecar_path', no_sidecar)
    def execute(report):
        snapshot = query(data).json
        seen.append(snapshot)
        for path in paths[:2]:
            report(path, 'processing')
            assert query(data).json['current_file'] == path
            report(path, 'completed')
        return server.jsonify(ok=True, failed=[], results=[])
    monkeypatch.setattr(server, '_execute_ai_review_apply', execute)
    response = post(data)
    assert response.status_code == 200 and response.json['completed'] == 2
    assert seen[0]['check_done'] == seen[0]['check_total'] == 3
    assert seen[0]['total'] == 2


def test_preparing_stage_has_independent_readable_progress(archive, monkeypatch):
    state, group, paths, data = archive
    state.pipeline_version = ''
    entered, release = threading.Event(), threading.Event()
    original = server.sidecar_path
    def slow(path, **kw):
        if str(path) == paths[1]:
            entered.set()
            assert release.wait(5)
        return original(path, **kw)
    monkeypatch.setattr(server, 'sidecar_path', slow)
    monkeypatch.setattr(server, '_execute_ai_review_apply', lambda report: server.jsonify(ok=True, failed=[], results=[]))
    with ThreadPoolExecutor() as pool:
        running = pool.submit(post, data)
        assert entered.wait(3)
        try:
            status = query(data)
            assert status.status_code == 200
            assert status.json['stage'] == 'preparing'
            assert (status.json['check_done'], status.json['check_total']) == (1, 3)
            assert status.json['current_file'] == paths[1]
            assert status.json['total'] == 0
        finally:
            release.set()
            assert running.result(3).status_code == 200


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_verified_pair_proof_is_reused_without_preview_decode(archive, monkeypatch, mode):
    state, group, paths, data = archive
    state.mode = mode
    paired = Path(paths[0]).with_suffix('.png')
    Image.open(paths[0]).save(paired)
    state.companions[paths[0]] = [str(paired)]
    cached = photo_cache.ensure(paths[0], [str(paired)], folder=state.folder)
    assert cached['pair_proof_version'] == 1 and cached['pair_proof']
    group.rating_decisions.clear()
    ratings.accept(state, 'use_ai', [])
    original_compare = grouper._same_photo_preview
    def forbidden(*args):
        if any(str(Path(p).parent) == state.folder for p in args):
            raise AssertionError('unchanged verified source pair was decoded again')
        # Newly created destination files must still be verified before metadata writes.
        return original_compare(*args)
    monkeypatch.setattr(grouper, '_same_photo_preview', forbidden)
    response = post(data)
    assert response.status_code == 200 and response.json['status'] == 'completed', response.json
    assert response.json['completed'] == 3
    assert any(e['kind'] == 'score_companion' and e['src'] == str(paired) for e in group.move_log)


def test_917_photo_preparation_filters_636_without_original_io(archive, monkeypatch):
    state, group, paths, data = archive
    prototype = group.rating_decisions[paths[0]]
    state.groups = []
    accepted = []
    for part in range(10):
        photos = [str(Path(state.folder) / f'{n:04}.HIF') for n in range(part * 100, min(917, (part+1)*100))]
        scores = {p: score(0) for p in photos if int(Path(p).stem) < 636}
        decisions = {p: copy.deepcopy(prototype) for p in scores}
        g = server.GroupState(images=photos, ai_scores=scores, rating_decisions=decisions)
        state.groups.append(g)
        accepted.extend(scores)
    def forbidden(*a, **kw):
        raise AssertionError('preparation tried to inspect/decode originals')
    monkeypatch.setattr(server, 'sidecar_path', forbidden)
    def execute(report):
        snapshot = query(data).json
        assert snapshot['check_done'] == snapshot['check_total'] == 917
        assert snapshot['total'] == 636
        for path in accepted:
            report(path, 'processing')
            report(path, 'completed')
        return server.jsonify(ok=True, failed=[], results=[])
    monkeypatch.setattr(server, '_execute_ai_review_apply', execute)
    started = time.monotonic()
    response = post(data)
    assert time.monotonic() - started < 5
    assert response.json['status'] == 'completed' and response.json['completed'] == 636
    assert response.json['failed_count'] == response.json['skipped'] == 0


def test_ledger_current_file_never_advances_completed_count():
    ledger = archive_progress.Operations()
    record, _ = ledger.begin('task', 'operation')
    ledger.check(record, total=2, done=1, path='first')
    assert record['check_done'] == 1 and record['completed'] == 0
    ledger.prepare(record, ['first', 'second'])
    ledger.report(record, 'first', 'processing')
    assert record['current_file'] == 'first' and record['completed'] == 0
    ledger.report(record, 'first', 'completed')
    assert record['completed'] == 1


def test_changed_source_pair_proof_is_not_trusted(archive, monkeypatch):
    state, group, paths, data = archive
    paired = Path(paths[0]).with_suffix('.png')
    Image.open(paths[0]).save(paired)
    state.companions[paths[0]] = [str(paired)]
    cached = photo_cache.ensure(paths[0], [str(paired)], folder=state.folder)
    assert cached['pair_proof']
    group.rating_decisions.clear()
    ratings.accept(state, 'use_ai', [])
    Image.new('RGB', (40, 30), 'white').save(paired)
    assert photo_cache.lookup(paths[0], [str(paired)]) is None
    response = post(data)
    assert response.json['status'] == 'failed'
    assert any('变化' in str(row) for row in response.json['result']['failed'])
    assert Path(paths[0]).is_file() and paired.is_file()
    assert not any(e.get('src') == paths[0] for e in group.move_log)
