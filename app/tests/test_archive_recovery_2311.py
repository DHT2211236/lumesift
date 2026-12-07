"""Generated photos only: durable receipts, restart recovery and SMB fault injection."""
import errno
import json
from pathlib import Path

import pytest

import app as server
from pic_selecter import archive_progress, file_transfers
from pic_selecter import rating_decisions_v2 as ratings
from test_archive_progress_2308 import archive, pair, post, query


RECOVER = '/api/ai_review/apply/recover'


def recover(data):
    return server.app.test_client().post(RECOVER, json=data, headers={'Origin': 'http://localhost'})


def test_terminal_receipt_survives_restart_and_replays_without_file_work(archive, tmp_path, monkeypatch):
    state, group, paths, data = archive
    root = tmp_path / 'receipts'
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', archive_progress.Operations(root=root))
    final = post(data)
    assert final.status_code == 200 and final.json['status'] == 'completed'
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', archive_progress.Operations(root=root))
    def forbidden(*a, **kw):
        pytest.fail('replay must not transfer or write ratings')
    monkeypatch.setattr(server, '_do_transfer', forbidden)
    monkeypatch.setattr(ratings, 'write', forbidden)
    assert query(data).json == final.json == post(data).json
    assert recover(data).json == final.json


def test_running_receipt_after_restart_requires_read_only_recovery(archive, tmp_path, monkeypatch):
    state, group, paths, data = archive
    root = tmp_path / 'receipts'
    ledger = archive_progress.Operations(root=root)
    record, _ = ledger.begin(state.job_id, data['operation_id'])
    ledger.prepare(record, paths)
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', archive_progress.Operations(root=root))
    interrupted = query(data).json
    assert interrupted['code'] == 'ARCHIVE_INTERRUPTED' and interrupted['recovery_required']
    assert post(data).status_code == 409
    result = recover(data)
    assert result.status_code == 200 and result.json['result']['recovered']
    assert not result.json['recovery_required']
    assert result.json['skipped'] == 3 and result.json['completed'] == 0


def test_missing_old_receipt_can_unlock_without_rewriting_stars_or_moving(archive, tmp_path, monkeypatch):
    state, group, paths, data = archive
    state.mode = 'move'
    versions = {ratings.photo_id(p): group.rating_decisions[p]['version'] for p in paths}
    assert not ratings.write(state, server.save_state, versions)['failed']
    before = {p: Path(p).read_bytes() for p in paths}
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', archive_progress.Operations(root=tmp_path / 'receipts'))
    def forbidden(*a, **kw):
        pytest.fail('recovery changed photos')
    monkeypatch.setattr(server, '_do_transfer', forbidden)
    monkeypatch.setattr(ratings, 'write', forbidden)
    monkeypatch.setattr(ratings, 'undo', forbidden)
    assert query(data).status_code == 404
    final = recover(data)
    assert final.status_code == 200 and final.json['status'] == 'completed', final.json
    assert final.json['result']['pending_paths'] == paths
    assert recover(data).json == query(data).json == final.json
    assert not group.move_log and {p: Path(p).read_bytes() for p in paths} == before


@pytest.mark.parametrize('fault', ['collision', 'offline', 'missing'])
def test_unprovable_files_keep_recovery_required_and_do_not_touch_sources(archive, monkeypatch, fault):
    state, group, paths, data = archive
    source = Path(paths[0]); original = source.read_bytes()
    if fault == 'collision':
        target = Path(state.archive_root) / '3星' / source.name
        target.parent.mkdir(); target.write_bytes(b'external photo')
    elif fault == 'offline':
        state.archive_root += '-offline'
    else:
        source.unlink()  # Generated fixture only.
    final = recover(data)
    assert final.status_code == 200 and final.json['recovery_required'], final.json
    assert final.json['result']['failed'] and final.json['status'] == 'failed'
    assert not group.move_log
    if fault != 'missing':
        assert source.read_bytes() == original
    if fault == 'collision':
        assert target.read_bytes() == b'external photo'
        target.rename(target.with_suffix('.external'))
        # Explicit second check can recover after the conflict is resolved.
        assert not recover(data).json['recovery_required']


