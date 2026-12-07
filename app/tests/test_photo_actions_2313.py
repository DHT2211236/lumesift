"""Generated fixtures only: action scope, crash recovery and SMB remount proofs."""
import copy
import json
import os
from pathlib import Path

import pytest

import app as server
from pic_selecter import file_checks, file_transfers, archive_undo, archive_recovery
from pic_selecter import rating_decisions_v2 as ratings
from pic_selecter import rater
from test_archive_progress_2308 import archive, post as apply, pair
from test_merged_tasks import project, activate as activate_project
from test_task_parts import isolated


def post(route, data):
    return server.app.test_client().post('/api/ai_review/' + route, json=data,
                                         headers={'Origin': 'http://localhost'})


@pytest.mark.parametrize('mapping,stars', [('123', 3), ('345', 5)])
def test_arena_is_manual_maximum_without_fabricated_ai_and_restores_original(archive, mapping, stars):
    state, group, paths, data = archive
    path = paths[0]
    ratings.write_rating(path, 5)
    group.images = [path]
    group.ai_scores = {}
    group.rating_decisions = {}
    group.winner = path
    group.losers = []
    group.decision_source = 'manual_arena'
    state.mode = 'rate'
    state.selection_config['star_mapping'] = mapping
    accepted = ratings.accept(state, 'preserve_manual', [])
    decision = group.rating_decisions[path]
    assert accepted['accepted'] and decision['effective_stars'] == stars
    assert decision['original_ratings'][path] == 5
    assert decision['rating_source'] == 'manual_arena' and not group.ai_scores
    assert ratings.archive_level(group, path) == 3
    assert ratings.write(state, server.save_state, {ratings.photo_id(path): decision['version']})['written']
    assert ratings.read_rating(path) == stars
    assert ratings.undo(state, server.save_state)['restored']
    assert ratings.read_rating(path) == 5


