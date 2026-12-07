"""Isolated generated files only: defaults, filename edges and durable fault recovery."""
import errno
import os
from pathlib import Path

import pytest

import app as server
from pic_selecter import file_checks, file_transfers as transfers, selection
from test_archive_destination import env, post


@pytest.mark.parametrize('engine', ['fast', 'expert', 'tycoon'])
@pytest.mark.parametrize('policy', [None, 'filename', 'content'])
def test_new_configuration_default_and_legacy_state_remain_distinct(engine, policy):
    config = {} if policy is None else {'file_check_mode':policy}
    assert selection.normalize(config, engine)['file_check_mode'] == (policy or 'filename')
    assert file_checks.saved(config) == (policy or 'content')
    legacy = server.SessionState(folder='/unused-generated-folder', dry_run=True, selection_config={})
    assert legacy.file_check_mode == 'content'
    assert file_checks.operation(legacy) == 'content'
    assert server._saved_selection_config({})['file_check_mode'] == 'content'


@pytest.mark.parametrize('policy', [None, 'filename', 'content'])
def test_plan_api_materializes_new_default_and_preserves_explicit_choice(env, policy):
    folder, _ = env
    (folder/'one.JPG').write_bytes(b'generated fixture')
    request = dict(folder=str(folder), part_size=100, file_types=['jpg'])
    if policy is not None:
        request['selection_config'] = {'file_check_mode':policy}
    response = post('/api/task_parts/plan', request)
    assert response.status_code == 200, response.json
    assert response.json['file_check_mode'] == (policy or 'filename')
    plan = server._validated_part_plan(dict(request, part_plan_id=response.json['plan_id']),
                                     str(folder), ['jpg'], False, True)
    assert plan['selection_config']['file_check_mode'] == (policy or 'filename')


@pytest.mark.parametrize('mode', ['copy', 'move'])
@pytest.mark.parametrize('name', ['中文 照片.HIF', 'é原片.ARW', 'e\u0301原片.JPG',
                                 '照片📷.JPG', 'quotes\'"$().RAW', 'x'*190+'.ARW'])
def test_filename_edges_keep_exact_names_and_bytes(tmp_path, monkeypatch, mode, name):
    source, target = tmp_path/name, tmp_path/'archive'/name
    payload = b'generated image payload\x00\xff'*100
    source.write_bytes(payload)
    monkeypatch.setattr(transfers, 'digest', lambda *a:pytest.fail('no content hash in filename mode'))
    token = file_checks.bind('filename')
    try:
        transfers.transfer(source, target, mode)
        transfers.transfer(source, target, mode)
        assert target.name == name and target.read_bytes() == payload
        assert source.exists() == (mode == 'copy')
    finally:
        file_checks._MODE.reset(token)


@pytest.mark.parametrize('policy', ['filename', 'content'])
@pytest.mark.parametrize('mode', ['copy', 'move'])
@pytest.mark.parametrize('fault', ['prepared', 'committed', 'done', 'short_write',
                                  'no_space', 'read_only', 'io', 'network', 'publish', 'unlink'])
