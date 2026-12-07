"""Saved review projections cannot stall task locks on photo or backup I/O."""
import copy
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

# CP10：等待「写入／归档在门闩释放后结束」的上限。本机全量并行时归档复制受 I/O 竞争可超过 3 秒
# （用户日志：操作最终完成并释放锁，总 6360.6ms）；互斥断言不变，只放宽等待上限。
WRITE_DONE_TIMEOUT = 30

import pytest
import app as server
from pic_selecter import photo_cache, rating_decisions_v2 as ratings, selection
from test_task_switch_contract import tasks, activate, query, ORIGIN
from test_merged_tasks import project
from test_task_parts import isolated, post
from test_rating_preferences import score


def test_full_group_preview_preserves_session_order_and_siblings_are_isolated(isolated):
    a = server.JobState("/source-a", True, job_id="a")
    b = server.JobState("/source-b", True, job_id="b")
    paths = [[f"/source-a/{i}-{n}.jpg" for n in range(5)] for i in range(25)]
    single = "/source-a/single.jpg"
    groups_a = [server.GroupState(images=[single]), *[server.GroupState(images=g) for g in paths]]
    groups_b = [server.GroupState(images=["/source-b/other.jpg"])]
    server.JOBS.update(a=a, b=b)
    server.SESSIONS.update(a=server.SessionState(folder=a.folder, dry_run=True, groups=groups_a),
                           b=server.SessionState(folder=b.folder, dry_run=True, groups=groups_b))
    server.ACTIVE_JOB, server.JOB, server.SESSION = "a", a, server.SESSIONS["a"]
    client = server.app.test_client()
    result = client.get("/api/preview_groups?full=1").get_json()
    assert result == {"job_id": "a", "groups": [{"number": i, "paths": group} for i, group in enumerate(paths, 2)],
                      "singles": [single]}
    assert client.get("/api/preview_groups?full=1&job_id=b").get_json() == {
        "job_id": "b", "groups": [], "singles": ["/source-b/other.jpg"]}
    assert len(client.get("/api/preview_groups").get_json()["groups"]) == 24


def test_running_rating_snapshot_ignores_uncompleted_and_invalid_scores(isolated):
    job = server.JobState("/photos", True, engine="tycoon", status="grouping", job_id="live")
    server.JOBS[job.job_id] = job
    server.JOB = job
    server.ACTIVE_JOB = job.job_id
    server._remember_scoring_result(job, {"path": "/photos/valid.jpg", "score_status": "scored", "total_score": 79, "stars": 3})
    server._remember_scoring_result(job, {"path": "/photos/inflight.jpg", "score_status": "analyzing", "total_score": 79, "stars": 3})
    server._remember_scoring_result(job, {"path": "/photos/invalid.jpg", "score_status": "needs_review", "stars": 0})
    result = server.app.test_client().get("/api/job?ratings_only=1&job_id=live").get_json()
    assert result["job_id"] == job.job_id
    assert [entry["path"] for entry in result["ratings"]] == ["/photos/valid.jpg"]


def no_photo_reads(monkeypatch, roots):
    def forbidden(*args, **kwargs):
        pytest.fail('review must not read photo metadata or preview cache')
    monkeypatch.setattr(photo_cache, 'lookup', forbidden)
    monkeypatch.setattr(ratings, 'read_rating', forbidden)
    monkeypatch.setattr(ratings, 'original_ratings', forbidden)
    for method in ('stat', 'open'):
        original = getattr(Path, method)
        def guarded(path, *args, _original=original, **kwargs):
            assert not any(path == root or root in path.parents for root in roots), 'source/backup I/O'
            return _original(path, *args, **kwargs)
        monkeypatch.setattr(Path, method, guarded)


