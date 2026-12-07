"""Generated files only: later operations can use attributes without changing analysis."""
import copy
from pathlib import Path

import pytest

import app as server
from pic_selecter import archive_progress, archive_recovery, file_checks, file_transfers
from pic_selecter import rating_decisions_v2 as ratings
from test_archive_destination import env, post, local_state
from test_file_check_modes import checks_isolated, state_fixture, versions
from test_merged_tasks import project, activate as activate_project
from test_task_parts import isolated


ENDPOINT = '/api/ai_review/operation_check_mode'


def activate(state, monkeypatch):
    job = server.JOBS[state.job_id]
    job.status = 'done'
    monkeypatch.setattr(server, 'SESSION', state)
    monkeypatch.setattr(server, 'JOB', job)
    monkeypatch.setattr(server, 'ACTIVE_JOB', state.job_id)
    return job


def forbidden(*args, **kwargs):
    pytest.fail('filename operations must not read a whole photo for content identity')


def switch(state, policy='filename', **extra):
    return post(ENDPOINT, dict(job_id=state.job_id, operation_check_mode=policy, **extra))


@pytest.mark.parametrize('when', ['before_accept', 'after_accept'])
def test_content_operation_can_verify_valid_filename_decision_and_write(env, monkeypatch, when):
    state, group, path, _ = state_fixture(env, 'filename', pair=True)
    activate(state, monkeypatch)
    if when == 'before_accept':
        group.rating_decisions.clear()
    assert switch(state, 'content').status_code == 200
    if when == 'before_accept':
        assert ratings.accept(state, 'use_ai', [])['accepted']
    decision = group.rating_decisions[path]
    assert decision['weak_identity'] and not decision['file_identities']
    proof = ratings.verified_identities(state, path, decision)
    assert all(len(proof[p]) == 64 for p in [path, *state.companions[path]])
    assert ratings.write(state, server.save_state, versions(group))['written']
    assert ratings.undo(state, server.save_state)['restored']
    assert file_checks.saved(state) == 'filename'


def test_content_operation_does_not_adopt_changed_filename_decision(env, monkeypatch):
    state, group, path, _ = state_fixture(env, 'filename')
    activate(state, monkeypatch)
    assert switch(state, 'content').status_code == 200
    with Path(path).open('ab') as out:
        out.write(b'external change')
    monkeypatch.setattr(ratings, 'identities', forbidden)
    with pytest.raises(ValueError, match='发生变化'):
        ratings.verified_identities(state, path, group.rating_decisions[path])


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_old_content_task_write_archive_undo_without_hash(env, monkeypatch, mode):
    state, group, path, _ = state_fixture(env, 'content', pair=True)
    state.mode = mode
    activate(state, monkeypatch)
    original_decision = copy.deepcopy(group.rating_decisions[path])
    monkeypatch.setattr(ratings, 'identity', forbidden)
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    response = switch(state)
    assert response.status_code == 200, response.json
    assert response.json['file_check_mode'] == 'content'
    assert response.json['operation_check_mode'] == 'filename'
    assert server.app.test_client().get('/api/ai_review').json['operation_check_mode'] == 'filename'
    assert group.rating_decisions[path] == original_decision
    write = ratings.write(state, server.save_state, versions(group))
    assert write['written'] and not write['failed'], write
    assert not group.rating_writes[path]['backups']
    result = server._apply_scored_group(group, state)
    assert not result['failed'] and result['archived'], result
    assert Path(group.move_log[0]['dst']).with_suffix('.ARW').is_file()
    assert any(entry['dst'].endswith('.xmp') for entry in group.move_log)
    undo = server.reopen_group(group, state.folder, mode, state)
    assert not undo['failed'], undo
    assert Path(path).is_file()