def test_durable_fault_boundary_preserves_data_and_can_resume(tmp_path, monkeypatch, policy, mode, fault):
    source, target = tmp_path/'one.ARW', tmp_path/'archive/one.ARW'
    payload = bytes(range(256))*64
    source.write_bytes(payload)
    monkeypatch.setattr(transfers, '_same_volume', lambda *a:False)
    if policy == 'filename':
        monkeypatch.setattr(transfers, 'digest', lambda *a:pytest.fail('unexpected full hash'))
    token = file_checks.bind(policy)
    try:
        with monkeypatch.context() as patch:
            if fault in {'prepared', 'committed', 'done'}:
                write = transfers._write
                def fail_record(path, record, *a):
                    if record.get('stage') == fault:
                        raise OSError(errno.ENOSPC, 'generated journal failure')
                    return write(path, record, *a)
                patch.setattr(transfers, '_write', fail_record)
            elif fault == 'publish':
                def fail_publish(*a):
                    raise PermissionError(errno.EACCES, 'generated publication failure')
                patch.setattr(transfers, '_exclusive_commit', fail_publish)
            elif fault == 'unlink' and mode == 'move':
                unlink = Path.unlink
                def fail_unlink(path, *a, **kw):
                    if path == source:
                        raise PermissionError(errno.EACCES, 'generated deletion failure')
                    return unlink(path, *a, **kw)
                patch.setattr(Path, 'unlink', fail_unlink)
            elif fault == 'unlink':
                # Copy must never attempt source deletion.
                unlink = Path.unlink
                def forbid_source_unlink(path, *a, **kw):
                    assert path != source
                    return unlink(path, *a, **kw)
                patch.setattr(Path, 'unlink', forbid_source_unlink)
            else:
                def fail_stream(src, dst):
                    dst.write(payload[:1024])
                    if fault != 'short_write':
                        code = {'no_space':errno.ENOSPC, 'read_only':errno.EROFS,
                                'io':errno.EIO, 'network':errno.ETIMEDOUT}[fault]
                        raise OSError(code, 'generated stream failure')
                patch.setattr(transfers, '_copy_to_stream', fail_stream)
            if fault == 'unlink' and mode == 'copy':
                transfers.transfer(source, target, mode)
            else:
                with pytest.raises((OSError, ValueError)):
                    transfers.transfer(source, target, mode)
            assert (source.is_file() and source.read_bytes() == payload) or (
                target.is_file() and target.read_bytes() == payload)
        transfers.transfer(source, target, mode)
        transfers.transfer(source, target, mode)
        assert target.read_bytes() == payload
        assert source.exists() == (mode == 'copy')
        assert transfers.inspect(source, target.parent, mode)['status'] == 'committed'
    finally:
        file_checks._MODE.reset(token)


@pytest.mark.parametrize('mode', ['copy', 'move'])
@pytest.mark.parametrize('quantum', [100, 1_000_000_000])
@pytest.mark.parametrize('fallback', [False, True])
def test_destination_timestamp_precision_is_separate_from_source(tmp_path, monkeypatch, mode, quantum, fallback):
    source, target = tmp_path/'one.ARW', tmp_path/'archive/one.ARW'
    payload = b'generated precise source'*1024
    source.write_bytes(payload)
    original_time = 1_794_909_483_829_087_112
    os.utime(source, ns=(original_time, original_time))
    monkeypatch.setattr(transfers, '_same_volume', lambda *a:False)
    copystat = transfers.shutil.copystat
    def rounded(src, dst, *a, **kw):
        copystat(src, dst, *a, **kw)
        st = Path(dst).stat()
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns//quantum*quantum))
    monkeypatch.setattr(transfers.shutil, 'copystat', rounded)
    if fallback:
        def unsupported(*a):
            raise OSError(errno.ENOTSUP, 'generated SMB rename unsupported')
        monkeypatch.setattr(transfers, '_exclusive_commit', unsupported)
    monkeypatch.setattr(transfers, 'digest', lambda *a:pytest.fail('no full hash'))
    token = file_checks.bind('filename')
    try:
        transfers.transfer(source, target, mode)
        transfers.transfer(source, target, mode)
        _, record = transfers._read(source, target.parent, mode)
        assert record['stamp'] == [len(payload),original_time]
        assert record['destination_stamp'] == [len(payload),original_time//quantum*quantum]
        assert target.read_bytes() == payload
        assert source.exists() == (mode == 'copy')
        assert transfers.inspect(source,target.parent,mode)['status']=='committed'
        # Recorded target stamp is exact, not a global time tolerance.
        target.touch()
        with pytest.raises(ValueError):
            transfers.inspect(source,target.parent,mode)
    finally:
        file_checks._MODE.reset(token)
