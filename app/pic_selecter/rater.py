"""星级评分写入（XMP 元数据）——「打星」归档模式专用。

设计原则：
- **JPEG / PNG**：XMP 直接嵌入文件内部（JPEG APP1 / PNG iTXt），像素数据一个字节不动；
  写入后用 PIL verify() 校验完整性，失败自动降级为边车方案。
- **其它格式（RAW / HEIF / TIFF 等）**：写 Adobe 标准的 `.xmp` 边车文件，
  原文件零改动（Lightroom / Capture One 都认 RAW 边车）。
- 同时写 `xmp:Rating`（0-5，Adobe/苹果标准）和 `MicrosoftPhoto:Rating`
  （Windows 标准：1★=1, 2★=25, 3★=50, 4★=75, 5★=99），两套软件都认。
- RAW+JPG 同 stem 成对时天然共用同一个边车（如 DSC001.RAF 与 DSC001.JPG → DSC001.xmp），幂等。

已知限制：Lightroom 不读 JPEG/HEIF 的 .xmp 边车（只认内嵌），所以 JPEG 走内嵌；
HIF/HEIF 只能边车，Lightroom 可能不显示星级（Capture One 可以）。
"""

from __future__ import annotations

import re
import os
import stat
import shutil
import tempfile
import zlib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional
from contextlib import contextmanager
from contextvars import ContextVar

_ACCEPT_RESOLUTION = ContextVar("accept_sidecar_resolution", default=None)
_METADATA_RECEIPT = ContextVar("metadata_write_receipt", default=None)


@contextmanager
def metadata_receipt(callback):
    token = _METADATA_RECEIPT.set(callback)
    try:
        yield
    finally:
        _METADATA_RECEIPT.reset(token)


def _resolution_stamp(path):
    try:
        link = os.lstat(path)
    except FileNotFoundError:
        return None
    try:
        st = os.stat(path) if stat.S_ISLNK(link.st_mode) else link
        target = [st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_dev]
    except FileNotFoundError:
        target = [None] * 5  # A dangling symlink is different from an absent candidate.
    return target + [link.st_size, link.st_mtime_ns, link.st_ctime_ns, link.st_ino, link.st_dev]


def _same_resolution_stamp(before, after):
    # SMB preview reads can change ctime; size, mtime and exact inode still must match.
    return before == after or bool(before and after and all(before[i] == after[i]
                                  for i in (0, 1, 3, 4, 5, 6, 8, 9)))


def saved_pair_proof():
    scope = _ACCEPT_RESOLUTION.get()
    if scope is None:
        return []
    return [dict(paths=list(names), stamps=list(stamps), same=bool(same), file_check_mode="content")
            for (names, stamps), same in scope["pairs"].items()]


def reuse_pair_proof(proof, path):
    scope = _ACCEPT_RESOLUTION.get()
    if scope is None or not isinstance(proof, list):
        return
    for item in proof:
        try:
            names = tuple(item["paths"])
            stamps = tuple(tuple(st) for st in item["stamps"])
            if (len(names) != 2 or len(stamps) != 2 or any(not isinstance(p, str) for p in names)
                    or item.get("file_check_mode") != "content"
                    or type(item["same"]) is not bool or any(len(st) != 10 for st in stamps)):
                continue
            from .image_io import IMAGE_EXTS, RAW_EXTS
            origin = Path(path)
            if str(path) not in names or any(Path(p).parent != origin.parent
                    or Path(p).stem.lower() != origin.stem.lower()
                    or Path(p).suffix.lower() not in IMAGE_EXTS | RAW_EXTS for p in names):
                continue
            current = tuple(_resolution_stamp(name) for name in names)
            if tuple(tuple(st) if st else None for st in current) == stamps:
                scope["pairs"][(names, stamps)] = item["same"]
                for name, st in zip(names, current):
                    scope["stamps"].setdefault(name, st)
        except (OSError, ValueError, TypeError, KeyError):
            continue