@pytest.mark.parametrize('check_mode', ['filename', 'content'])
@pytest.mark.parametrize('mapping,maximum', [('123', 3), ('345', 5)])
@pytest.mark.parametrize('winner_original', [None, 5])
def test_http_arena_after_ai_write_undo_replaces_accepted_decisions(archive, monkeypatch, check_mode, mapping, maximum, winner_original):
    from pic_selecter import photo_cache
    from test_rating_preferences import score
    state, group, paths, _ = archive
    monkeypatch.setattr(server, '_ACCEPT_OPERATIONS', {})
    raw = pair(state, group, paths[0])
    state.selection_config.update(file_check_mode=check_mode, star_mapping=mapping)
    server.JOB.selection_config = dict(state.selection_config)
    group.rating_decisions.clear()
    originals = [winner_original, 4, 0]
    for n, path in enumerate(paths):
        if originals[n] is not None:
            assert ratings.write_rating(path, originals[n])[0] is None
        group.ai_scores[path] = score(n, mapping)
        photo_cache.ensure(path, state.companions.get(path, []), folder=state.folder, file_check_mode=check_mode)
    accepted = post('scores/accept', dict(job_id=state.job_id, operation_id='arena-ai', policy='use_ai'))
    assert accepted.status_code == 200 and not accepted.json['result']['skipped'], accepted.json
    group = state.groups[0]
    assert post('operation/configure', dict(job_id=state.job_id, mode='rate')).status_code == 200
    versions = {ratings.photo_id(p): group.rating_decisions[p]['version'] for p in paths}
    written = post('ratings/write', dict(job_id=state.job_id, operation_id='arena-ai-write', versions=versions))
    assert written.status_code == 200 and len(written.json['written']) == 3, written.json
    undone = post('operation/undo', dict(job_id=state.job_id, operation_id='arena-ai-write'))
    assert undone.status_code == 200 and len(undone.json['restored']) == 3 and not undone.json['failed'], undone.json
    assert [ratings.read_rating(p) for p in paths] == originals
    assert ratings.read_rating(raw) == 0
    prior = copy.deepcopy(group.rating_decisions)
    scores = copy.deepcopy(group.ai_scores)
    assert post('enter_arena', dict(job_id=state.job_id, indexes=[0])).status_code == 200
    client = server.app.test_client()
    for _ in range(2):
        chosen = client.post('/api/choose', json={'loser': 'right'}, headers={'Origin': 'http://localhost'})
        assert chosen.status_code == 200, chosen.json
    saved = server.load_state(state.folder, state.job_id)
    group = state.groups[0]
    assert saved.groups[0].rating_decisions == group.rating_decisions
    assert group.ai_scores == scores
    assert [group.rating_decisions[p]['effective_stars'] for p in paths] == [maximum, 0, 0]
    assert group.rating_decisions[paths[0]]['rating_source'] == 'manual_arena'
    assert all(group.rating_decisions[p]['rating_source'] == 'manual_reject' for p in paths[1:])
    assert all(group.rating_decisions[p]['previous'] == prior[p] for p in paths)
    assert all(group.rating_decisions[p]['original_ratings'] == prior[p]['original_ratings'] for p in paths)
    review = client.get('/api/ai_review').json['groups'][0]
    assert review['winner_stars'] == maximum
    assert all(not image['preserve_original'] for image in review['images'])
    decided = copy.deepcopy(group.rating_decisions)
    assert post('enter_arena', dict(job_id=state.job_id, indexes=[0])).status_code == 409
    group = state.groups[0]
    assert group.rating_decisions == decided  # The same manual decision has no second operation/version.
    noop = client.post('/api/choose', json={'loser': 'left'}, headers={'Origin': 'http://localhost'})
    assert noop.status_code == 200 and noop.json['done'] and group.rating_decisions == decided
    assert [ratings.read_rating(p) for p in paths] == originals
    versions = {ratings.photo_id(p): group.rating_decisions[p]['version'] for p in paths}
    applied = post('ratings/write', dict(job_id=state.job_id, operation_id='arena-manual-write', versions=versions))
    assert applied.status_code == 200 and len(applied.json['written']) == 3 and not applied.json['failed'], applied.json
    assert [ratings.read_rating(p) or 0 for p in paths] == [maximum, 0, 0]
    assert ratings.read_rating(raw) == maximum
    restored = post('operation/undo', dict(job_id=state.job_id, operation_id='arena-manual-write'))
    assert restored.status_code == 200 and len(restored.json['restored']) == 3 and not restored.json['failed'], restored.json
    assert [ratings.read_rating(p) for p in paths] == originals
    assert ratings.read_rating(raw) == 0
    arena_id = group.rating_decisions[paths[0]]['operation_id']
    assert post('operation/undo', dict(job_id=state.job_id, operation_id=arena_id)).json['ok']
    assert group.rating_decisions == prior


@pytest.mark.parametrize('route,payload', [('choose', {'loser': 'right'}), ('kick', {'side': 'right'})])
def test_http_arena_identity_conflict_keeps_prechoice_group_and_decisions(archive, route, payload):
    from dataclasses import asdict
    state, _, paths, _ = archive
    assert post('enter_arena', dict(job_id=state.job_id, indexes=[0])).status_code == 200
    client = server.app.test_client()
    assert client.post('/api/choose', json={'loser': 'right'}, headers={'Origin': 'http://localhost'}).status_code == 200
    group = state.groups[0]
    before = copy.deepcopy(asdict(group))
    Path(paths[0]).write_bytes(Path(paths[0]).read_bytes() + b'external edit')
    changed = Path(paths[0]).read_bytes()
    result = client.post('/api/' + route, json=payload, headers={'Origin': 'http://localhost'})
    assert result.status_code == 409 and result.json['code'] == 'ARENA_DECISION_CONFLICT', result.json
    assert asdict(group) == before and not group.finished
    assert server.load_state(state.folder, state.job_id).groups[0].rating_decisions == before['rating_decisions']
    assert Path(paths[0]).read_bytes() == changed


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_legacy_filename_proof_recomputes_saved_device_without_hash(tmp_path, monkeypatch, mode):
    source, target = tmp_path / 'source.ARW', tmp_path / 'out/source.ARW'
    source.write_bytes(b'generated photo')
    monkeypatch.setattr(file_transfers, 'digest', lambda *_: pytest.fail('whole photo hash'))
    token = file_checks.bind('filename')
    try:
        old_device = source.stat().st_dev + 100
        old_source = file_checks.operation_identity(source, device=old_device)
        file_transfers.transfer(source, target, mode)
        journal, record = file_transfers._read(source, target.parent, mode)
        for key in ('publish_identity', 'temp_identity', 'source_identity'):
            if record.get(key):
                record[key][0] = old_device
        record['hash'] = old_source
        file_transfers._write(journal, record, 0o600)
        assert file_transfers.committed_target(source, target.parent, mode) == target
        legacy = dict(src=str(source), dst=str(target), after_hash=file_checks.operation_identity(target, device=old_device))
        assert ratings.archive_identity_matches(legacy, mode)
        stamp = target.stat()
        replacement = target.with_suffix('.new')
        replacement.write_bytes(target.read_bytes())
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        replacement.replace(target)
        assert not ratings.archive_identity_matches(legacy, mode)
        assert file_transfers.committed_target(source, target.parent, mode) is None
    finally:
        file_checks._MODE.reset(token)


