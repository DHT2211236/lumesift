"""Rating-only undo, using isolated generated files and no photo/XMP backups."""
import copy
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PIL import Image

import app
from pic_selecter import rater, rating_decisions_v2 as ratings
from test_rating_preferences import score


def task(tmp_path, monkeypatch, names):
    folder = tmp_path / "photos"
    folder.mkdir()
    paths = []
    for name in names:
        p = folder / name
        if p.suffix.lower() in {".jpg", ".png"}:
            Image.new("RGB", (60, 40), "blue").save(p)
        else:
            p.write_bytes(b"unchanged-source" * 1000)
        paths.append(str(p))
    group = app.GroupState(images=[paths[0]], ai_scores={paths[0]: score(1)})
    state = app.SessionState(folder=str(folder), mode="rate", dry_run=False, tycoon_ai=True,
                             companions={paths[0]: paths[1:]}, groups=[group])
    monkeypatch.setattr(ratings, "DATA", tmp_path / "data")
    return state, group, paths


def write(state, group, path, policy="use_ai", save=lambda state: None):
    ratings.accept(state, policy, [])
    return ratings.write(state, save, {ratings.photo_id(path): group.rating_decisions[path]["version"]})


@pytest.mark.parametrize("existing", [False, True])
def test_raw_hif_share_one_rating_journal_and_no_backup(tmp_path, monkeypatch, existing):
    from pic_selecter import grouper
    monkeypatch.setattr(grouper, '_same_photo_preview', lambda *args: True)
    state, group, paths = task(tmp_path, monkeypatch, ["pair.HIF", "pair.ARW"])
    originals = {p: Path(p).read_bytes() for p in paths}
    sidecar = Path(paths[0]).with_suffix(".xmp")
    previous = rater.xmp_packet(2).encode() if existing else None
    if previous:
        sidecar.write_bytes(previous)
    assert not write(state, group, paths[0])["failed"]
    record = group.rating_writes[paths[0]]
    assert record["backups"] == [] and record["undo_kind"] == "rating_fields_v1"
    assert len(record["rating_fields"]) == 1
    assert record["rating_fields"][0]["path"] == str(sidecar)
    assert [ratings.read_rating(p) for p in paths] == [4, 4]
    assert {p: Path(p).read_bytes() for p in paths} == originals
    assert not (ratings.DATA / "rating_backups").exists()
    assert ratings.can_undo(record)
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert rater.read_rating(paths[0]) == (2 if existing else None)
    assert sidecar.exists() is existing
    assert {p: Path(p).read_bytes() for p in paths} == originals


@pytest.mark.parametrize("extension", ["jpg", "png"])
def test_embedded_writes_restore_rating_and_pixels_without_backups(tmp_path, monkeypatch, extension):
    state, group, paths = task(tmp_path, monkeypatch, [f"photo.{extension}"])
    original = Path(paths[0]).read_bytes()
    with Image.open(paths[0]) as image:
        pixels = image.tobytes()
    assert not write(state, group, paths[0])["failed"]
    assert group.rating_writes[paths[0]]["backups"] == []
    assert not (ratings.DATA / "rating_backups").exists()
    assert Path(paths[0]).read_bytes() != original
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert rater.read_rating(paths[0]) is None
    with Image.open(paths[0]) as image:
        assert image.tobytes() == pixels


def test_jpeg_fallback_restores_existing_sidecar_and_image(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["photo.jpg"])
    original = Path(paths[0]).read_bytes()
    sidecar = Path(paths[0]).with_suffix(".xmp")
    previous = rater.xmp_packet(1).encode()
    sidecar.write_bytes(previous)
    monkeypatch.setattr(rater, "_verify_still_image", lambda *args: False)
    assert not write(state, group, paths[0])["failed"]
    assert Path(paths[0]).read_bytes() == original
    assert rater.read_rating(paths[0]) == 4
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert rater.read_rating(paths[0]) == 1 and Path(paths[0]).read_bytes() == original


def test_protected_originals_make_no_backup_and_remain_undoable(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["photo.jpg"])
    rater.write_rating(paths[0], 5)
    original = Path(paths[0]).read_bytes()
    assert not write(state, group, paths[0], "preserve_manual")["failed"]
    assert not (ratings.DATA / "rating_backups").exists()
    assert ratings.can_undo(group.rating_writes[paths[0]])
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert Path(paths[0]).read_bytes() == original


def test_external_sidecar_edit_is_never_overwritten_by_undo(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["photo.ARW"])
    assert not write(state, group, paths[0])["failed"]
    sidecar = Path(paths[0]).with_suffix(".xmp")
    sidecar.write_bytes(b"edited-in-another-app")
    assert ratings.undo(state, lambda state: None)["failed"]
    assert sidecar.read_bytes() == b"edited-in-another-app"