def _resolution_candidates(parent):
    from .image_io import IMAGE_EXTS, RAW_EXTS
    by_stem = {}
    with os.scandir(parent) as scan:
        for entry in scan:
            candidate = Path(entry.path)
            if candidate.suffix.lower() in IMAGE_EXTS | RAW_EXTS:
                by_stem.setdefault(candidate.stem.lower(), []).append(candidate)
    return by_stem


def validate_resolution():
    scope = _ACCEPT_RESOLUTION.get()
    if scope is None:
        raise RuntimeError("missing acceptance resolution scope")
    for path, (before, saved) in scope["directories"].items():
        after = _resolution_stamp(path)
        if after != before:
            if not before or not after or any(before[i] != after[i] for i in (3, 4, 8, 9)):
                raise ValueError("目录身份在接受评级期间发生变化，请刷新后重试")
            if path in scope["filename_directories"]:
                continue  # Filename operations use this operation's fixed pairing inventory.
            current = _resolution_candidates(path)
            if ({k: set(v) for k, v in current.items()} != {k: set(v) for k, v in saved.items()}):
                raise ValueError("目录候选在接受评级期间发生变化，请刷新后重试")
    for path, before in scope["stamps"].items():
        if not _same_resolution_stamp(before, _resolution_stamp(path)):
            raise ValueError("文件在接受评级期间发生变化，请刷新后重试")
    if scope["weak"]:
        from . import file_checks
        for path, companions, before in scope["weak"]:
            if file_checks.weak_identity(path, companions) != before:
                raise ValueError("文件名身份在接受评级期间发生变化，请刷新后重试")


@contextmanager
def acceptance_resolution(*, validate_on_exit=True):
    """Preparation validates explicitly just before publishing its staged index."""
    scope = dict(directories={}, filename_directories=set(), sidecars={}, targets={}, pairs={}, stamps={}, weak=[])
    token = _ACCEPT_RESOLUTION.set(scope)
    try:
        yield scope
        if validate_on_exit:
            validate_resolution()
    finally:
        _ACCEPT_RESOLUTION.reset(token)

# 微软星级映射（MP:Rating）
_MS_RATING = {0: 0, 1: 1, 2: 25, 3: 50, 4: 75, 5: 99}

_JPEG_EMBED_EXTS = {".jpg", ".jpeg", ".jpe", ".jfif"}
_PNG_EMBED_EXTS = {".png"}
_XMP_APP1_HEADER = b"http://ns.adobe.com/xap/1.0/\x00"
_PNG_KEYWORD = b"XML:com.adobe.xmp"
_RATING_NAMES = {"xmp": "{http://ns.adobe.com/xap/1.0/}Rating",
                 "microsoft": "{http://ns.microsoft.com/photo/1.0}Rating"}
for _prefix, _uri in (("x", "adobe:ns:meta/"), ("rdf", "http://www.w3.org/1999/02/22-rdf-syntax-ns#"),
                      ("xmp", "http://ns.adobe.com/xap/1.0/"), ("MP", "http://ns.microsoft.com/photo/1.0"),
                      ("dc", "http://purl.org/dc/elements/1.1/")):
    ET.register_namespace(_prefix, _uri)


def _packet_root(packet):
    return ET.fromstring(packet, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True)))


def _packet_fields(packet):
    fields = dict.fromkeys(_RATING_NAMES)
    if not packet:
        return fields
    root = _packet_root(packet)
    for key, name in _RATING_NAMES.items():
        values = []
        for element in root.iter():
            if name in element.attrib:
                values.append(element.attrib[name].strip())
            if element.tag == name:
                if len(element):
                    raise ValueError("XMP星级字段格式无效")
                values.append((element.text or "").strip())
        if any(not re.fullmatch(r"-?\d+", value) for value in values) or len(set(values)) > 1:
            raise ValueError("XMP星级字段无效或存在冲突，已保留原文件")
        fields[key] = values[0] if values else None
    return fields


