"""Owned in-source output with real temporary JPG/RAW/XMP, copy/move and frozen scans."""
import json
from pathlib import Path

import pytest

import app as server
from pic_selecter import archive_paths, cache_cleanup, grouper, rating_decisions_v2 as ratings
from test_archive_destination import env, picture, local_state, deep_state, post


def owned(state, parent):
    state.archive_parent = str(parent)
    state.archive_owner = state.job_id
    state.archive_root = archive_paths.create(state.folder, parent, state.archive_owner)
    state.archive_layout = 'task_root_v2'
    return Path(state.archive_root)


@pytest.mark.parametrize('child', [False, True])
@pytest.mark.parametrize('engine', ['fast', 'expert', 'tycoon'])
def test_preview_is_read_only_and_start_creates_exclusive_task_root(env, monkeypatch, child, engine):
    folder, _ = env
    parent = folder / 'existing' if child else folder
    if child: parent.mkdir()
    original = picture(parent / 'user-original.jpg')
    before = sorted(folder.rglob('*'))
    config = {'star_mapping':'345'}
    response = post('/api/archive/preview', dict(folder=str(folder), archive_parent=str(parent), engine=engine, selection_config=config))
    assert response.status_code == 200 and response.json['root_pending']
    assert response.json['archive_layout'] == 'task_root_v2'
    assert sorted(folder.rglob('*')) == before
    assert len(response.json['preview']) == (4 if engine == 'tycoon' else 2)
    monkeypatch.setattr(server.sys, 'platform', 'darwin')
    monkeypatch.setattr(server.threading.Thread, 'start', lambda _:None)
    from pic_selecter import llm_judge, provider_pool
    monkeypatch.setattr(provider_pool, 'path', lambda:folder/'no-pool')
    monkeypatch.setattr(llm_judge, 'active_config', lambda:dict(provider='mock', base_url='https://mock.invalid', api_key=''))
    data = dict(folder=str(folder), archive_parent=str(parent), engine=engine, mode='copy',
                history_choice='restart', llm_model='mock', start_request_id='overlap-start')
    first = post('/api/start', data)
    assert first.status_code == 200, first.json
    job = server.JOBS[first.json['job_id']]
    assert Path(job.archive_root).parent == parent
    assert job.archive_root != str(parent) and job.archive_layout == 'task_root_v2'
    assert first.json['archive_parent'] == str(parent)
    assert Path(original).is_file()
    roots = set(folder.glob('**/拾光归档-*'))
    assert post('/api/start', data).json['job_id'] == job.job_id
    assert set(folder.glob('**/拾光归档-*')) == roots
    assert job.archive_owner in (Path(job.archive_root)/'.shiguang-output.json').read_text()


@pytest.mark.parametrize('mode', ['copy', 'move'])
@pytest.mark.parametrize('engine', ['fast','expert'])
def test_owned_pair_transfer_collision_resume_and_restore(env, mode, engine):
    state, group, primary = local_state(env, mode, engine)
    folder = env[0]
    root = owned(state, folder)
    target = root/'winners/day'
    target.mkdir(parents=True)
    (target/'same.ARW').write_bytes(b'existing-file')
    before = Path(primary).read_bytes()
    result = server.apply_group(group, state.folder, False, mode, state)
    assert not result['failed'], result
    assert (target/'same_1.jpg').read_bytes() == before
    assert (target/'same_1.ARW').read_bytes() == b'mock-raw'
    assert (target/'same_1.xmp').is_file()
    assert (target/'same.ARW').read_bytes() == b'existing-file'
    server.save_state(state)
    restored = server.load_state(state.folder)
    assert restored.archive_owner == state.archive_owner and restored.archive_parent == str(folder)
    receipts = list(restored.groups[0].move_log)
    inventory = sorted(str(p.relative_to(root)) for p in root.rglob('*'))
    repeated = server.apply_group(restored.groups[0], restored.folder, False, mode, restored)
    assert repeated == {'skipped': True}
    assert restored.groups[0].move_log == receipts
    assert sorted(str(p.relative_to(root)) for p in root.rglob('*')) == inventory
    assert len(list(root.rglob('same_1.jpg'))) == 1
    assert not server.reopen_group(restored.groups[0], restored.folder, mode, restored)['failed']
    assert Path(primary).read_bytes() == before


