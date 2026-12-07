import copy
import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest
from PIL import Image

import app
from pic_selecter import file_transfers as transfer, grouper, grouping_v23, photo_cache, scoring_ordinal, storage, task_parts, task_statistics


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("point", ["copy", "commit", "remove", "done"])
def test_transfer_resumes_each_interruption(tmp_path, monkeypatch, mode, point):
    monkeypatch.setattr(transfer, "_same_volume", lambda *a:False)
    src, dst = tmp_path / "a.jpg", tmp_path / "archive/a.jpg"
    src.write_bytes(b"photo" * 1000)
    original_write = transfer._write
    original_commit = transfer._exclusive_commit
    original_copy = transfer.shutil.copyfileobj
    def write(path, record, mode):
        if point == "remove" and record["stage"] == "committed":
            raise SystemExit("power loss before source removal")
        if point == "done" and record["stage"] == "done":
            raise SystemExit("power loss after source removal")
        original_write(path, record, mode)
    def commit(source, target):
        original_commit(source, target)
        if point == "commit":
            raise SystemExit("power loss after rename")
    def copying(source, target, *args):
        if point == "copy":
            target.write(b"half")
            raise SystemExit("power loss during copy")
        original_copy(source, target, *args)
    with monkeypatch.context() as patch:
        patch.setattr(transfer, "_write", write)
        patch.setattr(transfer, "_exclusive_commit", commit)
        patch.setattr(transfer.shutil, "copyfileobj", copying)
        with pytest.raises(SystemExit):
            transfer.transfer(src, dst, mode)
    assert src.exists() or dst.read_bytes() == b"photo" * 1000
    if point == "copy":
        assert not dst.exists()
    assert transfer.resume_target(src, dst.parent, mode) == dst
    transfer.transfer(src, dst, mode)
    assert dst.read_bytes() == b"photo" * 1000
    assert src.exists() == (mode == "copy")
    transfer.transfer(src, dst, mode)
    assert len(list(dst.parent.glob("*.jpg"))) == 1