def test_filename_rating_undo_keeps_analysis_and_checks_external_change(env, monkeypatch):
    state, group, path, _ = state_fixture(env, 'content', pair=True)
    activate(state, monkeypatch)
    switch(state)
    before = copy.deepcopy(group.rating_decisions[path])
    monkeypatch.setattr(ratings, 'identity', forbidden)
    assert ratings.write(state, server.save_state, versions(group))['written']
    assert ratings.undo(state, server.save_state)['restored']
    assert group.rating_decisions[path]['file_identities'] == before['file_identities']
    assert ratings.write(state, server.save_state, versions(group))['written']
    Path(path).touch()
    result = ratings.undo(state, server.save_state)
    assert result['failed'] and not result['restored']


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_filename_transfer_partial_restart_collision_and_changed_source(tmp_path, monkeypatch, mode):
    source, target = tmp_path / 'a.ARW', tmp_path / 'out/a.ARW'
    source.write_bytes(b'generated raw' * 100)
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    token = file_checks.bind('filename')
    copying = file_transfers.shutil.copyfileobj
    monkeypatch.setattr(file_transfers, '_same_volume', lambda *a: False)
    try:
        def interrupted(src, dst, *args):
            dst.write(b'partial')
            raise SystemExit('simulated interruption')
        monkeypatch.setattr(file_transfers.shutil, 'copyfileobj', interrupted)
        with pytest.raises(SystemExit):
            file_transfers.transfer(source, target, mode)
        monkeypatch.setattr(file_transfers.shutil, 'copyfileobj', copying)
        file_transfers.transfer(source, target, mode)
        assert target.read_bytes() == b'generated raw' * 100
        assert source.exists() == (mode == 'copy')
        proof = file_transfers.inspect(source, target.parent, mode)
        assert proof['status'] == 'committed'
        target.touch()
        with pytest.raises((ValueError, FileExistsError)):
            file_transfers.transfer(source, target, mode)
        assert target.exists()
        other = tmp_path / 'other.ARW'; other.write_bytes(b'generated raw' * 100)
        with pytest.raises(FileExistsError):
            file_transfers.transfer(other, target, mode)
        assert other.exists()
    finally:
        file_checks._MODE.reset(token)


@pytest.mark.parametrize('logged', [False, True])
def test_legacy_receipt_requires_logged_ownership_before_attribute_reconcile(env, monkeypatch, logged):
    state, group, path, _ = state_fixture(env, 'content')
    state.mode = 'move'
    activate(state, monkeypatch)
    target_dir = Path(state.archive_root) / '3星'
    target = target_dir / Path(path).name
    file_transfers.transfer(path, target, 'move')
    if logged:
        group.move_log.append(dict(src=path, dst=str(target), kind='score', after_hash=ratings.identity(target)))
    monkeypatch.setattr(ratings, 'identity', forbidden)
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    assert switch(state).status_code == 200
    result = archive_recovery.reconcile(state, owner_for=server._group_owner,
        target_for=lambda *a: target_dir, save=server.save_state, report=lambda *a: None)
    if not logged:
        assert result['recovery_required'] and result['failed']
        assert not group.move_log and target.is_file() and not Path(path).exists()
        return
    assert result.get('recovered') and not result['failed'], result
    assert group.move_log[0]['after_hash'].startswith('filename:')
    target_dir.joinpath(Path(path).name).touch()
    result = archive_recovery.reconcile(state, owner_for=server._group_owner,
        target_for=lambda *a: target_dir, save=server.save_state, report=lambda *a: None)
    assert result['recovery_required'] and result['failed']


def test_hash_only_old_log_is_never_upgraded_by_name(env, monkeypatch):
    state, group, path, _ = state_fixture(env, 'content')
    activate(state, monkeypatch)
    target = Path(state.archive_root) / 'one.jpg'
    target.write_bytes(Path(path).read_bytes())
    group.move_log.append(dict(src=path, dst=str(target), kind='score', after_hash=ratings.identity(target)))
    group.applied = True
    assert switch(state).status_code == 200
    monkeypatch.setattr(ratings, 'identity', forbidden)
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    result = archive_recovery.reconcile(state, owner_for=server._group_owner,
        target_for=lambda *a: target.parent, save=server.save_state, report=lambda *a: None)
    assert result['recovery_required'] and result['failed']
    assert target.exists() and Path(path).exists()
    assert server.reopen_group(group, state.folder, 'copy', state)['failed']
    assert target.exists()


def test_policy_persists_and_guard_reads_restart_receipts(env, tmp_path, monkeypatch):
    state, group, path, _ = state_fixture(env, 'content')
    job = activate(state, monkeypatch)
    ledger = archive_progress.Operations(root=tmp_path / 'receipts')
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', ledger)
    record, _ = ledger.begin(state.job_id, 'interrupted-operation')
    assert switch(state).json['code'] == 'OPERATION_CHECK_BUSY'
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', archive_progress.Operations(root=tmp_path / 'receipts'))
    response = switch(state, operation_id='interrupted-operation')
    assert response.status_code == 200 and response.json['requires_recovery'], response.json
    restored = server.load_state(state.folder, state.job_id)
    assert restored.operation_check_mode == 'filename' and restored.file_check_mode == 'content'
    assert restored.operation_identities == state.operation_identities
    assert server._job_to_registry(job)['operation_check_mode'] == 'filename'
    monkeypatch.delenv('PIC_SELECTER_NO_REGISTRY', raising=False)
    server.save_jobs_registry(force=True, strict=True)
    server.JOBS.clear()
    server.load_jobs_registry()
    job = server.JOBS[state.job_id]
    assert job.operation_check_mode == 'filename' and job.file_check_mode == 'content'
    job.status = 'grouping'
    assert switch(state, 'content').json['code'] == 'OPERATION_CHECK_BUSY'