def test_configure_persists_and_rejects_changes_after_archive(archive):
    state, group, paths, data = archive
    configured = post('operation/configure', dict(job_id=state.job_id, mode='rate', check_strategy='restart'))
    assert configured.status_code == 200, configured.json
    assert configured.json['review']['mode'] == 'rate'
    assert server.load_state(state.folder, state.job_id).mode == 'rate'
    assert post('operation/configure', dict(job_id=state.job_id, mode='copy', archive_parent=state.archive_root)).status_code == 200
    assert apply(data).json['status'] == 'completed'
    blocked = post('operation/configure', dict(job_id=state.job_id, mode='move', archive_parent=state.archive_root))
    assert blocked.status_code == 409 and state.mode == 'copy'
    before = copy.deepcopy(group.move_log)
    assert post('operation/configure', dict(job_id=state.job_id, mode='copy', check_strategy='restart')).status_code == 200
    assert len(group.move_log) == len(before)
    assert {entry['dst'] for entry in group.move_log} == {entry['dst'] for entry in before}


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_restart_preserves_companion_ownership_operation_and_undo_receipts(archive, mode):
    state, group, paths, data = archive
    pair(state, group, paths[0])
    state.mode = mode
    assert apply(data).json['status'] == 'completed'
    companions = [entry for entry in group.move_log if entry['kind'] == 'score_companion']
    assert companions
    for entry in companions:
        entry.update(undo_status='pending', undo_target=entry['src'])
    before = {entry['src']: copy.deepcopy(entry) for entry in companions}
    result = post('operation/configure', dict(job_id=state.job_id, mode=mode, check_strategy='restart'))
    assert result.status_code == 200, result.json
    assert {entry['src']: entry for entry in group.move_log if entry['kind'] == 'score_companion'} == before


@pytest.mark.parametrize('mode', ['copy', 'move'])
@pytest.mark.parametrize('exact', [False, True])
def test_cancel_archive_finishes_current_photo_and_new_operation_continues(archive, monkeypatch, mode, exact):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from test_archive_progress_2308 import query
    state, group, paths, data = archive
    state.mode = mode
    original = server._do_transfer
    entered, release = threading.Event(), threading.Event()
    def paused(path, *args):
        if path == paths[0]:
            entered.set()
            assert release.wait(5)
        return original(path, *args)
    monkeypatch.setattr(server, '_do_transfer', paused)
    with ThreadPoolExecutor() as pool:
        running = pool.submit(apply, data)
        try:
            assert entered.wait(5)
            cancelled = server.app.test_client().post('/api/cancel_job', json=data if exact else {'job_id':state.job_id},
                headers={'Origin':'http://localhost'})
            assert cancelled.json['cancel_requested']
            if exact:
                assert cancelled.json['job_id'] == state.job_id
                assert cancelled.json['operation_id'] == data['operation_id']
            assert query(data).json['status'] == 'running'
        finally:
            release.set()
        result = running.result(5).json
    assert result['code'] == 'ARCHIVE_CANCELLED' and result['result']['cancelled']
    assert (result['completed'], result['skipped']) == (1, 2)
    assert not group.applied and all(Path(path).is_file() for path in paths[1:])
    assert apply(data).json == result
    resumed = apply(dict(data, operation_id='continue-after-cancel')).json
    assert resumed['status'] == 'completed'
    assert (resumed['completed'], resumed['skipped']) == (2, 1)
    assert group.applied