def test_recovery_rebuilds_main_commit_then_only_resumes_missing_pair(archive, monkeypatch):
    state, group, paths, data = archive
    raw = pair(state, group, paths[0]); state.mode = 'move'
    versions = {ratings.photo_id(p): group.rating_decisions[p]['version'] for p in paths}
    ratings.write(state, server.save_state, versions)
    target = Path(state.archive_root) / '3星' / Path(paths[0]).name
    @file_transfers.for_state
    def commit(owner):
        file_transfers.transfer(paths[0], target, 'move')
    commit(state)
    assert not group.move_log
    checked = recover(data)
    assert checked.json['result'].get('recovered'), checked.json
    entry = next(e for e in group.move_log if e.get('src') == paths[0])
    assert entry['companion_failed'] and ratings.archive_status(state, group, paths[0]) == 'partial'
    resumed = post({**data, 'operation_id': 'resume-pair'})
    assert resumed.json['status'] == 'completed', resumed.json
    assert target.with_suffix('.ARW').is_file() and not Path(raw).exists()
    assert ratings.archive_status(state, group, paths[0]) == 'completed'


def test_unrequested_member_does_not_hide_successful_photo_or_receive_zero_star(archive):
    state, group, paths, data = archive
    group.ai_scores.pop(paths[-1]); group.rating_decisions.pop(paths[-1])
    group.ai_unscored_paths.append(paths[-1])
    result = post(data)
    assert result.json['status'] == 'completed' and group.applied
    view = server.app.test_client().get('/api/ai_review').json
    photos = {p['path']: p for p in view['photo_items']}
    assert photos[paths[0]]['applied'] and photos[paths[1]]['applied']
    assert not photos[paths[-1]]['applied'] and photos[paths[-1]]['score_status'] == 'not_requested'
    assert paths[-1] not in group.rating_decisions and Path(paths[-1]).is_file()


def test_partial_pair_does_not_make_other_successes_pending(archive, monkeypatch):
    state, group, paths, data = archive
    raw = pair(state, group, paths[0])
    transfer = server._do_transfer
    monkeypatch.setattr(server, '_do_transfer', lambda src, *a: (False, 'pair failed') if src == raw else transfer(src, *a))
    assert post(data).json['status'] == 'failed'
    view = server.app.test_client().get('/api/ai_review').json
    photos = {p['path']: p for p in view['photo_items']}
    assert photos[paths[0]]['archive_status'] == 'partial' and not photos[paths[0]]['applied']
    assert photos[paths[1]]['applied'] and photos[paths[2]]['applied'] and not group.applied


def unsupported(*args):
    raise OSError(errno.ENOTSUP, 'mock SMB rejects exclusive rename')


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_smb_unsupported_rename_uses_verified_exclusive_copy(tmp_path, monkeypatch, mode):
    source, target = tmp_path / '源.HIF', tmp_path / 'out/照片.HIF'
    content = b'photo content' * 10000
    source.write_bytes(content)
    monkeypatch.setattr(file_transfers, '_exclusive_commit', unsupported)
    file_transfers.transfer(source, target, mode)
    assert target.read_bytes() == content and source.exists() == (mode == 'copy')
    file_transfers.transfer(source, target, mode)
    assert not list(target.parent.glob('*.part'))
    record = json.loads(next(file_transfers.ROOT.glob('*.json')).read_text())
    assert record['stage'] == 'done' and record['publish_identity']
    target.write_bytes(b'user edited archive')
    with pytest.raises(ValueError):
        file_transfers.transfer(source, target, mode)
    assert target.read_bytes() == b'user edited archive'