@pytest.mark.parametrize('record,companions,expected', [
    ({}, [], None),
    ({'original_ratings': {}}, [], None),
    ({'original_ratings': {'/offline/a.jpg': None}}, [], 0),
    ({'original_ratings': {'/offline/a.jpg': 5}}, [], 5),
    ({'original_stars': 4}, [], 4),
    ({'original_stars': None}, [], None),
    ({'original_ratings': {'/offline/a.jpg': 3}}, ['/offline/a.ARW'], None),
    ({'original_ratings': {'/offline/a.jpg': 0, '/offline/a.ARW': 5}}, ['/offline/a.ARW'], 5),
    ({'original_ratings': {'/offline/a.jpg': '5'}}, [], None),
])
def test_original_snapshot_known_is_explicit_and_view_is_pure(monkeypatch, record, companions, expected):
    path = '/offline/a.jpg'
    group = server.GroupState(images=[path], ai_scores={path: dict(score(0), **record)})
    state = server.SessionState(folder='/offline', dry_run=False, groups=[group], companions={path: companions})
    before = copy.deepcopy(asdict(group))
    no_photo_reads(monkeypatch, [Path('/offline')])
    result = ratings.view(group, path, state)
    assert result['original_stars'] == expected
    assert result['original_stars_known'] is (expected is not None)
    assert not result['can_write_rating'] and not result['score_accepted']
    assert asdict(group) == before


def test_decision_snapshot_takes_precedence_and_protection_survives(monkeypatch):
    p = '/offline/a.jpg'
    group = server.GroupState(images=[p], ai_scores={p: {'original_ratings': {p: 0}}},
                              rating_decisions={p: {'original_ratings': {p: 5}}})
    state = server.SessionState(folder='/offline', dry_run=False, groups=[group])
    no_photo_reads(monkeypatch, [Path('/offline')])
    result = ratings.view(group, p, state)
    assert result['original_stars'] == 5 and result['preserve_original']


def test_legacy_undo_display_uses_record_but_real_undo_checks_backup(tmp_path, monkeypatch):
    p = str(tmp_path / 'source' / 'a.jpg')
    record = dict(photo_id='0'*24, status='written', backups=[dict(exists=True, backup=str(tmp_path/'backups'/'missing'))])
    group = server.GroupState(images=[p], rating_writes={p: record})
    state = server.SessionState(folder=str(tmp_path/'source'), dry_run=False, groups=[group])
    with monkeypatch.context() as scoped:
        no_photo_reads(scoped, [tmp_path/'source', tmp_path/'backups'])
        assert ratings.view(group, p, state)['can_undo_rating']
    assert not ratings.can_undo(record)
    result = ratings.undo(state, lambda s: None)
    assert result['failed'] and group.rating_writes[p] == record


def test_ten_saved_parts_917_waiting_photos_merge_without_originals_or_online_source(tasks, monkeypatch):
    folder = tasks / 'offline-photos'  # Intentionally never created.
    server.JOBS.clear(); server.SESSIONS.clear(); server.INFOS_BY_JOB.clear()
    monkeypatch.setattr(server, '_MERGE_CHECKS', {})
    for n in range(10):
        jid = f'part-{n}'
        paths = [str(folder / f'{n}-{i}.jpg') for i in range(92 if n < 7 else 91)]
        records = [dict(path=p, size=100, mtime_ns=1, companions=[]) for p in paths]
        job = server.JobState(folder=str(folder), job_id=jid, project_id='p', part_index=n+1,
            part_count=10, mode='move', dry_run=False, engine='tycoon', status='done(ai-review)', input_manifest=records)
        server.JOBS[jid] = job
        group = server.GroupState(images=paths, ai_picked=True,
            ai_scores={p: dict(score(0), original_ratings={p: 5}, photo_id=hashlib.sha256(p.encode()).hexdigest()[:24]) for p in paths[:64]},
            ai_unscored_paths=paths[64:])
        state = server.SessionState(folder=str(folder), job_id=jid, mode='move', dry_run=False,
            engine='tycoon', tycoon_ai=True, groups=[group, server.GroupState(images=[])],
            pipeline_version=selection.VERSION, selection_config={'archive_layout': 'levels_0123'},
            prescreen_reviewed=True, photo_items=[dict(path=p) for p in paths])
        server.save_state(state)
    server.SESSIONS.clear()  # Simulate reload using durable local snapshots.
    server._WORK_DIR_CACHE.clear()
    no_photo_reads(monkeypatch, [folder])
    assert activate('project:p', 1).status_code == 200
    assert sum(len(g.images) for g in server.SESSION.groups) == 917
    before = copy.deepcopy([g.rating_decisions for g in server.SESSION.groups])
    client = server.app.test_client()
    for _ in range(2):  # A discarded response/timeout followed by a new intent is safe.
        response = client.get('/api/ai_review?job_id=project:p')
        assert response.status_code == 200 and len(response.json['photo_items']) == 917
        assert sum(p['original_stars_known'] for p in response.json['photo_items']) == 640
        assert all(p['original_stars'] is None for p in response.json['photo_items'] if not p['original_stars_known'])
        assert not any(p['can_write_rating'] for p in response.json['photo_items'])
    assert client.get('/api/preview_groups?job_id=project:p').status_code == 200
    assert client.get('/api/status?job_id=project:p').status_code == 200
    assert activate('project:p', 2).status_code == 200
    assert [g.rating_decisions for g in server.SESSION.groups] == before
    assert not server._TASK_OPERATIONS
    assert not any(server._TASK_READERS.values())