@pytest.mark.parametrize('old_status', ['missing', 'other-job', 'completed', 'failed', 'restarted'])
def test_exact_cancel_never_falls_back_to_new_archive_or_job(archive, tmp_path, monkeypatch, old_status):
    from pic_selecter import archive_progress
    state, group, paths, data = archive
    ledger = archive_progress.Operations(root=tmp_path / 'operations')
    if old_status != 'missing':
        old, _ = ledger.begin('other' if old_status == 'other-job' else state.job_id, 'old')
        if old_status in {'completed', 'failed'}:
            ledger.finish(old, {'ok':old_status == 'completed'}, 200 if old_status == 'completed' else 409)
        if old_status == 'restarted':
            ledger = archive_progress.Operations(root=tmp_path / 'operations')
    current, _ = ledger.begin(state.job_id, 'new')
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', ledger)
    job = server.JOBS[state.job_id]
    job.status = 'hashing'
    response = server.app.test_client().post('/api/cancel_job',
        json={'job_id':state.job_id, 'operation_id':'old'}, headers={'Origin':'http://localhost'})
    assert response.status_code == (404 if old_status == 'missing' else 409), response.json
    assert not ledger.cancelled(current) and not job.cancel_requested and job.status == 'hashing'
    assert not any(record.get('cancel_requested') for record in
        archive_progress.Operations(root=tmp_path / 'operations').for_jobs({state.job_id}))


def test_exact_cancel_persists_only_matching_operation_and_checks_header(archive, tmp_path, monkeypatch):
    from pic_selecter import archive_progress
    state, group, paths, data = archive
    ledger = archive_progress.Operations(root=tmp_path / 'operations')
    wanted, _ = ledger.begin(state.job_id, 'wanted')
    other, _ = ledger.begin(state.job_id, 'other')
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', ledger)
    client = server.app.test_client()
    payload = {'job_id':state.job_id, 'operation_id':'wanted'}
    denied = client.post('/api/cancel_job', json=payload,
        headers={'Origin':'http://localhost', 'X-Task-ID':'other'})
    assert denied.status_code == 409 and not ledger.cancelled(wanted)
    for _ in range(2):
        response = client.post('/api/cancel_job', json=payload, headers={'Origin':'http://localhost'})
        assert response.status_code == 200 and response.json['cancel_requested']
    assert ledger.cancelled(wanted) and not ledger.cancelled(other)
    reloaded = archive_progress.Operations(root=tmp_path / 'operations')
    records = {record['operation_id']:record for record in reloaded.for_jobs({state.job_id})}
    assert records['wanted']['cancel_requested'] and not records['other'].get('cancel_requested')


@pytest.mark.parametrize('operation_id', [None, '', [], 'not valid'])
def test_invalid_exact_cancel_does_not_fall_back(archive, operation_id):
    state, group, paths, data = archive
    current, _ = server._ARCHIVE_OPERATIONS.begin(state.job_id, 'new')
    response = server.app.test_client().post('/api/cancel_job',
        json={'job_id':state.job_id, 'operation_id':operation_id}, headers={'Origin':'http://localhost'})
    assert response.status_code == 400 and not server._ARCHIVE_OPERATIONS.cancelled(current)


def test_filename_move_undo_restores_every_group_in_one_request(archive):
    from pic_selecter import photo_cache
    state, group, paths, data = archive
    state.mode = 'move'
    state.selection_config['file_check_mode'] = 'filename'
    state.groups = [server.GroupState(images=[path], ai_scores={path:group.ai_scores[path]},
        finished=True, review_status='confirmed') for path in paths]
    for path in paths:
        photo_cache.ensure(path, [], folder=state.folder, file_check_mode='filename')
    assert len(ratings.accept(state, 'use_ai', [])['accepted']) == len(paths)
    assert apply(data).json['status'] == 'completed'
    result = post('operation/undo', dict(job_id=state.job_id, operation_id=data['operation_id']))
    assert result.status_code == 200 and result.json['ok'] and not result.json['failed'], result.json
    assert len(result.json['restored']) == len(paths)
    assert all(Path(path).is_file() for path in paths)
    assert all(not group.move_log for group in state.groups)
    assert all(record['status'] == 'undone' for group in state.groups for record in group.rating_writes.values())


