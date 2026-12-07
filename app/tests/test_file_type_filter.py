"""文件类型筛选（JPG / HIF / RAW 多选）+ RAW+JPG/HIF 只上成片 的端到端测试。

覆盖：
1. normalize_file_types / allowed_exts_for 的兜底与归一化
2. scan_folder 按类型过滤
3. prefer_preview 时 primary 从 RAW 换成 JPG/HIF，RAW 降级为伴随文件
4. 打星时 primary 与 companion 两个文件都写入同一星级
"""

from __future__ import annotations

import io
import shutil
import tempfile
from pathlib import Path

from PIL import Image

from pic_selecter import grouper
from pic_selecter.rater import read_rating, write_rating


def _mk_jpeg(path: Path, color=(200, 60, 60), size=(64, 48)) -> Path:
    img = Image.new("RGB", size, color)
    img.save(path, "JPEG", quality=90)
    return path


def _mk_png(path: Path, color=(60, 200, 120), size=(64, 48)) -> Path:
    Image.new("RGB", size, color).save(path, "PNG")
    return path


def _mk_fake(path: Path, payload: bytes = b"\x00" * 512) -> Path:
    """伪造 RAW/HIF（scan_folder 只看扩展名，不需要真能解码）。"""
    path.write_bytes(payload)
    return path


def _names(pairs) -> list[tuple[str, list[str]]]:
    return [(Path(p).name, sorted(Path(c).name for c in comps)) for p, comps in pairs]


def test_scan_filter_and_prefer_preview(monkeypatch):
    monkeypatch.setattr(grouper, '_same_photo_preview', lambda *args: True)
    tmp = Path(tempfile.mkdtemp(prefix="pianke_ft_"))
    try:
        # A: RAW+JPG 双拍；B: 只有 HIF；C: 只有 RAW；D: PNG；E: RAW+HIF+JPG
        _mk_fake(tmp / "A.RAF")
        _mk_jpeg(tmp / "A.jpg")
        _mk_fake(tmp / "B.HIF")
        _mk_fake(tmp / "C.NEF")
        _mk_png(tmp / "D.png")
        _mk_fake(tmp / "E.RAF")
        _mk_fake(tmp / "E.HIF")
        _mk_jpeg(tmp / "E.jpg")

        # --- 1. 默认全选，RAW/HIF 配对始终只分析 HIF ---
        got = _names(grouper.scan_folder(str(tmp)))
        assert got == [
            ("A.RAF", ["A.jpg"]),
            ("B.HIF", []),
            ("C.NEF", []),
            ("D.png", []),
            ("E.HIF", ["E.RAF", "E.jpg"]),
        ], got

        # --- 2. prefer_preview：JPG/HIF 上擂台，RAW 变伴随 ---
        got = _names(grouper.scan_folder(str(tmp), prefer_preview=True))
        assert got == [
            ("A.jpg", ["A.RAF"]),
            ("B.HIF", []),
            ("C.NEF", []),                      # 只有 RAW → 仍是 primary
            ("D.png", []),
            ("E.HIF", ["E.RAF", "E.jpg"]),      # HIF 配对规则不受旧偏好影响
        ], got

        # --- 3. 只勾 JPG ---
        got = _names(grouper.scan_folder(str(tmp), file_types=["jpg"]))
        assert got == [("A.jpg", []), ("D.png", []), ("E.jpg", [])], got

        # --- 4. 只勾 HIF ---
        got = _names(grouper.scan_folder(str(tmp), file_types=["hif"]))
        assert got == [("B.HIF", []), ("D.png", []), ("E.HIF", [])], got

        # --- 5. 只勾 RAW ---
        got = _names(grouper.scan_folder(str(tmp), file_types=["raw"]))
        assert got == [("A.RAF", []), ("C.NEF", []), ("D.png", []), ("E.RAF", [])], got

        # --- 6. 非法值兜底为全选 ---
        assert grouper.normalize_file_types([]) == ("jpg", "hif", "raw")
        assert grouper.normalize_file_types(["nope"]) == ("jpg", "hif", "raw")
        assert grouper.normalize_file_types("JPG, raw") == ("jpg", "raw")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_scan_recursive_switch_and_archive_exclusion():
    tmp = Path(tempfile.mkdtemp(prefix="pianke_recursive_"))
    try:
        _mk_jpeg(tmp / "root.jpg")
        nested = tmp / "date" / "portrait"
        nested.mkdir(parents=True)
        _mk_jpeg(nested / "nested.jpg")
        hidden = tmp / ".hidden"
        hidden.mkdir()
        _mk_jpeg(hidden / "hidden.jpg")
        for dirname in ("winners", "losers", "_pic_selecter"):
            out = tmp / dirname
            out.mkdir()
            _mk_jpeg(out / "archived.jpg")

        # Names alone do not prove ownership: these user directories must remain inputs.
        assert {str(Path(p).relative_to(tmp)) for p, _ in grouper.scan_folder(str(tmp))} == {
            "root.jpg", "date/portrait/nested.jpg", "winners/archived.jpg",
            "losers/archived.jpg", "_pic_selecter/archived.jpg"}
        assert [Path(p).name for p, _ in grouper.scan_folder(str(tmp), recursive=False)] == ["root.jpg"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_verified_raw_preview_pairing_and_priority(monkeypatch):
    info = grouper.ImageInfo(path="A.jpg", phash="0", companions=["A.RAF"])
    assert hasattr(info, "companions_verified")
    assert info.companions_verified is False
    monkeypatch.setattr(grouper, "_same_photo_preview", lambda raw, preview: raw.endswith("A.RAF"))
    checked, verified = grouper._verified_companions("A.RAF", ["A.jpg"])
    assert checked == ["A.jpg"] and verified is True
    checked, verified = grouper._verified_companions("B.RAF", ["B.jpg"])
    assert checked == [] and verified is False


def test_rating_written_to_both_raw_and_jpg(monkeypatch):
    monkeypatch.setattr(grouper, '_same_photo_preview', lambda *args: True)
    """prefer_preview 下 primary=JPG、companion=RAF，两个文件都要拿到 5★。"""
    tmp = Path(tempfile.mkdtemp(prefix="pianke_rate_"))
    try:
        jpg = _mk_jpeg(tmp / "A.jpg")
        raf = _mk_fake(tmp / "A.RAF")

        pairs = grouper.scan_folder(str(tmp), prefer_preview=True)
        primary, comps = pairs[0]
        assert Path(primary).name == "A.jpg", primary
        assert [Path(c).name for c in comps] == ["A.RAF"], comps

        # 模拟 _apply_group_rating：primary + companions 一起打 5★
        for p in [primary] + list(comps):
            err, _prev = write_rating(p, 5)
            assert err is None, (p, err)

        assert read_rating(jpg) == 5
        assert read_rating(raf) == 5
        # JPEG 走内嵌，不产生边车；RAW 写 DSC 同名 .xmp
        assert not (tmp / "A.jpg.xmp").exists()
        assert (tmp / "A.xmp").is_file()

        # 撤销：恢复成 0
        for p in [primary] + list(comps):
            err, _prev = write_rating(p, 0)
            assert err is None
        assert read_rating(jpg) == 0
        assert read_rating(raf) == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    test_scan_filter_and_prefer_preview()
    print("✓ scan_folder 筛选 / prefer_preview")
    test_rating_written_to_both_raw_and_jpg()
    print("✓ 打星同时写 RAW 与 JPG")