def test_write_journal_failure_cannot_modify_a_photo(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["photo.ARW"])
    original = Path(paths[0]).read_bytes()
    def fail(state):
        raise OSError("journal disk full")
    with pytest.raises(OSError, match="journal disk full"):
        write(state, group, paths[0], save=fail)
    assert not Path(paths[0]).with_suffix(".xmp").exists()
    assert Path(paths[0]).read_bytes() == original


def test_legacy_full_raw_backup_can_still_restore_exact_bytes(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["photo.ARW"])
    assert not write(state, group, paths[0])["failed"]
    original = Path(paths[0]).read_bytes()
    backup = tmp_path / "legacy-original"
    backup.write_bytes(original)
    side = Path(paths[0]).with_suffix(".xmp")
    group.rating_writes[paths[0]] = dict(status="written", photo_id=ratings.photo_id(paths[0]),
        backups=[dict(path=paths[0], exists=True, backup=str(backup), before_hash=ratings.identity(paths[0]),
                      after_hash=ratings.identity(paths[0])),
                 dict(path=str(side), exists=False, before_hash=None, after_hash=ratings.identity(side))])
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert Path(paths[0]).read_bytes() == original


@pytest.mark.parametrize("extension", ["jpg", "png", "ARW"])
@pytest.mark.parametrize("previous", [None, 0, 2, 5])
def test_all_original_star_values_and_unrelated_metadata_survive(tmp_path, monkeypatch, extension, previous):
    state, group, paths = task(tmp_path, monkeypatch, [f"photo.{extension}"])
    packet = rater.xmp_packet(previous or 0).encode()
    if previous is None:
        packet = rater._set_packet_fields(packet, {"xmp": None, "microsoft": None})
    root = ET.fromstring(packet)
    description = root.find(".//{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Description")
    description.set("{http://purl.org/dc/elements/1.1/}title", "Keep my edits")
    description.set("{http://ns.adobe.com/camera-raw-settings/1.0/}Exposure2012", "0.75")
    packet = ET.tostring(root)
    target = Path(paths[0])
    if extension == "jpg":
        target.write_bytes(rater._jpeg_embed(target.read_bytes(), packet))
    elif extension == "png":
        target.write_bytes(rater._png_embed(target.read_bytes(), packet))
    else:
        target = target.with_suffix(".xmp")
        target.write_bytes(packet)
    monkeypatch.setattr(ratings.shutil, "copy2", lambda *a, **kw: pytest.fail("No undo file copies allowed"))
    assert not write(state, group, paths[0])["failed"]
    record = group.rating_writes[paths[0]]
    assert "Keep my edits" not in json.dumps(record) and not record["backups"]
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert rater.read_rating(paths[0]) == previous
    raw = target.read_bytes()
    packet = rater._jpeg_extract_xmp(raw) if extension == "jpg" else rater._png_extract_xmp(raw) if extension == "png" else raw
    description = ET.fromstring(packet).find(".//{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Description")
    assert description.get("{http://purl.org/dc/elements/1.1/}title") == "Keep my edits"
    assert description.get("{http://ns.adobe.com/camera-raw-settings/1.0/}Exposure2012") == "0.75"


def test_raw_jpeg_restore_different_embedded_and_shared_sidecar_ratings(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["pair.jpg", "pair.ARW"])
    rater.write_rating(paths[0], 5)
    rater.write_rating(paths[1], 2)
    assert not write(state, group, paths[0])["failed"]
    assert [rater.read_rating(p) for p in paths] == [4, 4]
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert [rater.read_rating(p) for p in paths] == [5, 2]


@pytest.mark.parametrize("extension", ["jpg", "ARW"])
def test_interrupted_write_can_undo_from_persisted_rating_only_log(tmp_path, monkeypatch, extension):
    state, group, paths = task(tmp_path, monkeypatch, [f"photo.{extension}"])
    rater.write_rating(paths[0], 2)
    persisted = []
    def save(state):
        persisted.append(copy.deepcopy(group.rating_writes))
    assert not write(state, group, paths[0], save=save)["failed"]
    group.rating_writes = json.loads(json.dumps(persisted[0]))
    assert group.rating_writes[paths[0]]["status"] == "writing"
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert rater.read_rating(paths[0]) == 2


def test_interrupted_undo_is_idempotent_after_log_save_failure(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["photo.jpg"])
    rater.write_rating(paths[0], 2)
    assert not write(state, group, paths[0])["failed"]
    persisted = []
    def save(state):
        if group.rating_writes[paths[0]]["status"] == "undone":
            raise OSError("interrupted after restoring rating")
        persisted.append(copy.deepcopy(group.rating_writes))
    assert ratings.undo(state, save)["failed"]
    assert rater.read_rating(paths[0]) == 2
    group.rating_writes = json.loads(json.dumps(persisted[-1]))
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert rater.read_rating(paths[0]) == 2


def test_legacy_unrated_restore_keeps_existing_other_metadata(tmp_path):
    original = tmp_path / "photo.ARW"
    original.write_bytes(b"original RAW")
    side = original.with_suffix(".xmp")
    side.write_text(rater.xmp_packet(4).replace('rdf:about=""', 'rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/" dc:title="preserve"'))
    assert rater.restore_rating(original, None) is None
    assert rater.read_rating(original) is None and b"preserve" in side.read_bytes()