def test_content_mode_keeps_full_verification(env, monkeypatch):
    state, group, path, _ = state_fixture(env, 'content')
    calls = []
    original = ratings.identity
    monkeypatch.setattr(ratings, 'identity', lambda p: (calls.append(str(p)), original(p))[1])
    assert ratings.write(state, server.save_state, versions(group))['written']
    assert path in calls


@pytest.mark.parametrize('failure', ['state', 'registry'])
def test_policy_save_failure_restores_all_durable_views(env, monkeypatch, failure):
    state, group, path, _ = state_fixture(env, 'content')
    job = activate(state, monkeypatch)
    server.save_state(state)
    server._save_session_memory(state)
    def broken(*a, **kw):
        raise OSError('simulated save failure')
    monkeypatch.setattr(server, 'save_state' if failure == 'state' else 'save_jobs_registry', broken)
    response = switch(state)
    assert response.status_code == 409, response.json
    assert state.operation_check_mode == job.operation_check_mode == ''
    restored = server.load_state(state.folder, state.job_id)
    memory, _ = server._load_session_memory(job)
    assert restored.operation_check_mode == memory.operation_check_mode == ''
    assert not restored.operation_identities


def test_merged_operation_policy_persists_to_children_and_survives_reopen(project, monkeypatch):
    state = activate_project()
    response = switch(state)
    assert response.status_code == 200 and response.json['applied_to_parts'] == 2, response.json
    for jid, child in state._part_sessions.items():
        restored = server.load_state(child.folder, jid)
        assert restored.operation_check_mode == 'filename' and restored.file_check_mode == 'content'
        assert restored.operation_identities
        assert server.JOBS[jid].operation_check_mode == 'filename'
    _, reopened = server._merged_result_job('p')
    assert set(reopened.operation_identities) == {p for group in reopened.groups for p in group.images}
    monkeypatch.setattr(ratings, 'identity', forbidden)
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    ratings.accept(state, 'use_ai', [])
    result = ratings.write(state, server.save_state, {ratings.photo_id(p): d['version']
        for group in state.groups for p, d in group.rating_decisions.items()})
    assert len(result['written']) == 2 and not result['failed'], result


def test_filename_source_change_after_partial_keeps_source_and_partial(tmp_path, monkeypatch):
    source, target = tmp_path / 'a.jpg', tmp_path / 'out/a.jpg'
    source.write_bytes(b'original fixture')
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    token = file_checks.bind('filename')
    try:
        def interrupted(src, dst, *a):
            dst.write(b'partial')
            raise SystemExit('interrupted')
        monkeypatch.setattr(file_transfers.shutil, 'copyfileobj', interrupted)
        with pytest.raises(SystemExit):
            file_transfers.transfer(source, target, 'copy')
        source.write_bytes(b'changed generated source')
        with pytest.raises(ValueError):
            file_transfers.transfer(source, target, 'copy')
        assert source.read_bytes() == b'changed generated source' and not target.exists()
        assert list(target.parent.glob('*.part'))
    finally:
        file_checks._MODE.reset(token)


def test_switch_batches_directory_inventory_once(env, monkeypatch):
    state, group, path, _ = state_fixture(env, 'content')
    activate(state, monkeypatch)
    raw = Path(path).with_suffix('.ARW'); raw.write_bytes(b'generated companion')
    group.images.append(str(raw))
    calls = []
    original = Path.iterdir
    def counting(directory):
        if directory == Path(state.folder):
            calls.append(directory)
        return original(directory)
    monkeypatch.setattr(Path, 'iterdir', counting)
    response = switch(state)
    assert response.status_code == 200 and len(calls) == 1, (response.json, calls)


def test_native_filename_write_and_undo_do_not_call_content_identity(env, monkeypatch):
    state, group, path, _ = state_fixture(env, 'filename', pair=True)
    monkeypatch.setattr(ratings, 'identity', forbidden)
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    assert ratings.write(state, server.save_state, versions(group))['written']
    assert ratings.undo(state, server.save_state)['restored']


