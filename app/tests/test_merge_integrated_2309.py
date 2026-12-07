"""End-to-end archive checks: generated images and opt-in copies, never originals."""
import copy
import hashlib
import json
import os
import shutil
import time
from pathlib import Path

import pytest
from PIL import Image

import app as server
from pic_selecter import grouper, photo_cache
from pic_selecter import rating_decisions_v2 as ratings
from test_archive_progress_2308 import archive, post, query
from test_merged_tasks import activate
from test_rating_preferences import score


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_real_hif_raw_copy_only_fixture(archive, monkeypatch, mode):
    configured = os.environ.get('SHIGUANG_TEST_HIF')
    if not configured:
        pytest.skip('opt-in real HIF/RAW copies: SHIGUANG_TEST_HIF')
    source = Path(configured).resolve(strict=True)
    raw = source.with_suffix('.ARW')
    assert source.suffix.upper() == '.HIF' and raw.is_file()
    originals = {str(p): (digest(p), p.stat().st_mtime_ns) for p in (source, raw)}
    state, group, paths, data = archive
    state.mode = mode
    local = Path(state.folder) / source.name
    local_raw = local.with_suffix('.ARW')
    shutil.copy2(source, local)
    shutil.copy2(raw, local_raw)
    group.images = [str(local)]
    group.ai_scores = {str(local): score(0)}
    group.rating_decisions.clear()
    state.companions = {str(local): [str(local_raw)]}
    started = time.monotonic()
    cached = photo_cache.ensure(str(local), [str(local_raw)], folder=state.folder)
    assert cached['pair_proof'], 'real pairing must be established before reuse'
    ratings.accept(state, 'use_ai', [])
    original_compare = grouper._same_photo_preview
    comparisons = []
    def compare(*args):
        comparisons.append([str(p) for p in args])
        assert not any(Path(p).parent == local.parent for p in args), 'verified source decoded again'
        return original_compare(*args)
    monkeypatch.setattr(grouper, '_same_photo_preview', compare)
    original_sidecar = server.sidecar_path
    def sidecar(*args, **kwargs):
        assert query(data).json['stage'] != 'preparing', 'unused alias computed during preparation'
        return original_sidecar(*args, **kwargs)
    monkeypatch.setattr(server, 'sidecar_path', sidecar)
    prepared = time.monotonic()
    response = post(data)
    assert response.status_code == 200 and response.json['status'] == 'completed', response.json
    assert (response.json['total'], response.json['completed'], response.json['failed_count']) == (1, 1, 0)
    entry = next(e for e in group.move_log if e['kind'] == 'score')
    target = Path(entry['dst'])
    target_raw = target.with_suffix('.ARW')
    assert digest(target) == originals[str(source)][0]
    assert digest(target_raw) == originals[str(raw)][0]
    assert target.with_suffix('.xmp').is_file()
    assert ratings.read_rating(target) == ratings.read_rating(target_raw) == 3
    assert local.exists() == local_raw.exists() == (mode == 'copy')
    assert originals == {str(p): (digest(p), p.stat().st_mtime_ns) for p in (source, raw)}
    report = dict(mode=mode, source=source.name, pair_proof=True, original_unchanged=True,
                  archive_seconds=time.monotonic()-prepared, setup_seconds=prepared-started,
                  completed=response.json['completed'], comparisons=comparisons)
    (Path(state.folder).parent / 'real-pair-result.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report))


def test_917_generated_files_merge_archive_reload(archive, monkeypatch):
    state, _, _, _ = archive
    monkeypatch.setattr(server, '_MERGE_CHECKS', {})
    monkeypatch.setattr(server, '_PROJECT_VIEWS', {})
    monkeypatch.setattr(server, '_release_idle_memory', lambda: [])
    monkeypatch.setattr(server, 'INFOS_BY_JOB', {})
    monkeypatch.delenv('PIC_SELECTER_NO_REGISTRY')
    monkeypatch.setattr(server, '_jobs_registry_path', lambda: Path(state.folder).parent / 'registry.json')
    server.JOBS.clear()
    server.SESSIONS.clear()
    started = time.monotonic()
    all_paths = []
    for part in range(10):
        paths = []
        for n in range(part*100, min(917, (part+1)*100)):
            path = Path(state.folder) / f'scale-{n:04}.jpg'
            Image.new('RGB', (16, 12), (n % 256, part, 40)).save(path)
            paths.append(str(path))
        child = copy.deepcopy(state)
        child.job_id = f'scale-{part}'
        child.photo_items = [dict(path=p, name=Path(p).name) for p in paths]
        child.groups = [server.GroupState(images=paths, ai_scores={p: score(n % 3) for n,p in enumerate(paths)
                                            if int(Path(p).stem.split('-')[1]) < 636},
                                        finished=True, review_status='confirmed', decision_source='manual_confirm')]
        ratings.accept(child, 'use_ai', [])
        server.JOBS[child.job_id] = server.JobState(folder=state.folder, job_id=child.job_id, engine='tycoon',
            dry_run=False, mode='copy', status='done(ai-review)', project_id='scale', part_index=part+1,
            part_count=10, input_manifest=[server._input_record(p, []) for p in paths])
        server.save_state(child)
        all_paths.extend(paths)
    merged = activate('project:scale')
    assert len(merged.groups) == 10 and len(merged.photo_items) == 917
    assert sum(len(g.rating_decisions) for g in merged.groups) == 636
    data = dict(job_id=merged.job_id, operation_id='scale-917')
    prepared = time.monotonic()
    response = post(data)
    assert response.status_code == 200 and response.json['status'] == 'completed', response.json
    assert (response.json['check_total'], response.json['total'], response.json['completed']) == (917, 636, 636)
    assert response.json['failed_count'] == response.json['skipped'] == 0
    assert query(data).json == response.json == post(data).json
    assert all(Path(p).is_file() for p in all_paths), 'copy must leave every source in place'
    targets = [e['dst'] for g in merged.groups for e in g.move_log if e['kind'] == 'score']
    assert len(set(targets)) == 636 and all(Path(p).is_file() for p in targets)
    elapsed = time.monotonic()-prepared
    server.JOBS.clear()
    server.SESSIONS.clear()
    server._PROJECT_VIEWS.clear()
    server.load_jobs_registry()
    rows = server.app.test_client().get('/api/jobs').json
    assert len(rows['jobs']) == 10 and rows['projects']['scale']['merged']
    parent = rows['projects']['scale']['task']
    assert len(parent['child_job_ids']) == 10 and parent['photo_count'] == 917
    merged = activate('project:scale')
    assert sum(sum(e['kind'] == 'score' for e in g.move_log) for g in merged.groups) == 636
    assert parent['session_phase'] != 'complete', '281 unaccepted photos cannot be falsely complete'
    report = dict(photos=917, parts=10, accepted=636, archived=636, original_unchanged=True,
                  archive_seconds=elapsed, total_seconds=time.monotonic()-started, merged_reload=True)
    (Path(state.folder).parent / 'scale-result.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report))