def test_alternative_prefix_and_element_rating_are_supported(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["photo.ARW"])
    side = Path(paths[0]).with_suffix(".xmp")
    side.write_text('''<x:xmpmeta xmlns:x="adobe:ns:meta/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:adobe="http://ns.adobe.com/xap/1.0/"><rdf:RDF><rdf:Description><adobe:Rating>2</adobe:Rating></rdf:Description></rdf:RDF></x:xmpmeta>''')
    assert not write(state, group, paths[0])["failed"]
    assert rater.read_rating(paths[0]) == 4
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert rater.read_rating(paths[0]) == 2


def test_jpeg_legacy_short_app1_length_is_read_and_rewritten_safely(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["photo.jpg"])
    p = Path(paths[0])
    packet = rater.xmp_packet(2).encode()
    payload = rater._XMP_APP1_HEADER + packet
    data = p.read_bytes()
    p.write_bytes(data[:2] + b"\xff\xe1" + len(payload).to_bytes(2, "big") + payload + data[2:])
    pixels = Image.open(p).tobytes()
    assert rater.read_rating(p) == 2
    assert not write(state, group, paths[0])["failed"]
    for marker, start, end in rater._jpeg_iter_segments(p.read_bytes()):
        assert end - start == int.from_bytes(p.read_bytes()[start + 2:start + 4], "big") + 2
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert rater.read_rating(p) == 2 and Image.open(p).tobytes() == pixels


def test_rating_only_log_survives_cache_cleanup_and_reload(tmp_path, monkeypatch):
    from pic_selecter import cache_cleanup
    state, group, paths = task(tmp_path, monkeypatch, ["photo.png"])
    journal = ratings.DATA / "work" / "photos" / "_shiguang2" / "state.json"
    journal.parent.mkdir(parents=True)
    def save(state):
        journal.write_text(json.dumps(group.rating_writes))
    assert not write(state, group, paths[0], save=save)["failed"]
    before = journal.read_bytes()
    plan = cache_cleanup.inventory(ratings.DATA, tmp_path / "project", include_rating_backups=True)
    assert not cache_cleanup.clear(plan)["errors"] and journal.read_bytes() == before
    group.rating_writes = json.loads(before)
    assert not ratings.undo(state, save)["failed"]
    assert rater.read_rating(paths[0]) is None


def test_partial_companion_write_can_restore_each_original_rating(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["pair.jpg", "pair.ARW"])
    rater.write_rating(paths[0], 5)
    rater.write_rating(paths[1], 2)
    real_write = ratings.write_rating
    def fail_companion(path, rating):
        return ("simulated write interruption", 2) if path == paths[1] else real_write(path, rating)
    monkeypatch.setattr(ratings, "write_rating", fail_companion)
    assert write(state, group, paths[0])["failed"]
    assert [rater.read_rating(p) for p in paths] == [4, 2]
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert [rater.read_rating(p) for p in paths] == [5, 2]


def test_offline_disk_cannot_be_mistaken_for_already_restored_unrated_photo(tmp_path, monkeypatch):
    state, group, paths = task(tmp_path, monkeypatch, ["photo.ARW"])
    assert not write(state, group, paths[0])["failed"]
    folder = Path(state.folder)
    offline = folder.with_name("offline-photos")
    folder.rename(offline)
    result = ratings.undo(state, lambda state: None)
    assert result["failed"] and "磁盘离线" in result["failed"][0]["reason"]
    assert group.rating_writes[paths[0]]["status"] == "written"
    offline.rename(folder)
    assert rater.read_rating(paths[0]) == 4
    assert not ratings.undo(state, lambda state: None)["failed"]
    assert rater.read_rating(paths[0]) is None


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_raw_hif_archive_and_reopen_preserve_originals(tmp_path, monkeypatch, mode):
    state, group, paths = task(tmp_path, monkeypatch, ["pair.HIF", "pair.ARW"])
    state.mode = mode
    state.selection_config = {"archive_layout": "levels_0123"}
    before = {p: Path(p).read_bytes() for p in paths}
    monkeypatch.setattr(app, "save_state", lambda state: None)
    monkeypatch.setattr(app, "_work_dir_for", lambda folder: tmp_path / "output")
    ratings.accept(state, "use_ai", [])
    result = app._apply_scored_group(group, state)
    assert not result["failed"] and len(result["archived"]) == 1
    archived = Path(result["archived"][0]["to"])
    assert rater.read_rating(archived) == 4
    assert archived.with_suffix(".ARW").is_file()
    assert not app.reopen_group(group, state.folder, mode, state)["failed"]
    if mode == "move":
        assert not ratings.undo(state, lambda state: None)["failed"]
    assert {p: Path(p).read_bytes() for p in paths} == before
    assert not Path(paths[0]).with_suffix(".xmp").exists()