def test_filename_smb_exclusive_fallback_keeps_copy_receipt(tmp_path, monkeypatch):
    source, target = tmp_path / 'a.ARW', tmp_path / 'out/a.ARW'
    source.write_bytes(b'generated raw data')
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    def unsupported(*a):
        import errno
        raise OSError(errno.ENOTSUP, 'generated SMB fallback')
    monkeypatch.setattr(file_transfers, '_exclusive_commit', unsupported)
    token = file_checks.bind('filename')
    try:
        file_transfers.transfer(source, target, 'move')
        assert not source.exists() and target.read_bytes() == b'generated raw data'
        assert file_transfers.inspect(source, target.parent, 'move')['status'] == 'committed'
    finally:
        file_checks._MODE.reset(token)


def test_repeated_filename_setting_does_not_rebaseline_external_changes(env, monkeypatch):
    state, group, path, _ = state_fixture(env, 'content')
    activate(state, monkeypatch)
    assert switch(state).status_code == 200
    baseline = copy.deepcopy(state.operation_identities[path])
    Path(path).touch()
    assert switch(state).status_code == 200
    assert state.operation_identities[path] == baseline
    result = ratings.write(state, server.save_state, versions(group))
    assert result['failed'] and not result['written']


@pytest.mark.parametrize('engine', ['fast', 'expert'])
def test_basic_and_expert_archive_undo_use_later_policy(env, monkeypatch, engine):
    state, group, path = local_state(env, 'copy', engine)
    server.JOBS[state.job_id] = server.JobState(folder=state.folder, dry_run=False, job_id=state.job_id)
    activate(state, monkeypatch)
    monkeypatch.setattr(ratings, 'identity', forbidden)
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    assert switch(state).status_code == 200
    result = server.apply_group(group, state.folder, False, state.mode, state)
    assert not result['failed'] and group.applied, result
    result = server.reopen_group(group, state.folder, state.mode, state)
    assert not result['failed'] and Path(path).is_file(), result


@pytest.mark.parametrize('policy', ['filename', 'content'])
def test_same_size_transfer_corruption_is_explicit_filename_limit(tmp_path, monkeypatch, policy):
    source, target = tmp_path / 'a.ARW', tmp_path / 'out/a.ARW'
    source.write_bytes(b'generated original')
    def same_size_corruption(src, dst, *a):
        original = src.read()
        dst.write(b'x' * len(original))
    monkeypatch.setattr(file_transfers.shutil, 'copyfileobj', same_size_corruption)
    token = file_checks.bind(policy)
    try:
        if policy == 'filename':
            monkeypatch.setattr(file_transfers, 'digest', forbidden)
            file_transfers.transfer(source, target, 'copy')
            assert target.read_bytes() == b'x' * len(b'generated original')
        else:
            with pytest.raises(ValueError):
                file_transfers.transfer(source, target, 'copy')
            assert not target.exists()
        assert source.read_bytes() == b'generated original'
    finally:
        file_checks._MODE.reset(token)


@pytest.mark.parametrize('policy,changed_identity', [('filename', False), ('content', False), ('filename', True)])
def test_filename_pair_inventory_tolerates_unrelated_directory_mtime_only(tmp_path, monkeypatch, policy, changed_identity):
    import os
    from pic_selecter import rater
    raw = tmp_path / 'photo.ARW'; raw.write_bytes(b'generated raw')
    original = rater._resolution_candidates
    original_stamp = rater._resolution_stamp
    scanned = []
    def changed(directory):
        result = original(directory)
        (directory / 'unrelated.jpg').write_bytes(b'generated unrelated entry')
        stamp = directory.stat()
        os.utime(directory, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1000000))
        scanned.append(True)
        return result
    def identity_stamp(path):
        result = original_stamp(path)
        if changed_identity and scanned and Path(path) == tmp_path:
            result[3] += 1
        return result
    monkeypatch.setattr(rater, '_resolution_candidates', changed)
    monkeypatch.setattr(rater, '_resolution_stamp', identity_stamp)
    token = file_checks.bind(policy)
    try:
        if policy == 'content' or changed_identity:
            with pytest.raises(ValueError, match='目录'):
                with rater.acceptance_resolution():
                    rater.sidecar_path(raw)
        else:
            with rater.acceptance_resolution():
                assert rater.sidecar_path(raw) == raw.with_suffix('.xmp')
        assert len(scanned) == 1 and raw.read_bytes() == b'generated raw'
    finally:
        file_checks._MODE.reset(token)


