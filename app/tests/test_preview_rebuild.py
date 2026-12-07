"""R20：旧任务预览缓存永久丢失时，只有「重试」才核对原片身份并安全补建；不改原片、不重新评级。"""
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import app as server
from pic_selecter import photo_cache


@pytest.fixture
def owned(tmp_path, monkeypatch):
    monkeypatch.setattr(photo_cache, "ROOT", tmp_path / "previews")
    monkeypatch.setattr(server, "DATA", tmp_path / "data")
    folder = tmp_path / "photos"
    folder.mkdir()
    path = folder / "_DSF0001.JPG"
    Image.new("RGB", (900, 600), (40, 90, 160)).save(path, quality=90)
    job = SimpleNamespace(input_manifest=[server._input_record(str(path))])
    monkeypatch.setattr(server, "JOBS", {"old-task": job})
    monkeypatch.setattr(server, "SESSIONS", {})
    monkeypatch.setattr(server, "SESSION", None)
    snapshot = ("old-task", (), {str(path): (str(path), "content", None, "old-task")})
    return SimpleNamespace(path=path, job=job, snapshot=snapshot, digest=lambda: hashlib.sha256(path.read_bytes()).hexdigest())


def fetch(owned, rebuild):
    with server.app.test_request_context("/api/image"):
        response = server._saved_review_image(owned.snapshot, str(owned.path), rebuild)
        response.direct_passthrough = False
        return response.status_code, dict(response.headers), response.get_data()


def test_passive_load_never_reads_the_original(owned, monkeypatch):
    monkeypatch.setattr(photo_cache, "ensure", lambda *a, **k: pytest.fail("被动加载不得读原片补建"))
    status, headers, _ = fetch(owned, False)
    assert headers["X-Image-Status"] == "failed" and "X-Image-Reason" not in headers


def test_retry_rebuilds_after_manifest_identity_check(owned):
    before = owned.digest()
    status, headers, body = fetch(owned, True)
    assert status == 200 and headers.get("X-Image-Rebuilt") == "1"
    assert headers["Content-Type"] == "image/jpeg" and body[:2] == b"\xff\xd8"
    assert owned.digest() == before, "原片不得改动"
    assert list(photo_cache.ROOT.glob("*.json")), "补建结果走预览缓存的原子流程"
    # 补建后，普通加载直接命中缓存，不再读原片。
    status, headers, _ = fetch(owned, False)
    assert status == 200 and "X-Image-Status" not in headers


def test_changed_original_is_not_used(owned):
    Image.new("RGB", (900, 600), (200, 20, 20)).save(owned.path, quality=60)
    status, headers, _ = fetch(owned, True)
    assert headers["X-Image-Status"] == "failed" and headers["X-Image-Reason"] == "changed"
    assert not photo_cache.ROOT.exists() or not list(photo_cache.ROOT.glob("*.jpg"))


def test_offline_original_reports_offline(owned):
    owned.path.rename(owned.path.with_name("moved.JPG"))
    _, headers, _ = fetch(owned, True)
    assert headers["X-Image-Reason"] == "offline"


def test_missing_identity_record_refuses(owned):
    owned.job.input_manifest = []
    _, headers, _ = fetch(owned, True)
    assert headers["X-Image-Reason"] == "unverified"
    owned.job.input_manifest = [{"path": str(owned.path), "size": None, "mtime_ns": None}]
    _, headers, _ = fetch(owned, True)
    assert headers["X-Image-Reason"] == "unverified"


@pytest.mark.parametrize("swap", [False, True])
def test_index_fingerprint_guards_same_size_and_mtime_swap(owned, swap):
    record = photo_cache.ensure(str(owned.path), [], folder=str(owned.path.parent), file_check_mode="content")
    Path(record["image_path"]).unlink()  # 缓存图片丢失，索引仍在
    if swap:
        st = owned.path.stat()
        data = bytearray(owned.path.read_bytes())
        data[-3] ^= 0xFF  # 同样大小的不同内容
        owned.path.write_bytes(bytes(data))
        os.utime(owned.path, ns=(st.st_atime_ns, st.st_mtime_ns))
    _, headers, _ = fetch(owned, True)
    if swap:
        assert headers["X-Image-Reason"] == "changed"
    else:
        assert headers.get("X-Image-Rebuilt") == "1"
        index = json.loads(next(photo_cache.ROOT.glob("*.json")).read_text())
        assert (photo_cache.ROOT / index["image"]).is_file()