def test_photo_item_outside_empty_groups_is_unknown(tasks, monkeypatch):
    state = server.SESSIONS['a']; state.tycoon_ai = True
    state.photo_items = [dict(path=state.groups[0].images[0])]; state.groups = []
    server._WORK_DIR_CACHE.clear()
    no_photo_reads(monkeypatch, [Path(state.folder)])
    response = server.app.test_client().get('/api/ai_review?job_id=a')
    assert response.status_code == 200
    assert response.json['photo_items'][0]['original_stars'] is None
    assert response.json['photo_items'][0]['original_stars_known'] is False


@pytest.mark.parametrize('lock_kind', ['target_task_lock', 'global_commit_lock'])
def test_busy_reasons_and_request_correlation_are_stable(tasks, lock_kind, caplog):
    lock = server._task_lock_for('b') if lock_kind == 'target_task_lock' else server.LOCK
    entered, release = threading.Event(), threading.Event()
    def holder():
        with lock:
            entered.set(); assert release.wait(WRITE_DONE_TIMEOUT)
    with ThreadPoolExecutor() as pool:
        held = pool.submit(holder); assert entered.wait(3)
        try:
            with caplog.at_level('INFO', logger=server.logger.name):
                response = activate('b', 1)
            data = response.json
            assert response.status_code == 409
            assert data['state'] == 'failed' and data['code'] == 'TASK_BUSY'
            assert data['busy_reason'] == lock_kind and data['busy_operations'] == []
            assert data['job_id'] == 'b' and data['request_id'] == 'request-1' and data['switch_seq'] == 1
            assert data['current_job_id'] == 'a' and query(1).json['busy_reason'] == lock_kind
            assert '/' not in data['error']
            assert lock_kind in caplog.text
        finally:
            release.set(); held.result(WRITE_DONE_TIMEOUT)
    assert activate('b', 2).status_code == 200
    assert not server._TASK_OPERATIONS


@pytest.mark.parametrize('route', ['/api/ai_review/ratings/write', '/api/ai_review/apply'])
def test_real_write_and_archive_hold_child_lock_and_report_owner(project, monkeypatch, route):
    if route.endswith('/apply'):
        for job in server.JOBS.values():
            state = server.load_state(job.folder, job.job_id)
            state.mode = job.mode = 'copy'
            server.save_state(state)
    state = post('/api/activate', {'job_id': 'project:p'})
    assert state.status_code == 200
    merged = server.SESSION
    assert post('/api/ai_review/scores/accept', dict(job_id=merged.job_id, policy='use_ai')).status_code == 200
    versions = {ratings.photo_id(p): d['version'] for g in merged.groups for p, d in g.rating_decisions.items()}
    entered, release = threading.Event(), threading.Event()
    original = ratings.verified_identities
    def slow(*args, **kwargs):
        entered.set(); assert release.wait(WRITE_DONE_TIMEOUT)
        return original(*args, **kwargs)
    monkeypatch.setattr(ratings, 'verified_identities', slow)
    with ThreadPoolExecutor() as pool:
        writing = pool.submit(post, route, dict(job_id=merged.job_id, versions=versions))
        assert entered.wait(WRITE_DONE_TIMEOUT)
        try:
            busy = post('/api/activate', {'job_id': 'project:p'})
            assert busy.status_code == 409 and busy.json['busy_reason'] == 'target_task_lock'
            assert busy.json['busy_operations'][0]['operation'] == 'write'
            assert busy.json['busy_operations'][0]['elapsed_ms'] >= 0
            assert str(project) not in json.dumps(busy.json)
        finally:
            release.set(); result = writing.result(WRITE_DONE_TIMEOUT)
    assert result.status_code == 200 and not result.json['failed']
    assert post('/api/activate', {'job_id': 'project:p'}).status_code == 200
    assert not server._TASK_OPERATIONS and not any(server._TASK_READERS.values())