def _set_packet_fields(packet, fields):
    """Only rating values are saved/restored; unrelated XMP metadata stays in place."""
    _packet_fields(packet)  # Refuse ambiguous metadata instead of replacing it.
    root = _packet_root(packet)
    description = root.find(".//{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Description")
    if description is None:
        raise ValueError("XMP缺少可安全更新的描述节点")
    for key, name in _RATING_NAMES.items():
        value = fields[key]
        if value is not None and not re.fullmatch(r"-?\d+", value):
            raise ValueError("原星级记录无效")
        found = False
        for element in root.iter():
            if name in element.attrib:
                found = True
                if value is None:
                    del element.attrib[name]
                else:
                    element.set(name, value)
            for child in list(element):
                if child.tag == name:
                    found = True
                    if value is None:
                        element.remove(child)
                    else:
                        child.text = value
        if value is not None and not found:
            description.set(name, value)
    return ET.tostring(root, encoding="utf-8")


def xmp_packet(rating: int) -> str:
    rating = max(0, min(5, int(rating)))
    ms = _MS_RATING[rating]
    return (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="Pianke">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description rdf:about=""\n'
        '    xmlns:xmp="http://ns.adobe.com/xap/1.0/"\n'
        '    xmlns:MP="http://ns.microsoft.com/photo/1.0"\n'
        f'    xmp:Rating="{rating}" MP:Rating="{ms}"/>\n'
        ' </rdf:RDF>\n'
        '</x:xmpmeta>\n'
        '<?xpacket end="w"?>'
    )


# ---------------- JPEG ----------------

def _jpeg_iter_segments(data: bytes):
    """产出 (marker, seg_start, seg_end)；异常直接终止（返回已有内容）。"""
    n = len(data)
    i = 2
    while i + 4 <= n:
        if data[i] != 0xFF:
            return
        m = data[i + 1]
        if m == 0xFF:  # 填充字节异常
            return
        if m == 0xDA or m == 0xD9:  # SOS / EOI
            return
        if m == 0x01 or 0xD0 <= m <= 0xD7:  # 无长度段
            yield m, i, i + 2
            i += 2
            continue
        seglen = int.from_bytes(data[i + 2:i + 4], "big")
        if seglen < 2 or i + 2 + seglen > n:
            return
        end = i + 2 + seglen
        # Older releases omitted the length field's two bytes in XMP APP1 lengths.
        if (m == 0xE1 and data[i + 4:end].startswith(_XMP_APP1_HEADER)
                and end + 2 < n and data[end] != 0xFF and data[end + 2] == 0xFF):
            try:
                _packet_root(data[i + 4 + len(_XMP_APP1_HEADER):end + 2])
            except ET.ParseError:
                pass
            else:
                end += 2
        yield m, i, end
        i = end


def _jpeg_extract_xmp(data: bytes) -> Optional[bytes]:
    for m, s, e in _jpeg_iter_segments(data):
        if m == 0xE1:
            seg = data[s + 4:e]
            if seg.startswith(_XMP_APP1_HEADER):
                return bytes(seg[len(_XMP_APP1_HEADER):])
    return None


def _jpeg_embed(data: bytes, xmp: bytes) -> Optional[bytes]:
    payload = _XMP_APP1_HEADER + xmp
    if len(payload) + 2 > 65533:
        return None
    seg = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    insert_at = None
    for m, s, e in _jpeg_iter_segments(data):
        if m == 0xE1:
            body = data[s + 4:e]
            if body.startswith(_XMP_APP1_HEADER):
                # 原地替换现有 XMP 段（保留其它所有段）
                return data[:s] + seg + data[e:]
        if m in (0xE0, 0xE1):
            insert_at = e  # 追着 JFIF/EXIF 段后面插
        elif insert_at is None:
            insert_at = s
    if insert_at is None:
        return None
    return data[:insert_at] + seg + data[insert_at:]


# ---------------- PNG ----------------

def _png_chunks(data: bytes) -> Optional[list[tuple[bytes, bytes]]]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    i = 8
    chunks: list[tuple[bytes, bytes]] = []
    n = len(data)
    while i + 8 <= n:
        ln = int.from_bytes(data[i:i + 4], "big")
        ctype = data[i + 4:i + 8]
        if i + 12 + ln > n:
            return None
        chunks.append((ctype, data[i + 8:i + 8 + ln]))
        i += 12 + ln
        if ctype == b"IEND":
            break
    return chunks


