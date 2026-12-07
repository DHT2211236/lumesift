"""Archive receipts with generated files only; no production process or model calls."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

import app as server
from pic_selecter import archive_progress, edition, file_transfers, photo_cache, selection
from pic_selecter import rating_decisions_v2 as ratings
from test_rating_preferences import score

APPLY = '/api/ai_review/apply'
STATUS = APPLY + '/status'


def post(data, **kwargs):
    headers = {'Origin': 'http://localhost', **kwargs.pop('headers', {})}
    return server.app.test_client().post(APPLY, json=data, headers=headers, **kwargs)


def query(data, **kwargs):
    return server.app.test_client().get(STATUS, query_string=data, **kwargs)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    for key in ('JOBS', 'SESSIONS', '_PROJECT_VIEWS', '_WORK_DIR_CACHE', '_TASK_LOCKS', '_TASK_READERS', '_TASK_OPERATIONS'):
        monkeypatch.setattr(server, key, {})
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', archive_progress.Operations())
    monkeypatch.setattr(server, 'DATA', tmp_path / 'data')
    monkeypatch.setattr(ratings, 'DATA', tmp_path / 'data')
    monkeypatch.setattr(photo_cache, 'ROOT', tmp_path / 'cache')
    monkeypatch.setattr(edition, 'LEGACY_REGISTRY', tmp_path / 'no-legacy')
    folder, root = tmp_path / 'photos', tmp_path / 'archive'
    folder.mkdir(); root.mkdir()
    paths = []
    for n in range(3):
        path = folder / f'{n}.jpg'
        Image.new('RGB', (32, 24), (40*n, 10, 20)).save(path)
        paths.append(str(path))
    group = server.GroupState(images=paths, ai_scores={p: score(n) for n, p in enumerate(paths)},
                              finished=True, review_status='confirmed', decision_source='manual_confirm')
    state = server.SessionState(folder=str(folder), job_id='archive-2308', dry_run=False, mode='copy',
        engine='tycoon', tycoon_ai=True, pipeline_version=selection.VERSION,
        selection_config={'archive_layout': 'levels_0123', 'star_mapping': '345'},
        archive_root=str(root), archive_layout='selected_root_v1', groups=[group])
    job = server.JobState(folder=str(folder), job_id=state.job_id, dry_run=False, engine='tycoon', status='done(ai-review)')
    monkeypatch.setattr(server, 'SESSION', state)
    monkeypatch.setattr(server, 'JOB', job)
    monkeypatch.setattr(server, 'ACTIVE_JOB', state.job_id)
    server.JOBS[state.job_id] = job; server.SESSIONS[state.job_id] = state
    server._bind_thread_job(None)
    ratings.accept(state, 'use_ai', [])
    return state, group, paths, dict(job_id=state.job_id, operation_id='archive-test')


def pair(state, group, path):
    raw = str(Path(path).with_suffix('.ARW'))
    Path(raw).write_bytes(b'synthetic-raw')
    assert ratings.write_rating(raw, 0)[0] is None
    state.companions[path] = [raw]
    group.rating_decisions.clear()
    ratings.accept(state, 'use_ai', [])
    return raw


@pytest.mark.parametrize('mode,same_volume', [('copy', True), ('move', True), ('move', False)])
def test_true_progress_pair_and_final_replay(archive, monkeypatch, mode, same_volume):
    state, group, paths, data = archive
    raw = pair(state, group, paths[0]); state.mode = mode
    monkeypatch.setattr(file_transfers, '_same_volume', lambda *_: same_volume)
    entered, release = threading.Event(), threading.Event()
    transfer, saves = server._transfer_main_with_companions, []
    real_save = server.save_state
    def save(s):
        saves.append(1); real_save(s)
    monkeypatch.setattr(server, 'save_state', save)
    def slow(path, *args):
        if path == paths[1]:
            entered.set(); assert release.wait(8)
        return transfer(path, *args)
    monkeypatch.setattr(server, '_transfer_main_with_companions', slow)
    with ThreadPoolExecutor() as pool:
        running = pool.submit(post, data); assert entered.wait(5)
        try:
            started = time.monotonic()
            snapshots = [query(data) for _ in range(5)]
            assert time.monotonic() - started < 1
            assert all(r.status_code == 200 for r in snapshots)
            q = snapshots[-1].json
            assert (q['status'], q['total'], q['completed'], q['failed_count'], q['skipped']) == ('running', 3, 1, 0, 0)
            assert q['stage'] == 'transferring' and q['elapsed_ms'] >= 0 and q['result'] is None
            assert post(data).status_code == 202
            assert post({**data, 'job_id': 'other'}).status_code == 409
            assert query({**data, 'job_id': 'other'}).status_code == 404
            assert query(data, headers={'X-Task-ID': 'other'}).status_code == 409
            assert post(data, headers={'Origin': 'https://invalid.example'}).status_code == 403
            assert query(data, headers={'Origin': 'https://invalid.example'}).status_code == 403
            assert query(data, base_url='http://invalid.example').status_code == 403
        finally:
            release.set(); response = running.result(8)
    final = response.json
    assert response.status_code == 200 and final['status'] == 'completed'
    assert (final['completed'], final['failed_count'], final['total'], final['skipped']) == (3, 0, 3, 0)
    assert final['result']['ok'] and len(final['result']['results'][0]['archived']) == 3
    assert query(data).json == final == post(data).json
    # Copy adds one durable publication proof per metadata replacement (three JPEGs plus RAW XMP).
    assert len(saves) == (17 if mode == 'copy' else 10)
    dest = next(e['dst'] for e in group.move_log if e.get('src') == paths[0] and e['kind'] == 'score')
    assert Path(dest).with_suffix('.ARW').is_file() and Path(dest).with_suffix('.xmp').is_file()
    assert Path(paths[0]).exists() == (mode == 'copy') and Path(raw).exists() == (mode == 'copy')
    assert not server._TASK_OPERATIONS and not any(server._TASK_READERS.values())
    # A later operation counts only work performed in that operation.
    second = post({**data, 'operation_id': 'second'}).json
    assert second['status'] == 'completed' and second['completed'] == 0 and second['skipped'] == 3


@pytest.mark.parametrize('failure', ['pair', 'xmp', 'rating', 'verification'])
def test_partial_failures_count_primary_once_and_keep_receipts(archive, monkeypatch, failure):
    state, group, paths, data = archive
    raw = pair(state, group, paths[0])
    real_transfer = server._do_transfer
    if failure in {'pair', 'xmp'}:
        failing_path = raw if failure == 'pair' else str(Path(paths[0]).with_suffix('.xmp'))
        monkeypatch.setattr(server, '_do_transfer', lambda src, *a: (False, 'injected transfer failure') if src == failing_path else real_transfer(src, *a))
    elif failure == 'rating':
        real_rating = ratings.write_rating
        monkeypatch.setattr(ratings, 'write_rating', lambda p, r: ('injected rating failure', None) if Path(p).name == '0.jpg' else real_rating(p, r))
    else:
        real_verify = ratings.verified_identities
        def verify(s, path, *args):
            if path == paths[0]: raise ValueError('injected identity failure')
            return real_verify(s, path, *args)
        monkeypatch.setattr(ratings, 'verified_identities', verify)
    response = post(data)
    assert response.status_code == 200
    final = response.json
    assert final['status'] == 'failed' and not final['result']['ok']
    assert (final['completed'], final['failed_count'], final['total']) == (2, 1, 3)
    assert query(data).json == final == post(data).json
    if failure != 'verification':
        assert any(e.get('src') == paths[0] and e['kind'] == 'score' for e in group.move_log)
    assert not group.applied and all(Path(p).is_file() for p in paths)


@pytest.mark.parametrize('mode', ['copy', 'move'])
@pytest.mark.parametrize('boundary', ['photo', 'final'])
def test_failed_save_never_promotes_uncommitted_photo(archive, monkeypatch, mode, boundary):
    state, group, paths, data = archive; state.mode = mode
    real_save = server.save_state
    def save(s):
        entry = next((e for e in group.move_log if e.get('src') == paths[0] and e['kind'] == 'score'), None)
        if boundary == 'photo' and entry is not None and (mode == 'move' or entry.get('rating_status') == 'written'):
            raise OSError('injected photo save failure')
        if boundary == 'final' and group.applied:
            raise OSError('injected final save failure')
        real_save(s)
    monkeypatch.setattr(server, 'save_state', save)
    response = post(data)
    assert response.status_code == 500 and response.json['status'] == 'failed'
    assert response.json['completed'] == (0 if boundary == 'photo' else 3)
    assert response.json['failed_count'] == (1 if boundary == 'photo' else 0)
    assert response.json['skipped'] == (2 if boundary == 'photo' else 0)
    assert any(e['kind'] == 'score' for e in group.move_log)
    assert query(data).json == response.json == post(data).json
    # Final group flags may fail after already durable per-photo success; keep those successes.
    if boundary == 'photo':
        assert not group.applied
        monkeypatch.setattr(server, 'save_state', real_save)
        resumed = post({**data, 'operation_id': 'resume-save'}).json
        assert resumed['status'] == 'completed' and resumed['completed'] == 3


def test_status_has_no_source_io_or_task_lock_and_unknown_stays_unknown(archive, monkeypatch):
    state, group, paths, data = archive
    assert post(data).json['status'] == 'completed'
    def forbidden(*a, **kw): raise AssertionError('status entered file/task work')
    monkeypatch.setattr(server, '_acquire_task_locks', forbidden)
    monkeypatch.setattr(server, '_publish_review_images', forbidden)
    monkeypatch.setattr(Path, 'stat', forbidden)
    monkeypatch.setattr(Path, 'open', forbidden)
    assert query(data).json['completed'] == 3
    server._ARCHIVE_OPERATIONS.records.clear()
    for _ in range(3):
        r = query(data)
        assert r.status_code == 404 and r.json['code'] == 'OPERATION_NOT_FOUND'
    assert not server._ARCHIVE_OPERATIONS.records


def test_skips_duplicates_and_legacy_contract(archive):
    state, group, paths, data = archive
    group.images.append(paths[0])
    group.rating_decisions.pop(paths[2])
    final = post(data).json
    # Only accepted photos belong to the archive operation; unaccepted photos stay put.
    assert (final['total'], final['completed'], final['skipped']) == (2, 2, 0)
    assert len(group.move_log) == len({(e['src'], e['dst'], e['kind']) for e in group.move_log})
    old = post({'job_id': state.job_id})
    assert old.status_code == 200 and 'operation_id' not in old.json and 'results' in old.json


@pytest.mark.parametrize('invalid', [None, '', [], {}, 'a/b', 'x'*129, 123])
def test_invalid_ids_rejected_before_work(archive, invalid):
    state, group, paths, data = archive
    assert post({**data, 'operation_id': invalid}).status_code == 400
    assert not group.move_log and not server._ARCHIVE_OPERATIONS.records


def test_task_identity_and_missing_job(archive):
    state, group, paths, data = archive
    assert post({**data, 'job_id': 'other'}).status_code == 409
    assert post({'operation_id': data['operation_id']}).status_code == 400
    assert post(data, headers={'X-Task-ID': 'other'}).status_code == 409
    assert not group.move_log


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_legacy_commit_remains_batched(archive, monkeypatch, mode):
    state, group, paths, data = archive
    state.pipeline_version = ''; state.mode = mode
    group.winner, group.losers = paths[0], paths[1:]
    entered, release = threading.Event(), threading.Event()
    real_save, saves = server.save_state, []
    def save(s):
        saves.append(1); entered.set(); assert release.wait(5); real_save(s)
    monkeypatch.setattr(server, 'save_state', save)
    with ThreadPoolExecutor() as pool:
        run = pool.submit(post, data); assert entered.wait(4)
        try:
            assert query(data).json['completed'] == 0
        finally:
            release.set(); r = run.result(6)
    assert r.json['completed'] == 3 and r.json['status'] == 'completed' and len(saves) == 1


def test_ledger_is_bounded_without_evicting_running_and_deduplicates():
    ledger = archive_progress.Operations(limit=2, ttl=10)
    first, created = ledger.begin('a', 'one'); assert created
    same, created = ledger.begin('a', 'one'); assert same is first and not created
    ledger.prepare(first, ['photo', 'photo'])
    ledger.report(first, 'photo', 'completed'); ledger.report(first, 'photo', 'completed')
    assert first['completed'] == first['total'] == 1
    second, _ = ledger.begin('b', 'two')
    with pytest.raises(ValueError): ledger.begin('c', 'three')
    ledger.finish(first, {'ok': True}, 200)
    third, _ = ledger.begin('c', 'three')
    assert set(ledger.records) == {'two', 'three'} and second['status'] == 'running'
    ledger.finish(third, {'ok': True}, 200)
    third['ended'] -= 11
    ledger.begin('d', 'four')
    assert set(ledger.records) == {'two', 'four'}


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_new_operation_resumes_partial_pair_without_recounting_previous_successes(archive, monkeypatch, mode):
    state, group, paths, data = archive
    raw = pair(state, group, paths[0]); state.mode = mode
    transfer = server._do_transfer
    monkeypatch.setattr(server, '_do_transfer', lambda src, *a: (False, 'pair interrupted') if src == raw else transfer(src, *a))
    first = post(data).json
    assert (first['completed'], first['failed_count']) == (2, 1)
    receipt = next(e for e in group.move_log if e['kind'] == 'score' and e['src'] == paths[0])
    assert receipt['companion_failed'] and Path(receipt['dst']).is_file()
    monkeypatch.setattr(server, '_do_transfer', transfer)
    resumed = post({**data, 'operation_id': 'resume-pair'}).json
    assert resumed['status'] == 'completed'
    assert (resumed['completed'], resumed['skipped'], resumed['failed_count']) == (1, 2, 0)
    assert not receipt['companion_failed'] and group.applied
    assert len([e for e in group.move_log if e['kind'] == 'score']) == 3
    assert query(data).json == first  # Old receipt remains immutable.


def test_changed_failed_transfer_still_refuses_recovery(archive, monkeypatch):
    state, group, paths, data = archive
    raw = pair(state, group, paths[0]); state.mode = 'move'
    transfer = server._do_transfer
    monkeypatch.setattr(server, '_do_transfer', lambda src, *a: (False, 'pair interrupted') if src == raw else transfer(src, *a))
    assert post(data).json['failed_count'] == 1
    receipt = next(e for e in group.move_log if e['kind'] == 'score' and e['src'] == paths[0])
    Path(receipt['dst']).write_bytes(b'external modification')
    monkeypatch.setattr(server, '_do_transfer', transfer)
    resumed = post({**data, 'operation_id': 'resume-changed'}).json
    assert resumed['status'] == 'failed' and resumed['completed'] == 0 and resumed['failed_count'] == 1
    assert Path(receipt['dst']).read_bytes() == b'external modification' and Path(raw).is_file()


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_legacy_failed_batch_save_has_no_success_receipts(archive, monkeypatch, mode):
    state, group, paths, data = archive
    state.pipeline_version = ''; state.mode = mode
    group.winner, group.losers = paths[0], paths[1:]
    def fail(_): raise OSError('batch state save interrupted')
    monkeypatch.setattr(server, 'save_state', fail)
    final = post(data).json
    assert final['status'] == 'failed' and final['completed'] == 0
    assert group.move_log  # Retain existing in-memory and transfer journal recovery information.


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_dry_run_never_counts_simulated_transfers_as_success(archive, mode):
    state, group, paths, data = archive; state.dry_run = True; state.mode = mode
    final = post(data).json
    assert final['status'] == 'completed' and final['completed'] == 0 and final['skipped'] == 3
    assert not group.move_log and all(Path(p).is_file() for p in paths)


def test_precheck_409_failure_receipt_is_replayable(archive):
    state, group, paths, data = archive
    state.pipeline_version = ''; group.finished = False
    response = post(data)
    assert response.status_code == 409 and response.json['status'] == 'failed'
    assert response.json['result']['blocked'] and response.json['completed'] == 0
    assert query(data).status_code == 200 and query(data).json == response.json
    assert post(data).status_code == 409 and post(data).json == response.json
    assert not group.move_log


# Reuse generated child snapshots from the existing project tests.
from test_task_parts import isolated
from test_merged_tasks import project, activate


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_merged_archive_counts_primary_children_and_isolates_poll_identity(project, monkeypatch, mode):
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', archive_progress.Operations())
    state = activate()
    state.mode = mode
    root = project.parent / 'merged-archive'; root.mkdir()
    for child in state._part_sessions.values():
        child.mode = mode; child.archive_root = str(root); child.archive_layout = 'selected_root_v1'
    ratings.accept(state, 'use_ai', [])
    data = dict(job_id=state.job_id, operation_id='merged-archive')
    r = post(data)
    assert r.status_code == 200 and r.json['status'] == 'completed', r.json
    assert (r.json['total'], r.json['completed'], r.json['skipped']) == (2, 2, 0)
    assert query(data).json == r.json
    assert query({**data, 'job_id': 'part-0'}).status_code == 404
    assert all(g.applied for child in state._part_sessions.values() for g in child.groups)