def test_transfer_never_overwrites_late_collision(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.jpg", tmp_path / "out/a.jpg"
    src.write_bytes(b"original")
    commit = transfer._exclusive_commit
    def collide(source, target):
        target.write_bytes(b"user-file")
        commit(source, target)
    monkeypatch.setattr(transfer, "_exclusive_commit", collide)
    with pytest.raises(FileExistsError):
        transfer.transfer(src, dst, "move")
    assert src.read_bytes() == b"original" and dst.read_bytes() == b"user-file"


def test_same_volume_move_does_not_copy(tmp_path, monkeypatch):
    src, dst = tmp_path / "a.jpg", tmp_path / "out/a.jpg"
    src.write_bytes(b"original")
    monkeypatch.setattr(transfer.shutil,"copyfileobj",lambda *a:pytest.fail("same volume should rename"))
    transfer.transfer(src,dst,"move")
    assert dst.read_bytes() == b"original" and not src.exists()


def test_transfer_rejects_external_edits(tmp_path):
    src, dst = tmp_path / "a.jpg", tmp_path / "out/a.jpg"
    src.write_bytes(b"original")
    transfer.transfer(src, dst, "copy")
    dst.write_bytes(b"external")
    with pytest.raises(FileExistsError):
        transfer.transfer(src, dst, "copy")
    assert src.read_bytes() == b"original" and dst.read_bytes() == b"external"


def test_shared_volume_reservation_and_release(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: NS(free=storage.HEADROOM + 100))
    with storage.reserve(tmp_path, 60):
        with pytest.raises(OSError) as error:
            with storage.reserve(tmp_path, 50):
                pass
        assert error.value.errno == errno.ENOSPC
    assert not storage.RESERVED


@pytest.mark.parametrize("writer", ["app", "config"])
def test_disk_full_keeps_previous_json(tmp_path, monkeypatch, writer):
    from pic_selecter import llm_config
    path=tmp_path/"state.json";path.write_text('{"old":true}')
    monkeypatch.setattr(storage.shutil,"disk_usage",lambda _:NS(free=0))
    with pytest.raises(OSError) as exc:
        if writer == "app": app._atomic_json_write(path,dict(new=True))
        else: llm_config._write(path,dict(new=True),0o600)
    assert exc.value.errno == errno.ENOSPC and json.loads(path.read_text()) == dict(old=True)


def test_transfer_rejects_changes_during_copy(tmp_path, monkeypatch):
    src,dst=tmp_path/"a.jpg",tmp_path/"out/a.jpg";src.write_bytes(b"before")
    original=transfer.shutil.copyfileobj
    def changed(source,target,*args):
        original(source,target,*args)
        src.write_bytes(b"after")
    monkeypatch.setattr(transfer.shutil,"copyfileobj",changed)
    with pytest.raises(ValueError,match="校验失败"):
        transfer.transfer(src,dst,"copy")
    assert not dst.exists() and src.read_bytes() == b"after"


def test_registry_failure_is_explicit(monkeypatch):
    monkeypatch.setenv("PIC_SELECTER_NO_REGISTRY", "0")
    job = app.JobState(job_id="failure", folder="/qa", dry_run=True, worker_active=True)
    monkeypatch.setattr(app, "JOBS", {job.job_id: job})
    monkeypatch.setattr(app, "_atomic_json_write", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")))
    assert app.save_jobs_registry(force=True) is False
    assert job.autosave_status == "保存失败"
    with pytest.raises(OSError):
        app.save_jobs_registry(force=True, strict=True)


@pytest.mark.parametrize("base,headers", [("http://foreign.invalid:5073", {"Origin":"http://foreign.invalid:5073"}),
    ("http://127.0.0.1:6000", {}), ("http://localhost", {"Sec-Fetch-Site":"cross-site"}),
    ("http://localhost", {"Origin":"https://foreign.invalid"})])
def test_untrusted_browser_context_is_rejected(base, headers):
    assert app.app.test_client().get("/api/version", base_url=base, headers=headers).status_code == 403


def test_image_without_selected_scope_is_not_read(tmp_path, monkeypatch):
    path = tmp_path / "private.jpg"
    Image.new("RGB", (10,10)).save(path)
    for name, value in [("SESSION",None),("JOB",None),("JOBS",{}),("SESSIONS",{})]:
        monkeypatch.setattr(app,name,value)
    response = app.app.test_client().get("/api/image", query_string=dict(path=str(path)))
    assert response.headers["X-Image-Status"] == "failed"


def test_scan_error_is_not_silent(tmp_path, monkeypatch):
    def walk(*args, onerror, **kwargs):
        yield str(tmp_path), [], ["found.jpg"]
        onerror(PermissionError(errno.EACCES, "denied", str(tmp_path / "locked")))
    monkeypatch.setattr(grouper.os, "walk", walk)
    with pytest.raises(PermissionError):
        grouper.scan_folder(str(tmp_path))
    errors = []
    assert len(grouper.scan_folder(str(tmp_path), errors=errors)) == 1
    assert len(errors) == 1 and "locked" in errors[0]["path"]


def test_resource_probe_failure_runs_one_job():
    jobs = {str(i):NS(job_id=str(i), status="queued", worker_active=False) for i in range(2)}
    started = []
    queue = task_parts.PartQueue(jobs, lambda j:started.append(j.job_id), lambda:None,
                                lambda: (_ for _ in ()).throw(RuntimeError("probe unavailable")))
    queue.pending = list(jobs)
    queue.step()
    queue.local_finished("0"); queue.stagger_until = 0; queue.step()
    assert started == ["0"] and "不可用" in jobs["0"].label


def test_queue_does_not_start_unsaved_job():
    job=NS(job_id="one",status="queued",worker_active=False)
    started=[]
    queue=task_parts.PartQueue({"one":job},lambda j:started.append(j),lambda:False,
                              lambda:dict(available=10,memory=30,cpu=10))
    queue.pending=["one"];queue.step()
    assert not started and queue.pending == ["one"] and not queue.running and not job.worker_active


def test_statistics_cache_bounded_without_losing_database(monkeypatch):
    monkeypatch.setattr(task_statistics,"PHOTO_CACHE_LIMIT",2)
    for i in range(5):
        task_statistics.photo("bounded",str(i),dict(total_score=i,score_status="scored"))
    assert len(task_statistics.PHOTO_CACHE) == 2
    with task_statistics.connect(readonly=True) as db:
        assert db.execute("SELECT COUNT(*) FROM photos WHERE job='bounded'").fetchone()[0] == 5
    response=app.app.test_client().get("/api/statistics/photos?job_id=bounded&offset=2&limit=2").json
    assert response["total"] == 5 and len(response["photos"]) == 2


@pytest.mark.parametrize("available,expected", [(1*2**30,1),(3*2**30,2),(16*2**30,8)])
def test_decode_workers_follow_available_memory(monkeypatch,available,expected):
    import psutil
    monkeypatch.setattr(psutil,"virtual_memory",lambda:NS(available=available))
    assert grouper._memory_workers() == expected


def test_candidate_topk_equivalence_and_cancellation():
    rng = np.random.default_rng(13)
    vectors = np.concatenate((rng.normal(size=(50,16)), np.ones((5,16))))
    infos = [NS(path=str(i), dinov2=v, timestamp=None) for i,v in enumerate(vectors)]
    pairs, matrix = grouping_v23.candidates(infos, topk=4)
    expected = set()
    for a in range(len(infos)):
        similarity = matrix @ matrix[a]
        for b in [int(x) for x in np.argsort(-similarity, kind="stable") if x != a][:4]:
            if similarity[b] >= .55:
                expected.add(tuple(sorted((a,b))))
    assert pairs == sorted(expected)
    with pytest.raises(Exception, match="取消"):
        grouping_v23.candidates(infos, cancel_check=lambda:True)


def test_metadata_exception_closes_source(tmp_path, monkeypatch):
    path=tmp_path/"a.jpg"; Image.new("RGB",(10,10)).save(path)
    source=Image.open(path)
    monkeypatch.setattr(photo_cache,"ROOT",tmp_path/"cache")
    monkeypatch.setattr(grouper,"_load_image_for_analysis",lambda *a,**k:source)
    monkeypatch.setattr(grouper,"_read_exif_datetime",lambda *a:(_ for _ in ()).throw(ValueError("exif")))
    with pytest.raises(ValueError):
        photo_cache.ensure(str(path))
    assert source.fp is None


def test_optional_audit_failure_keeps_api_result(tmp_path, monkeypatch):
    path=tmp_path/"a.jpg"; Image.new("RGB",(10,10)).save(path)
    monkeypatch.setattr(scoring_ordinal.wire.judge,"_client",lambda:None)
    monkeypatch.setattr(scoring_ordinal.wire.judge,"_chat_once_request",lambda *a,**k:
        NS(choices=[NS(finish_reason="stop",message=NS(content='{"reason":"Visible","prediction":1,"confidence":0.6}'))]))
    monkeypatch.setattr(scoring_ordinal.wire,"atomic",lambda *a,**k:(_ for _ in ()).throw(OSError(errno.ENOSPC,"full")))
    result,_=scoring_ordinal.request([grouper.ImageInfo(path=str(path),phash="")],"qa",[dict(primary="general",profile_id="general")])
    assert next(iter(result.values()))["prediction"] == 1


def test_modern_grouping_requires_dino_in_fast_mode(tmp_path, monkeypatch):
    from dataclasses import asdict
    from pic_selecter import selection, vision
    path=tmp_path/"a.jpg"; Image.new("RGB",(10,10)).save(path)
    info=grouper.ImageInfo(path=str(path),phash="")
    config=selection.normalize(dict(grouping_protocol=grouping_v23.PROTOCOL),engine="fast")
    cached=asdict(info)
    cached["quality"]={"feature_cache":dict(version="local-features-2",expert=False,face=True,aesthetic=False)}
    monkeypatch.setattr(photo_cache,"lookup",lambda *a,**k:dict(info=cached))
    calls=[]
    def enrich(value, config, *, expert):
        calls.append(expert)
        value.dinov2=[1.,0.]
        value.quality = {}
        return value
    monkeypatch.setattr(vision,"enrich_isolated",enrich)
    monkeypatch.setattr(photo_cache,"ensure",lambda *a,**k:None)
    selection.enrich(info,config,expert=False)
    assert calls == [True] and info.dinov2 == [1.,0.]