@pytest.mark.parametrize('boundary', ['partial', 'committed'])
def test_smb_publication_interruption_recovers_without_duplicate_or_source_loss(tmp_path, monkeypatch, boundary):
    source, target = tmp_path / 'a.jpg', tmp_path / 'out/a.jpg'
    source.write_bytes(b'original' * 10000)
    monkeypatch.setattr(file_transfers, '_exclusive_commit', unsupported)
    copying, writing = file_transfers.shutil.copyfileobj, file_transfers._write
    with monkeypatch.context() as patch:
        def interrupted_copy(src, dst, *args):
            if boundary == 'partial' and Path(dst.name) == target:
                dst.write(b'partial'); raise SystemExit('power loss during SMB publication')
            return copying(src, dst, *args)
        def interrupted_write(path, record, mode):
            if boundary == 'committed' and record['stage'] == 'committed':
                raise SystemExit('power loss before source deletion')
            return writing(path, record, mode)
        patch.setattr(file_transfers.shutil, 'copyfileobj', interrupted_copy)
        patch.setattr(file_transfers, '_write', interrupted_write)
        with pytest.raises(SystemExit):
            file_transfers.transfer(source, target, 'move')
    assert source.is_file()
    file_transfers.transfer(source, target, 'move')
    assert target.read_bytes() == b'original' * 10000 and not source.exists()
    assert not list(target.parent.glob('*.part'))


def test_smb_late_collision_and_permission_failure_keep_structured_error(tmp_path, monkeypatch):
    source, target = tmp_path / 'a.jpg', tmp_path / 'out/a.jpg'
    source.write_bytes(b'original')
    def collide(src, dst):
        if src != source:
            dst.write_bytes(b'foreign')
        unsupported()
    monkeypatch.setattr(file_transfers, '_exclusive_commit', collide)
    with pytest.raises(FileExistsError):
        file_transfers.transfer(source, target, 'move')
    assert source.read_bytes() == b'original' and target.read_bytes() == b'foreign'
    record = json.loads(next(file_transfers.ROOT.glob('*.json')).read_text())
    assert record['last_error']['errno'] == errno.EEXIST


def test_receipt_intent_save_failure_prevents_any_archive_work(archive, monkeypatch):
    state, group, paths, data = archive
    ledger = archive_progress.Operations(root=Path(state.archive_root) / 'receipts')
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', ledger)
    def fail(*a, **kw):
        raise OSError(errno.ENOSPC, 'mock full receipt disk')
    monkeypatch.setattr(ledger, '_persist', fail)
    response = post(data)
    assert response.status_code == 500 and not group.move_log and all(Path(p).is_file() for p in paths)


def test_move_undo_reports_restored_stars_even_when_nothing_was_moved(archive):
    state, group, paths, data = archive; state.mode = 'move'
    versions = {ratings.photo_id(p): group.rating_decisions[p]['version'] for p in paths}
    ratings.write(state, server.save_state, versions)
    result = server.app.test_client().post('/api/ai_review/archive/undo', json={'job_id': state.job_id},
                                         headers={'Origin': 'http://localhost'})
    assert result.status_code == 200 and len(result.json['ratings_restored']) == 3
    assert not result.json['restored'] and not result.json['failed']


def test_recovery_save_failure_is_terminal_but_keeps_protection(archive, monkeypatch):
    state, group, paths, data = archive
    def fail(*a, **kw):
        raise OSError(errno.ENOSPC, 'mock full task disk')
    monkeypatch.setattr(server, 'save_state', fail)
    result = recover(data)
    assert result.status_code == 409 and result.json['recovery_required']
    status = query(data).json
    assert status['status'] == 'failed' and status['recovery_required']
    assert all(Path(p).is_file() for p in paths) and not group.move_log


def test_corrupt_receipt_does_not_become_a_new_archive_operation(archive, tmp_path, monkeypatch):
    state, group, paths, data = archive
    ledger = archive_progress.Operations(root=tmp_path / 'receipts')
    ledger.begin(state.job_id, data['operation_id'])
    ledger._path(data['operation_id']).write_text('{invalid')
    monkeypatch.setattr(server, '_ARCHIVE_OPERATIONS', archive_progress.Operations(root=ledger.root))
    assert query(data).status_code == 409
    assert post(data).status_code == 409
    assert not group.move_log