@pytest.mark.parametrize('legacy', [False, True])
def test_other_task_cannot_adopt_or_delete_existing_copy(archive, legacy, monkeypatch):
    state, group, paths, data = archive
    assert apply(data).json['status'] == 'completed'
    entries = copy.deepcopy(group.move_log)
    originals = {entry['dst']: Path(entry['dst']).read_bytes() for entry in entries}
    if legacy:
        for entry in entries:
            journal, record = file_transfers._read(entry['src'], Path(entry['dst']).parent, 'copy')
            record.pop('owner', None)
            file_transfers._write(journal, record, 0o600)
    stranger = copy.copy(state)
    stranger.groups = copy.deepcopy(state.groups)
    stranger.job_id = 'independent-task'
    stranger.groups[0].move_log = []
    stranger.groups[0].applied = False
    with pytest.raises(file_transfers.OwnershipError):
        server._apply_scored_group(stranger.groups[0], stranger)
    assert not stranger.groups[0].move_log
    checked = archive_recovery.reconcile(stranger, owner_for=lambda s, g: s,
        target_for=lambda s, g, p: Path(next(e['dst'] for e in entries if e['src'] == p)).parent,
        save=server.save_state, report=lambda *_: None)
    assert not checked['ok'] and not stranger.groups[0].move_log
    assert archive_undo.undo(stranger, save=server.save_state, transfer=server._do_transfer,
                             operation_id=data['operation_id'])['restored'] == []
    monkeypatch.setattr(server, 'SESSION', stranger)
    monkeypatch.setattr(server, 'ACTIVE_JOB', stranger.job_id)
    server.SESSIONS[stranger.job_id] = stranger
    server.JOBS[stranger.job_id] = server.JobState(folder=state.folder, job_id=stranger.job_id,
                                                dry_run=False, engine='tycoon', status='done(ai-review)')
    denied = apply(dict(job_id=stranger.job_id, operation_id='stranger-copy'))
    assert denied.status_code == 409, denied.json
    assert all(Path(path).read_bytes() == value for path, value in originals.items())


def test_repeated_rating_write_undo_restores_immediate_previous_stars(archive):
    state, group, paths, data = archive
    state.mode = 'rate'
    group.rating_decisions.clear()
    ratings.accept(state, 'use_ai', [])
    path = paths[0]
    pid = ratings.photo_id(path)
    first = group.rating_decisions[path]['effective_stars']
    assert post('ratings/write', dict(job_id=state.job_id, operation_id='first-write',
        versions={pid:group.rating_decisions[path]['version']})).json['written'] == [pid]
    from test_rating_preferences import score
    group.ai_scores[path] = score(1)
    assert ratings.accept(state, 'use_ai', [], only_ids=[pid])['accepted'] == [pid]
    assert post('ratings/write', dict(job_id=state.job_id, operation_id='second-write',
        versions={pid:group.rating_decisions[path]['version']})).json['written'] == [pid]
    undone = post('operation/undo', dict(job_id=state.job_id, operation_id='second-write'))
    assert undone.status_code == 200 and not undone.json['failed'], undone.json
    assert ratings.read_rating(path) == first


def test_copy_undo_rejects_same_bytes_replacement_inode(archive):
    state, group, paths, data = archive
    assert apply(data).json['status'] == 'completed'
    target = Path(next(e['dst'] for e in group.move_log if e['src'] == paths[0]))
    replacement = target.with_suffix('.replacement')
    replacement.write_bytes(target.read_bytes())
    replacement.replace(target)
    undone = post('archive/undo', dict(job_id=state.job_id))
    assert undone.json['failed'] and target.is_file()


