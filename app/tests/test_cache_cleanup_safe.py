"""清理只操作隔离目录，包含共享模型、断点保护和失败项重试。"""
import os

import pytest

import app
from pic_selecter import cache_cleanup, photo_cache
from test_cache_supplement import HEADERS, isolated, photos, job_for, cache_infos


def put(path, payload=b"cache"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def clean(env, *, models=False, retry_paths=None):
    plan = env.client.get("/api/cache", query_string={"include_models": int(models)}).json
    body = dict(confirm=True, revision=plan["revision"], include_models=models)
    if retry_paths is not None:
        body["retry_paths"] = retry_paths
    return env.client.post("/api/cache", json=body, headers=HEADERS)


def test_pending_task_keeps_all_shared_analysis_but_clears_temporary_files(isolated):
    folder, infos = photos(isolated)
    job_for(folder, infos)
    cache_infos(folder, infos)
    protected = [put(isolated.data / name / "saved.bin") for name in
                 ("scores", "evaluation_cache", "local_features", "local_matches", "local_picks")]
    protected.append(put(isolated.data / "work" / "old-task" / "_shiguang2" / "thumbs" / "photo.jpg"))
    temporary = put(isolated.data / "tmp" / "old.tmp")
    folder.rename(isolated.base / "offline")
    plan = isolated.client.get("/api/cache").json
    assert plan["analysis_preserved"] and plan["offline_tasks"] == 1
    assert plan["preserved_bytes"] > 0
    reply = clean(isolated)
    assert reply.status_code == 200 and reply.json["ok"], reply.json
    assert not temporary.exists()
    assert all(path.exists() for path in protected)
    assert photo_cache.lookup(infos[0].path)


def test_completed_tasks_release_analysis_and_default_keeps_both_model_roots(isolated):
    folder, infos = photos(isolated)
    job_for(folder, infos, "done")
    cache_infos(folder, infos)
    score = put(isolated.data / "scores" / "result.json")
    models = [put(isolated.project / "models" / "vision.bin"),
              put(isolated.project / "var" / "local_models" / "FGAesQ.pt")]
    plan = isolated.client.get("/api/cache").json
    assert not plan["analysis_preserved"]
    assert plan["preserved_bytes"] == sum(p.stat().st_size for p in models)
    result = clean(isolated)
    assert result.json["ok"] and not score.exists()
    assert not photo_cache.lookup(infos[0].path)
    assert all(p.exists() for p in models)


def test_opt_in_models_cleans_owned_weights_and_preserves_shared_models_and_tokens(isolated):
    shared = isolated.base / "shared"
    shared_weight = put(shared / "common.bin")
    (isolated.project / "models").symlink_to(shared, target_is_directory=True)
    owned = put(isolated.project / "var" / "local_models" / "FGAesQ.pt")
    reply = clean(isolated, models=True)
    assert reply.json["ok"] and not reply.json["errors"]
    assert owned.exists() is False and shared_weight.read_bytes() == b"cache"
    assert (isolated.project / "models").is_symlink()
    assert any("共享" in item for item in reply.json["notices"])
    # 独占模型目录中的身份凭据不属于模型权重。
    (isolated.project / "models").unlink()
    token = put(isolated.project / "models" / "huggingface" / "token", b"private")
    weight = put(isolated.project / "models" / "huggingface" / "weights.bin")
    assert clean(isolated, models=True).json["ok"]
    assert token.read_bytes() == b"private" and not weight.exists()


def test_retry_deletes_only_failed_files_and_never_new_cache_or_user_files(isolated, monkeypatch):
    failed = put(isolated.data / "tmp" / "failed.tmp")
    first = put(isolated.data / "tmp" / "first.tmp")
    real_unlink = os.unlink
    def deny(path, *args, **kwargs):
        if path == failed.name:
            raise PermissionError("test lock")
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(cache_cleanup.os, "unlink", deny)
    result = clean(isolated)
    assert not result.json["ok"] and result.json["failed_paths"] == [str(failed)]
    assert not first.exists() and failed.exists() and not app._CACHE_CLEANING
    monkeypatch.setattr(cache_cleanup.os, "unlink", real_unlink)
    new = put(isolated.data / "tmp" / "new.tmp")
    original = put(isolated.base / "original.jpg")
    result = clean(isolated, retry_paths=[str(failed), str(original)])
    assert result.json["ok"] and not failed.exists()
    assert new.exists() and original.exists()


def test_task_or_model_policy_change_invalidates_confirmation(isolated):
    cached = put(isolated.data / "analysis_previews" / "saved.jpg")
    plan = isolated.client.get("/api/cache").json
    folder, infos = photos(isolated)
    job_for(folder, infos)
    reply = isolated.client.post("/api/cache", json=dict(confirm=True, revision=plan["revision"]), headers=HEADERS)
    assert reply.status_code == 409 and cached.exists()
    plan = isolated.client.get("/api/cache").json
    reply = isolated.client.post("/api/cache", json=dict(confirm=True, revision=plan["revision"], include_models=True), headers=HEADERS)
    assert reply.status_code == 409 and cached.exists()


@pytest.mark.parametrize("invalid", [{"include_models":"yes"}, {"include_rating_backups":"yes"}, {"retry_paths":"all"}, {"retry_paths":[1]}])
def test_invalid_cleanup_options_never_delete(isolated, invalid):
    cached = put(isolated.data / "tmp" / "saved.tmp")
    plan = isolated.client.get("/api/cache").json
    reply = isolated.client.post("/api/cache", json=dict(confirm=True, revision=plan["revision"], **invalid), headers=HEADERS)
    assert reply.status_code == 400 and cached.exists()


def test_rating_backups_are_preserved_by_default_and_require_a_new_confirmation(isolated):
    backup = put(isolated.data / "rating_backups" / "operation" / "0", b"original bytes")
    original = put(isolated.base / "photo.jpg", b"rated photo")
    default = isolated.client.get("/api/cache").json
    assert any(row["name"] == "写星撤销备份" for row in default["preserved_categories"])
    assert clean(isolated).json["ok"] and backup.exists()
    refused = isolated.client.post("/api/cache", json=dict(confirm=True, revision=default["revision"],
                                    include_rating_backups=True), headers=HEADERS)
    assert refused.status_code == 409 and backup.exists()
    plan = isolated.client.get("/api/cache?include_rating_backups=1").json
    assert any(row["name"] == "写星撤销备份" for row in plan["categories"])
    result = isolated.client.post("/api/cache", json=dict(confirm=True, revision=plan["revision"],
                                  include_rating_backups=True), headers=HEADERS)
    assert result.json["ok"] and not backup.exists()
    assert original.read_bytes() == b"rated photo"


def test_backup_cleanup_respects_links_and_running_task_guard(isolated):
    shared = isolated.base / "external"
    backup = put(shared / "original.raw")
    (isolated.data / "rating_backups").symlink_to(shared, target_is_directory=True)
    plan = isolated.client.get("/api/cache?include_rating_backups=1").json
    assert not plan["bytes"] and plan["notices"]
    folder, infos = photos(isolated)
    job_for(folder, infos, "grouping")
    result = isolated.client.post("/api/cache", json=dict(confirm=True, revision=plan["revision"],
                                  include_rating_backups=True), headers=HEADERS)
    assert result.status_code == 409 and backup.read_bytes() == b"cache"


def test_cleared_backup_rejects_undo_and_never_modifies_current_photo(isolated, monkeypatch):
    from types import SimpleNamespace
    from pic_selecter import rating_decisions_v2 as ratings
    original = put(isolated.base / "photo.jpg", b"current photo")
    backup = put(isolated.data / "rating_backups" / "operation" / "0", b"previous photo")
    path = str(original)
    record = dict(status="written", photo_id="test", backups=[dict(path=path, backup=str(backup),
                  exists=True, before_hash=ratings.identity(backup), after_hash=ratings.identity(original))])
    group = app.GroupState(images=[path], rating_writes={path:record})
    assert ratings.view(group, path)["can_undo_rating"]
    plan = cache_cleanup.inventory(isolated.data, isolated.project, include_rating_backups=True)
    assert not cache_cleanup.clear(plan)["errors"]
    # Saved review projections do no disk I/O; real undo checks the missing backup.
    assert ratings.view(group, path)["can_undo_rating"]
    assert ratings.can_undo(record) is False
    monkeypatch.setattr(ratings, "assert_no_legacy_conflict", lambda *_: None)
    result = ratings.undo(SimpleNamespace(folder=str(isolated.base),groups=[group]), lambda *_: None)
    assert not result["restored"] and "备份已清理或缺失" in result["failed"][0]["reason"]
    assert original.read_bytes() == b"current photo" and record["status"] == "written"


def test_rating_backup_query_option_is_strict(isolated):
    assert isolated.client.get("/api/cache?include_rating_backups=yes").status_code == 400
