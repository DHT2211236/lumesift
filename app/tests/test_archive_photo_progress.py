"""归档受阻页按张计数与目标盘状态（第 6 轮）。只读计算，不移动文件。"""
import os
import app as server


def session(tmp_path, mode="move", archive_root=None, groups=()):
    state = server.SessionState(folder=str(tmp_path / "photos"), job_id="arch", dry_run=False, mode=mode, groups=list(groups))
    state.archive_root = str(archive_root) if archive_root is not None else ""
    return state


def group(winner, losers=(), extra=(), finished=True, log=()):
    g = server.GroupState(images=[winner, *losers, *extra], winner=winner, losers=list(losers),
                          extra_winners=list(extra), finished=finished)
    g.move_log = [dict(entry) for entry in log]
    return g


def test_counts_only_photos_apply_group_archives_and_ignores_restored(tmp_path):
    g1 = group("/p/a.jpg", ["/p/b.jpg", "/p/c.jpg"], log=[
        {"src": "/p/a.jpg", "dst": "/out/5/a.jpg", "kind": "winner"},
        {"src": "/p/a.ARW", "dst": "/out/5/a.ARW", "kind": "companion"},   # 配对文件不另计
        {"src": "/p/b.jpg", "dst": "/out/0/b.jpg", "kind": "loser", "undo_status": "restored"}])
    g2 = group("/p/d.jpg", extra=["/p/e.jpg"], log=[{"src": "/p/e.jpg", "dst": "/out/5/e.jpg", "kind": "winner"}])
    unfinished = group("/p/f.jpg", ["/p/g.jpg"], finished=False)
    state = session(tmp_path, groups=[g1, g2, unfinished])
    assert server._archive_photo_progress(state) == {"total": 5, "done": 2}


def test_moved_paths_match_by_destination_too(tmp_path):
    g = group("/out/5/a.jpg", log=[{"src": "/p/a.jpg", "dst": "/out/5/a.jpg", "kind": "winner"}])
    assert server._archive_photo_progress(session(tmp_path, groups=[g])) == {"total": 1, "done": 1}


def test_not_reported_for_rate_dry_run_or_deep_mode(tmp_path):
    assert server._archive_photo_progress(session(tmp_path, mode="rate")) is None
    dry = session(tmp_path); dry.dry_run = True
    assert server._archive_photo_progress(dry) is None
    deep = session(tmp_path); deep.tycoon_ai = True
    assert server._archive_photo_progress(deep) is None


def test_target_state_writable_missing_volume_and_not_writable(tmp_path):
    out = tmp_path / "out"; out.mkdir()
    assert server._archive_target_state(session(tmp_path, archive_root=out)) == "writable"
    assert server._archive_target_state(session(tmp_path, archive_root="/Volumes/不存在的归档盘-lumesift/2026")) == "missing"
    assert server._archive_target_state(session(tmp_path, archive_root=out / "new" / "sub")) == "writable"  # 父目录可写，尚未创建
    locked = tmp_path / "locked"; locked.mkdir(); os.chmod(locked, 0o500)
    try:
        if os.geteuid() != 0:
            assert server._archive_target_state(session(tmp_path, archive_root=locked)) == "not_writable"
    finally:
        os.chmod(locked, 0o700)
    assert not (out / "new").exists()  # 只读检查，不创建目录