def _png_build_chunk(ctype: bytes, cdata: bytes) -> bytes:
    return (len(cdata).to_bytes(4, "big") + ctype + cdata
            + zlib.crc32(ctype + cdata).to_bytes(4, "big"))


def _png_embed(data: bytes, xmp: bytes) -> Optional[bytes]:
    chunks = _png_chunks(data)
    if chunks is None:
        return None
    itxt = _PNG_KEYWORD + b"\x00\x00\x00\x00\x00" + xmp  # keyword\0 flag method lang\0 trans\0 data
    out = bytearray(data[:8])
    inserted = False
    for t, cd in chunks:
        if t == b"iTXt" and cd.startswith(_PNG_KEYWORD + b"\x00"):
            continue  # 丢弃旧 XMP
        out += _png_build_chunk(t, cd)
        if t == b"IHDR" and not inserted:
            out += _png_build_chunk(b"iTXt", itxt)
            inserted = True
    if not inserted:  # 不可能（PNG 必有 IHDR），保险
        return None
    return bytes(out)


def _png_extract_xmp(data: bytes) -> Optional[bytes]:
    chunks = _png_chunks(data)
    if not chunks:
        return None
    for t, cd in chunks:
        if t == b"iTXt" and cd.startswith(_PNG_KEYWORD + b"\x00"):
            return bytes(cd[len(_PNG_KEYWORD) + 5:])
    return None


def _inject_rating_into_packet(xmp: bytes, rating: int) -> Optional[bytes]:
    """在已有 XMP 包里注入/更新星级属性，保留包内其它字段（dc:title 等）。

    失败返回 None（调用方应回退到整包替换或边车）。
    """
    r = max(0, min(5, int(rating)))
    try:
        return _set_packet_fields(xmp, {"xmp": str(r), "microsoft": str(_MS_RATING[r])})
    except (ET.ParseError, ValueError):
        return None


# ---------------- 对外 API ----------------

def sidecar_path(path: str | Path, *, file_check_mode=None) -> Path:
    from . import file_checks
    policy = file_checks.current(file_check_mode)
    p = Path(path)
    scope = _ACCEPT_RESOLUTION.get()
    cache_key = (str(p), policy)
    if scope is not None and cache_key in scope["sidecars"]:
        return scope["sidecars"][cache_key]
    qualified = p.with_name(p.name + '.xmp')
    from .image_io import IMAGE_EXTS, RAW_EXTS
    def resolved(value):
        if scope is not None:
            scope["sidecars"][cache_key] = value
            for name in (str(p), str(qualified), str(p.with_suffix('.xmp'))):
                scope["stamps"].setdefault(name, _resolution_stamp(name))
        return value
    try:
        if scope is None:
            entries = list(p.parent.iterdir())
        else:
            parent = str(p.parent)
            if parent not in scope["directories"]:
                before = _resolution_stamp(p.parent)
                by_stem = _resolution_candidates(p.parent)
                after = _resolution_stamp(p.parent)
                if not _same_resolution_stamp(before, after) and (policy != "filename" or not before or not after
                        or any(before[i] != after[i] for i in (3, 4, 8, 9))):
                    raise ValueError("目录在读取期间发生变化，请刷新后重试")
                scope["directories"][parent] = before, by_stem
                if policy == "filename":
                    scope["filename_directories"].add(parent)
            entries = scope["directories"][parent][1].get(p.stem.lower(), [])
        if qualified.is_file():
            return resolved(qualified)
        siblings = [s for s in entries if s != p and s.stem.lower() == p.stem.lower()
                    and s.suffix.lower() in IMAGE_EXTS | RAW_EXTS]
        if p.suffix.lower() in RAW_EXTS:
            siblings = [s for s in siblings if s.suffix.lower() in RAW_EXTS]
        if siblings:
            from .grouper import _same_photo_preview
            def same(sibling):
                if scope is None:
                    return _same_photo_preview(str(p), str(sibling))
                names = tuple(sorted((str(p), str(sibling))))
                stamps = tuple(_resolution_stamp(name) for name in names)
                key = (names, tuple(tuple(st) if st else None for st in stamps))
                if key not in scope["pairs"]:
                    scope["pairs"][key] = _same_photo_preview(*names)
                    after = tuple(_resolution_stamp(name) for name in names)
                    if not all(_same_resolution_stamp(a, b) for a, b in zip(stamps, after)):
                        raise ValueError("文件在配对期间发生变化，请刷新后重试")
                    for name, st in zip(names, stamps):
                        scope["stamps"].setdefault(name, st)
                return scope["pairs"][key]
            if (not file_checks.filename_pair([p, *siblings]) if policy == "filename"
                    else not all(same(s) for s in siblings)):
                return resolved(qualified)
    except OSError:
        pass
    return resolved(p.with_suffix(".xmp"))


