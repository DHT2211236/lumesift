"""无法读取的照片：开头对不上任何已知图像签名、且扩展名属于有固定签名的格式时，才归入 header_corrupt 类；
读不到文件仍按源盘问题抛 OSError。G6：TGA 等没有开头签名的格式、JPEG 2000 裸码流和 PNM 不再误判（G5-NATIVE-0701 第 2 项）。
原因文字只陈述检查实际能证明的事（开头认不出），不说「损坏」；预览示例原句不得出现在产品或本测试的字面里。"""
import io
import re
from pathlib import Path

import pytest
from PIL import Image

from pic_selecter import image_io

PREVIEW_SAMPLE = "文件头" + "损坏，无法解码"  # 预览示例原因；拼接书写，避免本文件替产品通过文案审计
APP = Path(__file__).resolve().parents[1]


def encoded(fmt, **options):
    stream = io.BytesIO()
    image = Image.new("RGB", (12, 9), "red")
    (image.convert("L") if fmt == "PGM" else image).save(stream, "PPM" if fmt == "PGM" else fmt, **options)
    return stream.getvalue()


@pytest.mark.parametrize("head", [
    b"\xff\xd8\xff\xe0", b"II*\x00\x08\x00\x00\x00", b"MM\x00*\x00\x00\x00\x08", b"IIRO\x08\x00", b"IIU\x00\x18\x00",
    b"FUJIFILMCCD-RAW 0201", b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00", b"\x00\x00\x00\x18ftypcrx \x00\x00\x00\x01",
    b"RIFF\x24\x00\x00\x00WEBPVP8 ", b"\x89PNG\r\n\x1a\n\x00\x00", b"GIF89a\x01\x00",
    b"\xff\x4f\xff\x51\x00\x2f", b"\x00\x00\x00\x0cjP  \r\n\x87\n", b"P6\n12 9\n255\n", b"P5 3 3 255\n", b"P1\n",
    b"P7\nWIDTH 2\n",
])
def test_known_signatures_are_not_called_unrecognised(head):
    assert image_io.header_recognised(head)


@pytest.mark.parametrize("head", [b"", b"\x00" * 32, b"P9\n", b"Phello", b"\xff\x4f\x00\x00"])
def test_near_misses_are_not_recognised(head):
    assert not image_io.header_recognised(head)


@pytest.mark.parametrize("name,content", [
    ("broken.hif", b""), ("broken.jpg", b"\x00" * 64), ("broken.ARW", b"garbage, not an image" * 4),
    ("broken.jpeg", b"\xff\xd8\x00\x00broken"), ("broken.png", b"GIF8"), ("broken.j2k", b"\x00\x00\x00\x00"),
])
def test_unrecognised_start_of_signed_format_is_header_corrupt(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content)
    assert image_io.decode_failure_kind(path) == image_io.HEADER_CORRUPT


@pytest.mark.parametrize("name,fmt,options", [
    ("truncated.tga", "TGA", {}), ("truncated.j2k", "JPEG2000", {"no_jp2": True}), ("truncated.jp2", "JPEG2000", {}),
    ("truncated.jpg", "JPEG", {}), ("truncated.ppm", "PPM", {}), ("truncated.pgm", "PGM", {}),
])
def test_real_images_truncated_to_32_bytes_are_undecodable_not_header(tmp_path, name, fmt, options):
    """证据中的构造：完整图像截成前 32 字节。G5 把 TGA、J2K、PPM、PGM 判为 header_corrupt。"""
    data = encoded(fmt, **options)
    assert len(data) > 32
    path = tmp_path / name
    path.write_bytes(data[:32])
    assert image_io.decode_failure_kind(path) == "undecodable"


@pytest.mark.parametrize("name", ["noise.tga", "noise.TGA", "noise.raw", "noise.iiq", "noise.bay"])
def test_formats_without_fixed_signature_are_never_called_header_problem(tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"\x13\x37" * 40)
    assert image_io.decode_failure_kind(path) == "undecodable"


def test_extension_only_withdraws_never_condemns(tmp_path):
    """签名认得出时，扩展名不符也不归入 header_corrupt（例如 .jpg 里装的是 PNG）。"""
    path = tmp_path / "actually-png.jpg"
    path.write_bytes(encoded("PNG")[:32])
    assert image_io.decode_failure_kind(path) == "undecodable"


def test_missing_source_raises_oserror_instead_of_classifying(tmp_path):
    with pytest.raises(OSError):
        image_io.decode_failure_kind(tmp_path / "gone" / "missing.ARW")


def test_reason_states_what_the_check_proves_and_is_not_preview_sample():
    assert image_io.HEADER_CORRUPT == "header_corrupt"  # 接口类别键不变
    assert image_io.HEADER_CORRUPT_REASON == "文件开头不符合任何已知图像格式，无法解码"
    assert PREVIEW_SAMPLE not in image_io.HEADER_CORRUPT_REASON and "损坏" not in image_io.HEADER_CORRUPT_REASON


def test_status_sample_carries_kind_only_for_current_reason():
    import app
    reason = image_io.HEADER_CORRUPT_REASON + "（当前解码器无法读取此照片：X）"
    legacy = PREVIEW_SAMPLE + "（旧任务里已保存的原因）"
    sample = app._skipped_sample([("/p/a.hif", reason), ("/p/x.ARW", "缓存读取失败：当前解码器无法读取此照片：OSError"),
                                  ("/p/old.tga", legacy)])
    assert sample == [{"path": "/p/a.hif", "reason": reason, "kind": "header_corrupt"},
                      {"path": "/p/x.ARW", "reason": "缓存读取失败：当前解码器无法读取此照片：OSError", "kind": None},
                      {"path": "/p/old.tga", "reason": legacy, "kind": None}]  # 旧文本原样显示，不再归类


def test_frontend_shows_backend_reason_without_fixed_text_table():
    source = (APP / "static/app.js").read_text(encoding="utf-8")
    assert "SKIP_REASON_TEXT" not in source
    assert "li.textContent = `${basename(s.path)} — ${s.reason}`;" in source
    assert PREVIEW_SAMPLE not in source


def test_release_roots_do_not_carry_the_preview_sample_reason():
    roots = [APP / "app.py", *(APP / "pic_selecter").rglob("*.py"), *(APP / "static").rglob("*.js")]
    assert not [str(p) for p in roots if PREVIEW_SAMPLE in p.read_text(encoding="utf-8", errors="ignore")]