@pytest.mark.parametrize('mapping', ['123','345'])
@pytest.mark.parametrize('mode', ['copy','move'])
def test_owned_deep_star_semantics_and_original_protection(env, mapping, mode):
    state, group, paths = deep_state(env, mode, mapping)
    root = owned(state, env[0])
    original = {p:Path(p).read_bytes() for p in paths}
    ratings.accept(state, 'use_ai', [])
    assert not server._apply_scored_group(group, state)['failed']
    for i,p in enumerate(paths[:4]):
        stars = i+(3 if mapping == '345' else 1) if i<3 else 0
        assert (root/f'{stars}星/day'/Path(p).name).is_file()
    if mode=='copy': assert all(Path(p).read_bytes()==original[p] for p in paths)
    assert all(Path(p).read_bytes()==original[p] for p in paths[4:])
    assert not server._apply_scored_group(group,state)['failed']
    assert len(list(root.rglob('*.jpg'))) == 4


def test_two_scans_keep_user_subdirectories_exclude_only_owned_output_and_preserve_snapshot(env):
    folder, _ = env
    originals = [picture(folder/name/'photo.jpg') for name in ['1星','3星','winners','losers','existing']]
    first = grouper.scan_folder(str(folder), verify_companions=False)
    assert {p for p,_ in first} == set(originals)
    job = server.JobState(folder=str(folder), dry_run=True, job_id='snapshot',
        input_manifest=[server._input_record(p,c) for p,c in first])
    root = archive_paths.create(str(folder), folder/'existing', 'owned')
    picture(Path(root)/'1星/photo.jpg')
    picture(Path(root)/'winners/photo.jpg')
    second = grouper.scan_folder(str(folder), verify_companions=False)
    assert first == second
    assert {r['path'] for r in job.input_manifest} == set(originals)
    # Registry is outside every cache-cleanup root.
    inventory = cache_cleanup.inventory(server.DATA, Path(server.__file__).parent)
    assert 'archive_ownership' not in json.dumps(inventory,default=str)
    assert archive_paths.validate(root,'owned')['schema'] == 2


def test_untrusted_output_name_and_marker_never_hide_originals(env):
    folder, _ = env
    path = picture(folder/'拾光归档-fake'/'1星/original.jpg')
    marker = folder/'拾光归档-fake'/'.shiguang-output.json'
    marker.write_text('{"schema":2,"owner":"fake"}')
    assert path in {p for p,_ in grouper.scan_folder(str(folder), verify_companions=False)}


def test_identity_replacement_and_symlink_swap_refuse_transfer_without_touching_original(env):
    state, group, primary = local_state(env)
    folder, outside = env
    root = owned(state, folder)
    # Keep the old directory, replace its path with a different directory.
    retained = root.with_name(root.name+'-retained')
    root.rename(retained)
    root.mkdir()
    assert server.apply_group(group, state.folder, False, 'copy', state)['failed']
    assert Path(primary).is_file() and not group.move_log
    root.rename(root.with_name(root.name+'-replacement'))
    root.symlink_to(retained,target_is_directory=True)
    with pytest.raises(ValueError): archive_paths.validate(str(root),state.archive_owner)
    with pytest.raises(ValueError): grouper.scan_folder(str(folder),verify_companions=False)
    assert not list(outside.iterdir())


def test_selected_alias_and_existing_child_not_adopted(env):
    folder, outside = env
    alias = outside/'alias'; alias.symlink_to(folder,target_is_directory=True)
    response = post('/api/archive/preview',dict(folder=str(folder),archive_parent=str(alias)))
    assert response.json['archive_layout']=='task_root_v2' and response.json['archive_parent']==str(folder)
    root = folder/'拾光归档-conflict'; root.mkdir()
    original = picture(root/'user.jpg')
    with pytest.raises(FileExistsError): archive_paths.create(str(folder),folder,'conflict')
    assert Path(original).is_file()


def test_external_preview_stays_direct_and_old_task_is_not_migrated(env):
    folder, outside = env
    response = post('/api/archive/preview',dict(folder=str(folder),archive_parent=str(outside)))
    assert response.json['archive_root']==str(outside) and response.json['archive_layout']=='selected_root_v1'
    state, group, _ = local_state(env)
    server.save_state(state)
    restored=server.load_state(state.folder)
    assert restored.archive_layout=='selected_root_v1' and restored.archive_parent=='' and restored.archive_owner==''
    assert restored.archive_root==str(outside)