@pytest.mark.parametrize('changed_index,allowed', [(2, True), (0, False), (1, False), (3, False)])
def test_pairing_accepts_only_read_induced_ctime_change(tmp_path, monkeypatch, changed_index, allowed):
    jpeg, raw = tmp_path / 'same.jpg', tmp_path / 'same.ARW'
    jpeg.write_bytes(b'generated jpeg'); raw.write_bytes(b'generated raw')
    real_stamp = rater._resolution_stamp
    changed = []
    def stamp(path):
        result = real_stamp(path)
        if changed and str(path) == str(raw) and result:
            result[changed_index] += 1
        return result
    def preview(*_):
        changed.append(True)
        return True
    monkeypatch.setattr(rater, '_resolution_stamp', stamp)
    monkeypatch.setattr(server.grouper, '_same_photo_preview', preview)
    with rater.acceptance_resolution():
        if allowed:
            assert rater.sidecar_path(jpeg) == jpeg.with_suffix('.xmp')
        else:
            with pytest.raises(ValueError, match='配对期间'):
                rater.sidecar_path(jpeg)
            changed.clear()  # The expected failure is not a committed acceptance.


def test_content_verification_ignores_ctime_only_but_keeps_other_stamps(archive, monkeypatch):
    state, group, paths, data = archive
    path = paths[0]
    group.rating_decisions[path]['file_identities'] = ratings.identities(state, path)
    real = ratings.file_stamps
    def changed(owner, name):
        values = real(owner, name)
        for value in values.values():
            if value:
                value[2] += 100
        return values
    monkeypatch.setattr(ratings, 'file_stamps', changed)
    assert ratings.verified_identities(state, path, group.rating_decisions[path])
    original = Path(path).read_bytes()
    Path(path).write_bytes(b'X' + original[1:])
    with pytest.raises(ValueError):
        ratings.verified_identities(state, path, group.rating_decisions[path])


def test_configure_rejects_running_task_and_rate_restart_checks_files(archive):
    state, group, paths, data = archive
    state.mode = 'rate'
    server.JOBS[state.job_id].worker_active = True
    assert post('operation/configure', dict(job_id=state.job_id, mode='rate')).status_code == 409
    server.JOBS[state.job_id].worker_active = False
    Path(paths[0]).write_bytes(b'changed generated image')
    result = post('operation/configure', dict(job_id=state.job_id, mode='rate', check_strategy='restart'))
    assert result.status_code == 409 and state.mode == 'rate'


def test_latest_archive_undo_keeps_earlier_batch_and_sources(archive):
    state, group, paths, data = archive
    saved = group.rating_decisions.pop(paths[-1])
    assert apply(data).json['status'] == 'completed'
    earlier = {entry['dst']: Path(entry['dst']).read_bytes() for entry in group.move_log}
    group.rating_decisions[paths[-1]] = saved
    second = {**data, 'operation_id': 'second-batch'}
    assert apply(second).json['status'] == 'completed'
    latest = server.app.test_client().get('/api/ai_review').json['last_operation']
    assert latest['kind'] == 'archive' and latest['operation_id'] == 'second-batch'
    result = post('operation/undo', second)
    assert result.status_code == 200 and result.json['restored'] == [paths[-1]], result.json
    assert {dest: Path(dest).read_bytes() for dest in earlier} == earlier
    assert all(Path(path).is_file() for path in paths)
    assert post('operation/undo', second).status_code == 409


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_archive_undo_restart_after_file_action_before_state_save(archive, monkeypatch, mode):
    state, group, paths, data = archive
    state.mode = mode
    pair(state, group, paths[0])
    original_ratings = {path: ratings.read_rating(path) for path in paths}
    assert apply(data).json['status'] == 'completed'
    original = paths[0]
    destination = next(entry['dst'] for entry in group.move_log if entry['src'] == original)
    if mode == 'copy':
        unlink = Path.unlink
        def stop(path, *args, **kwargs):
            result = unlink(path, *args, **kwargs)
            if str(path) == destination:
                raise SystemExit('after owned copy deletion')
            return result
        with monkeypatch.context() as patch:
            patch.setattr(Path, 'unlink', stop)
            with pytest.raises(SystemExit):
                post('archive/undo', dict(job_id=state.job_id))
    else:
        transfer = server._do_transfer
        def stop(src, dst, mode):
            result = transfer(src, dst, mode)
            if src == destination:
                raise SystemExit('after verified move back')
            return result
        with monkeypatch.context() as patch:
            patch.setattr(server, '_do_transfer', stop)
            with pytest.raises(SystemExit):
                post('archive/undo', dict(job_id=state.job_id))
    reloaded = server.load_state(state.folder, state.job_id)
    monkeypatch.setattr(server, 'SESSION', reloaded)
    server.SESSIONS[state.job_id] = reloaded
    result = post('archive/undo', dict(job_id=state.job_id))
    assert result.status_code == 200 and not result.json['failed'], result.json
    assert all(Path(path).is_file() for path in paths)
    assert not reloaded.groups[0].move_log
    if mode == 'move':
        assert {path: ratings.read_rating(path) for path in paths} == original_ratings


