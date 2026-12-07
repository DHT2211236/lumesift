import os
from pathlib import Path

import pytest

import app as server
from pic_selecter import photo_cache, rating_decisions_v2 as ratings
from test_archive_destination import env, picture, post, deep_state
from test_merged_tasks import activate


def locate(state, old, folder, **extra):
    return post('/api/ai_review/source_location', dict(job_id=state.job_id,
        source=str(old), folder=str(folder), **extra))


def setup(env, monkeypatch, *, mode='move', parts=1):
    folder, root = env
    monkeypatch.setattr(photo_cache, 'ROOT', folder.parent / 'previews')
    children = []
    for index in range(parts):
        state, group, paths = deep_state(env, mode, '123') if parts == 1 else deep_state(
            (folder / f'part{index}', root), mode, '123')
        if parts > 1:
            state.folder, state.job_id = str(folder), f'part-{index}'
        state.selection_config['file_check_mode'] = 'filename'
        p = paths[0]
        raw = Path(p).with_suffix('.ARW')
        raw.write_bytes(b'test raw')
        state.companions[p] = [str(raw)]
        job = server.JobState(folder=str(folder), job_id=state.job_id, dry_run=False, engine='tycoon',
            mode=mode, status='done(ai-review)', archive_root=str(root), archive_layout=state.archive_layout,
            selection_config=state.selection_config,
            project_id='p' if parts > 1 else '', part_index=index+1, part_count=parts,
            input_manifest=[server._input_record(name, state.companions.get(name, ()), file_check_mode='filename')
                            for name in paths])
        server.JOBS[job.job_id] = job
        for path in paths:
            photo_cache.ensure(path, state.companions.get(path, ()), folder=state.folder, file_check_mode='filename')
        accepted = ratings.accept(state, 'use_ai', [])
        assert len(accepted['accepted']) == 4, accepted
        server.save_state(state)
        children.append(state)
    return children


def test_preview_wrong_folder_raw_missing_and_restart(env, monkeypatch):
    old, target = env
    [state] = setup(env, monkeypatch, mode='copy')
    state = activate(state.job_id)
    p = state.groups[0].images[0]
    decision = state.groups[0].rating_decisions[p].copy()
    new = old.with_name('reconnected')
    old.rename(new)
    wrong = old.with_name('wrong')
    picture(wrong / 'day' / '0.jpg')
    bad = locate(state, old, wrong)
    assert bad.status_code == 200 and not bad.json['can_use'] and bad.json['missing']
    assert locate(state, old, wrong, confirmation=bad.json['token']).status_code == 409
    assert not server._source_location_file().exists()

    raw = new / 'day' / '0.ARW'
    hidden = raw.with_suffix('.hidden')
    raw.rename(hidden)
    assert not locate(state, old, new).json['can_use']
    hidden.rename(raw)
    preview = locate(state, old, new)
    assert preview.status_code == 200 and preview.json['can_use'] and preview.json['job_id'] == state.job_id, preview.json
    assert preview.json['matched'] == 6
    assert state.folder == str(old) and not list(target.iterdir())
    os.utime(raw, ns=(raw.stat().st_atime_ns, raw.stat().st_mtime_ns + 1_000_000_000))
    assert locate(state, old, new, confirmation=preview.json['token']).status_code == 409
    assert not server._source_location_file().exists()

    os.utime(raw, ns=(raw.stat().st_atime_ns, server.JOBS[state.job_id].input_manifest[0]['companion_stats'][0]['mtime_ns']))
    preview = locate(state, old, new)
    assert locate(state, old, new, confirmation=preview.json['token']).status_code == 200
    assert not list(target.iterdir())
    server.SESSIONS.clear()
    state = activate(state.job_id)
    p = str(new / 'day' / '0.jpg')
    assert state.folder == str(new)
    assert state.groups[0].rating_decisions[p]['photo_id'] == decision['photo_id']
    assert state.groups[0].rating_decisions[p]['version'] == decision['version']
    assert not ratings.read_rating(p)
    with server.app.test_request_context():
        assert not server._apply_scored_group(state.groups[0], state)['failed']
    assert (target / '1星' / 'day' / '0.ARW').is_file()
    assert ratings.read_rating(target / '1星' / 'day' / '0.jpg') == 1
    assert not ratings.read_rating(p)


def test_merged_move_does_not_repeat_completed_part(env, monkeypatch):
    old, target = env
    first, _ = setup(env, monkeypatch, parts=2)
    assert not server._apply_scored_group(first.groups[0], first)['failed']
    completed = {path: path.stat().st_ino for path in target.rglob('*') if path.is_file()}
    server.save_state(first)
    merged = activate()
    new = old.with_name('reconnected')
    old.rename(new)
    preview = locate(merged, old, new)
    assert preview.status_code == 200 and preview.json['can_use'], preview.json
    assert preview.json['archived'] == 4
    assert locate(merged, old, new, confirmation=preview.json['token']).status_code == 200
    server.SESSIONS.clear()
    merged = activate()
    assert all(c.folder == str(new) for c in merged._part_sessions.values())
    for child in merged._part_sessions.values():
        result = server._apply_scored_group(child.groups[0], child)
        assert not result['failed'], result
    assert completed == {p: p.stat().st_ino for p in completed}
    assert len(list(target.rglob('*.jpg'))) == 8


def test_relink_rejects_accessible_source_symlinks_and_failed_save(env, monkeypatch):
    old, target = env
    [state] = setup(env, monkeypatch, mode='copy')
    state = activate(state.job_id)
    new = old.with_name('reconnected')
    assert locate(state, old, target).status_code == 409
    old.rename(new)
    path = new / 'day' / '0.jpg'
    other = new.parent / 'outside.jpg'
    path.rename(other)
    path.symlink_to(other)
    preview = locate(state, old, new)
    assert preview.status_code == 200 and not preview.json['can_use'] and preview.json['conflict'] == 1
    path.unlink()
    other.rename(path)
    preview = locate(state, old, new)
    assert preview.json['can_use']

    def disk_full(*_args, **_kwargs):
        raise OSError('fixture disk full')

    with monkeypatch.context() as patch:
        patch.setattr(server, '_atomic_json_write', disk_full)
        fail = locate(state, old, new, confirmation=preview.json['token'])
    assert fail.status_code == 409 and not server._source_location_file().exists()
    assert state.folder == str(old) and not list(target.iterdir())
    assert locate(state, old, new, confirmation=preview.json['token']).status_code == 200
    new.rename(new.with_name('reconnected-again'))
    new.with_name('reconnected-again').rename(old)
    restored = locate(state, new, old)
    assert restored.json['can_use'] and locate(state, new, old, confirmation=restored.json['token']).status_code == 200