@pytest.mark.parametrize('policy', ['filename', 'content'])
def test_single_photo_resolution_error_does_not_abort_filename_batch(env, monkeypatch, policy):
    from test_file_check_modes import picture
    from test_rating_preferences import score
    state, group, path, _ = state_fixture(env, 'content')
    other = picture(Path(state.folder) / 'second.jpg')
    group.images.append(other)
    group.ai_scores[other] = score(2)
    ratings.accept(state, 'use_ai', [])
    activate(state, monkeypatch)
    if policy == 'filename':
        assert switch(state).status_code == 200
        monkeypatch.setattr(ratings, 'identity', forbidden)
        monkeypatch.setattr(file_transfers, 'digest', forbidden)
    original = server.sidecar_path
    def failed_photo(source, **kw):
        if str(source) == path:
            raise ValueError('simulated one-photo sidecar conflict')
        return original(source, **kw)
    monkeypatch.setattr(server, 'sidecar_path', failed_photo)
    outcomes = []
    if policy == 'content':
        with pytest.raises(ValueError, match='one-photo'):
            server._apply_scored_group(group, state)
    else:
        result = server._apply_scored_group(group, state, lambda p, status: outcomes.append((p, status)))
        assert any(f['path'] == path for f in result['failed']), result
        assert [item['from'] for item in result['archived']] == [other], result
        assert (path, 'failed') in outcomes and (other, 'completed') in outcomes
        assert Path(path).is_file() and not group.applied


def test_filename_batch_retains_task_wide_disk_full_abort(env, monkeypatch):
    import errno
    state, group, path, _ = state_fixture(env, 'content')
    activate(state, monkeypatch)
    assert switch(state).status_code == 200
    def full(*a, **kw):
        raise OSError(errno.ENOSPC, 'simulated disk full')
    monkeypatch.setattr(server, 'sidecar_path', full)
    with pytest.raises(OSError) as failure:
        server._apply_scored_group(group, state)
    assert failure.value.errno == errno.ENOSPC
    assert Path(path).is_file() and not group.move_log


@pytest.mark.parametrize('same_volume', [True, False])
def test_filename_partial_move_resume_undo_restores_every_original_star(env, monkeypatch, same_volume):
    from pic_selecter import selection
    from test_file_check_modes import picture
    from test_rating_preferences import score
    state, group, path, _ = state_fixture(env, 'content', pair=True)
    for n in range(2):
        other = picture(Path(state.folder) / f'other-{n}.jpg')
        raw = Path(other).with_suffix('.ARW'); raw.write_bytes(b'generated raw companion')
        group.images.append(other)
        group.ai_scores[other] = score(n)
        state.companions[other] = [str(raw)]
    originals = {p: list(state.companions[p]) for p in group.images}
    ratings.accept(state, 'use_ai', [])
    state.mode = 'move'; state.pipeline_version = selection.VERSION
    state.selection_config['archive_layout'] = 'levels_0123'
    activate(state, monkeypatch)
    assert switch(state).status_code == 200
    monkeypatch.setattr(ratings, 'identity', forbidden)
    monkeypatch.setattr(file_transfers, 'digest', forbidden)
    monkeypatch.setattr(file_transfers, '_same_volume', lambda *a: same_volume)
    real = server._do_transfer
    with monkeypatch.context() as patch:
        patch.setattr(server, '_do_transfer', lambda src, *a: (False, 'injected raw failure') if src.endswith('.ARW') else real(src, *a))
        failed = server._apply_scored_group(group, state)
        assert failed['failed'] and not group.applied
    resumed = server._apply_scored_group(group, state)
    assert not resumed['failed'] and group.applied, resumed
    undone = post('/api/ai_review/archive/undo', dict(job_id=state.job_id))
    assert undone.status_code == 200 and not undone.json['failed'], undone.json
    assert len(undone.json['ratings_restored']) == 3
    for primary, companions in originals.items():
        assert state.companions[primary] == companions
        assert group.rating_writes[primary]['status'] == 'undone'
        for target in [primary, *companions]:
            assert Path(target).is_file() and ratings.read_rating(target) is None


def test_historic_hash_only_rating_receipt_remains_safe_conflict(env, monkeypatch):
    state, group, path, _ = state_fixture(env, 'content', pair=True)
    activate(state, monkeypatch)
    assert ratings.write(state, server.save_state, versions(group))['written']
    record = group.rating_writes[path]
    record.pop('weak_identity_before'); record.pop('weak_identity_after')
    for item in record['rating_fields']:
        item.pop('operation_before'); item.pop('operation_after')
    assert switch(state).status_code == 200
    monkeypatch.setattr(ratings, 'identity', forbidden)
    result = ratings.undo(state, server.save_state)
    assert result['failed'] and not result['restored'] and Path(path).is_file()