def test_copy_undo_retains_backup_when_source_was_changed(archive):
    state, group, paths, data = archive
    assert apply(data).json['status'] == 'completed'
    destination = next(entry['dst'] for entry in group.move_log if entry['src'] == paths[0])
    with Path(paths[0]).open('ab') as stream:
        stream.write(b'changed source')
    result = post('archive/undo', dict(job_id=state.job_id))
    assert result.json['failed'] and Path(destination).is_file()


def test_accept_undo_only_latest_decision_snapshot(archive):
    state, group, paths, data = archive
    group.rating_decisions.clear()
    first = dict(job_id=state.job_id, operation_id='accept-first', policy='use_ai')
    assert post('scores/accept', first).json['status'] == 'completed'
    before = copy.deepcopy(group.rating_decisions)
    group.ai_scores[paths[-1]]['evaluation_id'] = 'new-evaluation'
    second = {**first, 'operation_id': 'accept-second'}
    assert post('scores/accept', second).json['status'] == 'completed'
    assert post('operation/undo', second).json['ok']
    assert group.rating_decisions == before


def test_merged_arena_uses_reloaded_owner_and_undo_updates_owner(project, monkeypatch):
    merged = activate_project()
    child_id = next(iter(merged._part_sessions))
    original = merged._part_sessions[child_id]
    replacement = server.load_state(original.folder, original.job_id)
    group = replacement.groups[0]
    group.ai_picked = False
    group.finished = False
    group.left = group.images[0]
    group.right = None
    group.pending = []
    server.SESSIONS[child_id] = replacement
    merged.current_group = 0
    result = server.app.test_client().post('/api/choose', json=dict(loser='neither'), headers={'Origin': 'http://localhost'})
    assert result.status_code == 200, result.json
    assert group.finished and group.rating_decisions[group.images[0]]['rating_source'] == 'manual_arena'
    assert merged.groups[0] is group and not original.groups[0].finished