def companion_suffix(path):
    p = Path(path)
    from .image_io import IMAGE_EXTS, RAW_EXTS
    if p.suffix.lower() == '.xmp' and Path(p.stem).suffix.lower() in IMAGE_EXTS | RAW_EXTS:
        return Path(p.stem).suffix + p.suffix
    return p.suffix


def rating_write_paths(path: str | Path) -> list[str]:
    """Files write_rating may change, including the embedded-write fallback."""
    p = Path(path)
    paths = [p] if p.suffix.lower() in _JPEG_EMBED_EXTS | _PNG_EMBED_EXTS else []
    return list(dict.fromkeys(str(item) for item in [*paths, sidecar_path(p)]))


def read_rating_fields(path):
    """Read the two rating fields from one physical image/XMP, without fallback."""
    p = Path(path)
    if not p.exists():
        return dict.fromkeys(_RATING_NAMES)
    data = p.read_bytes()
    packet = (_jpeg_extract_xmp(data) if p.suffix.lower() in _JPEG_EMBED_EXTS else
              _png_extract_xmp(data) if p.suffix.lower() in _PNG_EMBED_EXTS else data)
    return _packet_fields(packet)


def rating_bytes(path, fields):
    """Prepare an atomic metadata update; never create a persistent undo copy."""
    p = Path(path)
    if p.suffix.lower() in _JPEG_EMBED_EXTS | _PNG_EMBED_EXTS:
        data = p.read_bytes()
        old = _jpeg_extract_xmp(data) if p.suffix.lower() in _JPEG_EMBED_EXTS else _png_extract_xmp(data)
        if old is None and all(value is None for value in fields.values()):
            return data
        packet = _set_packet_fields(old or xmp_packet(0).encode(), fields)
        new = _jpeg_embed(data, packet) if p.suffix.lower() in _JPEG_EMBED_EXTS else _png_embed(data, packet)
        if new is None or not _verify_still_image(p, new):
            raise ValueError("图片元数据无法安全更新")
        return new
    return _set_packet_fields(p.read_bytes() if p.exists() else xmp_packet(0).encode(), fields)


def _embedded_rating_packet(path):
    """Read metadata segments without reading compressed image pixels."""
    with path.open("rb") as stream:
        if path.suffix.lower() in _JPEG_EMBED_EXTS:
            if stream.read(2) != b"\xff\xd8":
                return None
            while True:
                marker = stream.read(2)
                if len(marker) != 2 or marker[0] != 255 or marker[1] in {0xDA, 0xD9, 0xFF}:
                    return None
                if marker[1] == 1 or 0xD0 <= marker[1] <= 0xD7:
                    continue
                length = int.from_bytes(stream.read(2), "big") - 2
                if length < 0:
                    return None
                if marker[1] != 0xE1:
                    stream.seek(length, 1)
                    continue
                data = stream.read(length)
                if data.startswith(_XMP_APP1_HEADER):
                    packet = data[len(_XMP_APP1_HEADER):]
                    try:
                        _packet_root(packet)
                    except ET.ParseError:
                        # Older releases wrote an APP1 length two bytes too short.
                        packet += stream.read(2)
                    return packet
        elif path.suffix.lower() in _PNG_EMBED_EXTS:
            if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                return None
            while True:
                header = stream.read(8)
                if len(header) != 8 or header[4:] == b"IEND":
                    return None
                length = int.from_bytes(header[:4], "big")
                if header[4:] == b"iTXt":
                    data = stream.read(length)
                    if data.startswith(_PNG_KEYWORD + b"\x00"):
                        return data[len(_PNG_KEYWORD) + 5:]
                    stream.seek(4, 1)
                else:
                    stream.seek(length + 4, 1)


