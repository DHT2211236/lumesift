import json

from PIL import Image
import pytest

from pic_selecter import grouper, photo_cache


@pytest.mark.parametrize("legacy", [False, True])
def test_tycoon_keeps_capture_metadata_when_using_preview(tmp_path, monkeypatch, legacy):
    monkeypatch.setattr(photo_cache, "ROOT", tmp_path / "cache")
    p = tmp_path / "source.jpg"
    exif = Image.Exif()
    exif[306] = "2026:09:26 12:34:56"
    exif[0x010F] = "Sony"
    exif[0x0110] = "ILCE-7RM5"
    Image.new("RGB", (2000, 1200), (80,100,150)).save(p, exif=exif)
    before = p.read_bytes()
    record = photo_cache.ensure(str(p))
    preview = photo_cache.image(str(p))
    assert not preview.getexif()
    preview.close()
    if legacy:
        record.pop("image_path", None)
        record.pop("source_metadata")
        (photo_cache.ROOT / (photo_cache.key(str(p)) + ".json")).write_text(json.dumps(record))
    info, error = grouper._process_one(str(p), engine="tycoon")
    assert error is None
    assert info.timestamp is not None
    assert info.exif_summary["camera"] == "Sony ILCE-7RM5"
    assert info.exif_summary["width"] == 2000
    assert p.read_bytes() == before
    assert photo_cache.lookup(str(p))["source_metadata"]["timestamp"] == info.timestamp