def test_exception_releases_request_locks_and_partial_project_acquisition(tasks, monkeypatch):
    def broken(*args):
        raise RuntimeError('isolated view failure')
    monkeypatch.setattr(server, '_repair_terminal_job', broken)
    response = server.app.test_client().get('/api/job?job_id=a')
    assert response.status_code == 500
    assert not server._TASK_OPERATIONS and not any(server._TASK_READERS.values())
    server.JOBS['a'].project_id = server.JOBS['b'].project_id = 'p'
    entered, release = threading.Event(), threading.Event()
    def holder():
        with server._task_lock_for('b'):
            entered.set(); assert release.wait(WRITE_DONE_TIMEOUT)
    with ThreadPoolExecutor() as pool:
        held = pool.submit(holder); assert entered.wait(3)
        try:
            assert activate('project:p', 1).json['busy_reason'] == 'target_task_lock'
            def other_thread_can_take_first():
                lock = server._task_lock_for('a')
                ok = lock.acquire(blocking=False)
                if ok: lock.release()
                return ok
            assert pool.submit(other_thread_can_take_first).result(3)
        finally:
            release.set(); held.result(WRITE_DONE_TIMEOUT)
    assert activate('a', 2).status_code == 200


def test_snapshot_io_error_is_not_misreported_as_lock_busy(tasks, monkeypatch):
    def unavailable(jid):
        raise BlockingIOError('private source path')
    monkeypatch.setattr(server, '_prepare_activation', unavailable)
    response = activate('b', 1)
    assert response.json['code'] == 'SNAPSHOT_UNAVAILABLE'
    assert 'private' not in response.json['error'] and 'busy_reason' not in response.json
    assert not server._TASK_OPERATIONS


def test_saved_id_is_reused_without_resolving_source_and_conflicts_stay_unknown(monkeypatch):
    path = '/offline/photo.jpg'
    pid = 'a'*24
    group = server.GroupState(images=[path], ai_scores={path: dict(score(0), photo_id=pid)})
    state = server.SessionState(folder='/offline', dry_run=False, groups=[group])
    no_photo_reads(monkeypatch, [Path('/offline')])
    assert ratings.view(group, path, state)['photo_id'] == pid
    assert ratings.view(group, path, state)['photo_id_known']
    group.rating_decisions[path] = dict(photo_id='b'*24, effective_stars=3, manual_stars=3)
    shown = ratings.view(group, path, state)
    assert shown['photo_id'] is None and not shown['photo_id_known'] and not shown['can_write_rating']