@pytest.mark.parametrize('mapping,maximum', [('123', 3), ('345', 5)])
def test_http_merged_arena_existing_ai_routes_maximum_and_undo_to_child(project, monkeypatch, mapping, maximum):
    from PIL import Image
    from pic_selecter import photo_cache
    from test_rating_preferences import score
    monkeypatch.setattr(server, '_ACCEPT_OPERATIONS', {})
    monkeypatch.setattr(photo_cache, 'ROOT', project.parent / 'arena-cache')
    child = server.load_state(str(project), 'part-0')
    group = child.groups[0]
    winner = group.images[0]
    extra = str(project / 'arena-extra.jpg')
    Image.new('RGB', (40, 30), (70, 100, 130)).save(extra)
    group.images.append(extra)
    for jid in ('part-0', 'part-1'):
        state = child if jid == child.job_id else server.load_state(str(project), jid)
        state.selection_config['star_mapping'] = mapping
        for g in state.groups:
            g.ai_scores = {p: score(n, mapping) for n, p in enumerate(g.images)}
        server.save_state(state)
    assert ratings.write_rating(winner, 5)[0] is None
    raw = child.companions[winner][0]
    originals = {p: ratings.read_rating(p) for p in (winner, extra, raw)}
    server.JOBS[child.job_id].input_manifest.append(server._input_record(extra, []))
    merged = activate_project()
    for g in merged.groups:
        for path in g.images:
            photo_cache.ensure(path, merged.companions.get(path, []), folder=merged.folder, file_check_mode='content')
    accepted = post('scores/accept', dict(job_id=merged.job_id, operation_id='merged-arena-ai', policy='use_ai'))
    assert accepted.status_code == 200 and len(accepted.json['result']['accepted']) == 3, accepted.json
    versions = {ratings.photo_id(p): d['version'] for g in merged.groups for p, d in g.rating_decisions.items()}
    written = post('ratings/write', dict(job_id=merged.job_id, operation_id='merged-ai-write', versions=versions))
    assert written.status_code == 200 and len(written.json['written']) == 3 and not written.json['failed'], written.json
    undone = post('operation/undo', dict(job_id=merged.job_id, operation_id='merged-ai-write'))
    assert undone.status_code == 200 and len(undone.json['restored']) == 3 and not undone.json['failed'], undone.json
    assert {p: ratings.read_rating(p) for p in originals} == originals
    other = copy.deepcopy(merged.groups[1].rating_decisions)
    assert post('enter_arena', dict(job_id=merged.job_id, indexes=[0])).status_code == 200
    chosen = server.app.test_client().post('/api/choose', json={'loser': 'right'}, headers={'Origin': 'http://localhost'})
    assert chosen.status_code == 200, chosen.json
    owner = server.SESSIONS[child.job_id]
    group = owner.groups[0]
    assert group.decision_source == 'manual_arena'
    assert group.rating_decisions[winner]['effective_stars'] == maximum
    assert group.rating_decisions[extra]['effective_stars'] == 0
    assert merged.groups[0] is group and merged.groups[1].rating_decisions == other
    assert server.load_state(str(project), child.job_id).groups[0].rating_decisions == group.rating_decisions
    versions = {ratings.photo_id(p): d['version'] for p, d in group.rating_decisions.items()}
    written = post('ratings/write', dict(job_id=merged.job_id, operation_id='merged-arena-write', versions=versions))
    assert written.status_code == 200 and len(written.json['written']) == 2 and not written.json['failed'], written.json
    assert ratings.read_rating(winner) == maximum and ratings.read_rating(raw) == maximum and ratings.read_rating(extra) == 0
    undone = post('operation/undo', dict(job_id=merged.job_id, operation_id='merged-arena-write'))
    assert undone.status_code == 200 and len(undone.json['restored']) == 2 and not undone.json['failed'], undone.json
    assert {p: ratings.read_rating(p) for p in originals} == originals
    assert merged.groups[1].rating_decisions == other


@pytest.mark.parametrize('phase', ['write', 'undo', 'copied-write'])
def test_filename_metadata_atomic_boundary_has_durable_exact_proof(archive, monkeypatch, phase):
    state, group, paths, data = archive
    state.operation_check_mode = 'filename'
    state.operation_identities = {p: file_checks.weak_identity(p) for p in paths}
    original = {p: ratings.read_rating(p) for p in paths}
    versions = {ratings.photo_id(p): group.rating_decisions[p]['version'] for p in paths}
    if phase == 'undo':
        assert ratings.write(state, server.save_state, versions)['written']
    elif phase == 'write':
        state.mode = 'rate'
    replace = os.replace
    boundary_root = state.archive_root if phase == 'copied-write' else state.folder
    def interrupted(src, dst):
        replace(src, dst)
        if str(dst).startswith(boundary_root + '/') and str(dst).endswith('.jpg'):
            raise SystemExit('atomic metadata committed before next state save')
    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', interrupted)
        with pytest.raises(SystemExit):
            if phase == 'copied-write':
                apply(data)
            elif phase == 'write':
                ratings.write(state, server.save_state, versions)
            else:
                ratings.undo(state, server.save_state)
    reloaded = server.load_state(state.folder, state.job_id)
    monkeypatch.setattr(server, 'SESSION', reloaded)
    server.SESSIONS[state.job_id] = reloaded
    if phase == 'copied-write':
        result = post('archive/undo', dict(job_id=state.job_id))
        assert not result.json['failed'], result.json
    else:
        assert not ratings.undo(reloaded, server.save_state)['failed']
    assert {p: ratings.read_rating(p) for p in paths} == original