def read_rating(path: str | Path, *, file_check_mode=None) -> Optional[int]:
    """读星级。内嵌格式（JPEG/PNG）先读文件内嵌值，再看边车
    （同 stem 的 RAW+JPG 成对时，边车属于 RAW，不能盖掉 JPG 自己的内嵌星级）。"""
    p = Path(path)
    ext = p.suffix.lower()
    try:
        xmp = _embedded_rating_packet(p) if ext in _JPEG_EMBED_EXTS | _PNG_EMBED_EXTS else None
    except OSError:
        return None
    try:
        fields = _packet_fields(xmp)
        if fields["xmp"] is not None and int(fields["xmp"]) >= 0:
            return min(5, int(fields["xmp"]))
        side = sidecar_path(p, file_check_mode=file_check_mode)
        if side.is_file():
            fields = _packet_fields(side.read_bytes())
            if fields["xmp"] is not None and int(fields["xmp"]) >= 0:
                return min(5, int(fields["xmp"]))
    except (OSError, ValueError, ET.ParseError):
        pass
    if ext not in _JPEG_EMBED_EXTS | _PNG_EMBED_EXTS:
        from .image_io import metadata
        value = metadata(p).get("Rating")
        if isinstance(value, (int, float)) and value >= 0:
            return min(5, int(value))
    return None


def _verify_still_image(path: Path, new: bytes) -> bool:
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(new)) as im:
            im.verify()
        return True
    except Exception:
        return False


def _atomic_metadata(path, data, before_replace=None):
    from .storage import reserve
    with reserve(path.parent, len(data)):
        return _commit_metadata(path, data, before_replace)


def _commit_metadata(path, data, before_replace=None):
    fd, temporary = tempfile.mkstemp(prefix=".shiguang2-rating-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            shutil.copystat(path, temporary)
        if before_replace is not None:
            before_replace(Path(temporary))
        elif _METADATA_RECEIPT.get() is not None:
            _METADATA_RECEIPT.get()(path, Path(temporary), data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_rating(path: str | Path, rating: int) -> tuple[Optional[str], Optional[int]]:
    """写星级。返回 (错误信息, 写入前的星级)。err 为 None 表示成功。

    rating=0 表示清除星级（写显式 0，Lightroom 视为未评）。
    """
    p = Path(path)
    if not p.is_file():
        return f"文件不存在: {p}", None
    prev = read_rating(p)
    r = max(0, min(5, int(rating)))
    fields = {"xmp": str(r), "microsoft": str(_MS_RATING[r])}
    error = ""
    for target in rating_write_paths(p):
        try:
            _atomic_metadata(Path(target), rating_bytes(target, fields))
            return None, prev
        except (OSError, ValueError, ET.ParseError) as exc:
            error = str(exc)  # Embedded write failure can fall back to the XMP sidecar.
    return f"写入失败: {error}", prev


def restore_rating(path: str | Path, prev: Optional[int]) -> Optional[str]:
    """Legacy undo restores the rating only; never delete unrelated XMP metadata."""
    p = Path(path)
    if prev is not None:
        err, _ = write_rating(p, prev)
        return err
    try:
        for target in rating_write_paths(p):
            if Path(target).is_file():
                _atomic_metadata(Path(target), rating_bytes(target, dict.fromkeys(_RATING_NAMES)))
    except (OSError, ValueError, ET.ParseError) as exc:
        return str(exc)
    return None