@pytest.mark.parametrize('legacy_kind', ['formal', 'manual_reject', 'accepted_without_id'])
def test_legacy_no_id_accepts_via_original_algorithm_then_writes_and_undoes(project, legacy_kind):
    assert post('/api/activate', {'job_id': 'project:p'}).status_code == 200
    state = server.SESSION
    group = state.groups[0]; path = group.images[0]
    expected = ratings.photo_id(path)
    if legacy_kind == 'manual_reject':
        group.ai_scores.clear()
        group.finished = True; group.review_status = 'confirmed'
        group.decision_source = 'manual_confirm'; group.losers = [path]
    if legacy_kind == 'accepted_without_id':
        ratings.accept(state, 'use_ai', [])
        old_versions = {p: d['version'] for g in state.groups for p, d in g.rating_decisions.items()}
        for g in state.groups:
            for d in g.rating_decisions.values(): d.pop('photo_id')
    assert ratings.view(group, path, state)['photo_id_known'] is False
    result = post('/api/ai_review/scores/accept', dict(job_id=state.job_id, policy='use_ai'))
    assert result.status_code == 200
    assert expected in result.json['unchanged' if legacy_kind == 'accepted_without_id' else 'accepted']
    if legacy_kind == 'accepted_without_id':
        assert old_versions == {p: d['version'] for g in state.groups for p, d in g.rating_decisions.items()}
    shown = ratings.view(group, path, state)
    assert shown['photo_id'] == expected and shown['photo_id_known'] and shown['can_write_rating']
    versions = {ratings.photo_id(p): d['version'] for g in state.groups for p, d in g.rating_decisions.items()}
    written = post('/api/ai_review/ratings/write', dict(job_id=state.job_id, versions=versions))
    assert written.status_code == 200 and not written.json['failed']
    assert group.rating_writes[path]['photo_id'] == expected
    assert not post('/api/ai_review/ratings/undo', dict(job_id=state.job_id)).json['failed']


def test_conflicting_ids_cannot_be_overwritten_by_accept_write_or_archive(project):
    assert post('/api/activate', {'job_id': 'project:p'}).status_code == 200
    state = server.SESSION
    ratings.accept(state, 'use_ai', [])
    group = state.groups[0]; path = group.images[0]
    group.ai_scores[path]['photo_id'] = 'b'*24
    previous = copy.deepcopy(asdict(group)); before = Path(path).read_bytes()
    accepted = ratings.accept(state, 'use_ai', [])
    assert any('ID' in p['reason'] for p in accepted['skipped'])
    versions = {ratings.photo_id(p): d['version'] for g in state.groups for p, d in g.rating_decisions.items()}
    assert any('ID' in p['reason'] for p in ratings.write(state, lambda s: None, versions)['failed'])
    state.mode = 'copy'
    assert any('ID' in p['reason'] for p in server._apply_scored_group(group, state)['failed'])
    assert asdict(group) == previous and Path(path).read_bytes() == before


@pytest.mark.parametrize('cached', ['preview', 'moved_preview', 'thumb', 'missing'])
def test_review_image_uses_saved_local_artifact_without_source_io(tasks, monkeypatch, cached):
    state = server.SESSIONS['a']; state.tycoon_ai = True
    source = state.groups[0].images[0]
    root = tasks/'previews'; root.mkdir()
    monkeypatch.setattr(photo_cache, 'ROOT', root)
    from PIL import Image
    local = root/'saved.jpg'
    Image.new('RGB', (8, 8), 'red').save(local)
    if cached in {'preview', 'moved_preview'}:
        (root/(photo_cache.key(source)+'.json')).write_text(json.dumps(dict(
            version=1, path=source, image=local.name, preview_stat=photo_cache.source_record(local))))
    if cached == 'moved_preview':
        moved = tasks/'moved-data'/'previews'
        moved.parent.mkdir()
        root.rename(moved)
        monkeypatch.setattr(photo_cache, 'ROOT', moved)
    if cached == 'thumb':
        local = server.DATA/'work'/'saved.jpg'; local.parent.mkdir(parents=True)
        Image.new('RGB', (8, 8), 'blue').save(local)
        state.photo_items = [dict(path=source, thumb=str(local))]
    no_photo_reads(monkeypatch, [Path(state.folder)])
    response = server.app.test_client().get('/api/image', query_string=dict(path=source, job_id='a'))
    assert response.status_code == 200
    assert response.mimetype == ('image/svg+xml' if cached == 'missing' else 'image/jpeg')
    response.close()
    assert activate('b', 1).status_code == 200
    assert not server._TASK_OPERATIONS


@pytest.mark.parametrize('cached', ['preview', 'thumb', 'missing'])
@pytest.mark.parametrize('policy', ['filename', 'content'])
def test_processing_image_uses_only_exact_members_and_local_cache(isolated, monkeypatch, cached, policy):
    from PIL import Image
    source = str(isolated/'offline'/'one.HIF')
    root = isolated/'previews'; root.mkdir()
    monkeypatch.setattr(photo_cache, 'ROOT', root)
    local = root/'saved.jpg'
    Image.new('RGB', (8, 8), 'blue').save(local)
    if cached == 'preview':
        (root/(photo_cache.key(source, policy)+'.json')).write_text(json.dumps(dict(
            version=1, path=source, file_check_mode=policy, image=local.name,
            preview_stat=photo_cache.source_record(local))))
    if cached == 'thumb':
        local = server.DATA/'work'/'saved.jpg'; local.parent.mkdir(parents=True)
        Image.new('RGB', (8, 8), 'red').save(local)
    item = dict(path=source, thumb=str(local) if cached == 'thumb' else None)
    job = server.JobState(folder=str(isolated/'offline'), dry_run=True, job_id='processing',
                          pipeline_version='2.3', selection_config={'file_check_mode':policy}, photo_items=[item])
    monkeypatch.setattr(server, 'JOBS', {job.job_id: job})
    no_photo_reads(monkeypatch, [isolated/'offline'])
    client = server.app.test_client()
    response = client.get('/api/image', query_string=dict(path=source, job_id=job.job_id))
    assert response.status_code == (503 if cached == 'missing' else 200)
    assert response.mimetype == ('image/svg+xml' if cached == 'missing' else 'image/jpeg')
    response.close()
    # Another path in the same folder must not inherit the member's authorization.
    denied = client.get('/api/image', query_string=dict(path=str(isolated/'offline'/'two.HIF'), job_id=job.job_id))
    assert denied.headers['X-Image-Status'] == 'failed'
    item['path'] = str(isolated/'offline'/'renamed.HIF')
    changed = client.get('/api/image', query_string=dict(path=source, job_id=job.job_id))
    assert changed.headers['X-Image-Status'] == 'failed'
    job.photo_items = [dict(path=str(isolated/'offline'/'new.HIF'))]
    revoked = client.get('/api/image', query_string=dict(path=source, job_id=job.job_id))
    assert revoked.headers['X-Image-Status'] == 'failed'
    assert not server._TASK_OPERATIONS


def test_processing_image_denies_thumb_symlink_outside_cache(isolated, monkeypatch):
    from PIL import Image
    source = str(isolated/'offline'/'one.HIF')
    outside = isolated/'outside.jpg'; Image.new('RGB', (8, 8)).save(outside)
    thumb = server.DATA/'work'/'link.jpg'; thumb.parent.mkdir(parents=True)
    thumb.symlink_to(outside)
    monkeypatch.setattr(photo_cache, 'ROOT', isolated/'previews')
    job = server.JobState(folder=str(isolated/'offline'), dry_run=True, job_id='processing', pipeline_version='2.3',
                          photo_items=[dict(path=source, thumb=str(thumb))])
    monkeypatch.setattr(server, 'JOBS', {job.job_id:job})
    response = server.app.test_client().get('/api/image', query_string=dict(path=source, job_id=job.job_id))
    assert response.headers['X-Image-Status'] == 'failed'


def test_canonical_read_workdir_matches_old_hash_without_resolve(tasks, monkeypatch):
    folder = str(tasks/'a')
    expected = server._work_dir_for(folder)
    server._WORK_DIR_CACHE.clear()
    no_photo_reads(monkeypatch, [Path(folder)])
    with server.app.test_request_context('/api/activate', method='POST'):
        assert server._work_dir_for(folder) == expected


def test_slow_original_reader_is_not_entered_by_timed_out_review_retry(tasks, monkeypatch):
    state = server.SESSIONS['a']; state.tycoon_ai = True
    entered = threading.Event()
    def slow(*args, **kwargs):
        entered.set()
        raise AssertionError('slow original reader should never be entered')
    monkeypatch.setattr(ratings, 'original_ratings', slow)
    for _ in range(2):
        response = server.app.test_client().get('/api/ai_review?job_id=a')
        assert response.status_code == 200  # Discard first response as a client timeout would.
    assert not entered.is_set()
    assert activate('a', 1).status_code == 200
    assert not server._TASK_OPERATIONS
