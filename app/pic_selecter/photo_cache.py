"""本机分析预览。照片身份、原片指纹与缓存一起落盘，离线时不重新访问原片。"""
import hashlib
import io
import json
import os
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageCms, ImageOps

from . import file_checks, source_relocation
from .image_work import bounded, budget, check_cancelled
from .edition import DATA
from .llm_config import _write
from .rater import (acceptance_resolution, saved_pair_proof, reuse_pair_proof,
                    validate_resolution, _ACCEPT_RESOLUTION, _resolution_stamp)

ROOT = DATA / "analysis_previews"
_LOCKS = [threading.RLock() for _ in range(64)]


def _lock(path):
    return _LOCKS[int(key(path)[:8], 16) % len(_LOCKS)]


def key(path, file_check_mode=None):
    policy = file_checks.current(file_check_mode)
    identity = str(Path(path).absolute())
    if policy == "filename":
        identity = "filename:" + identity
    return hashlib.sha256(identity.encode()).hexdigest()


def source_record(path):
    st = Path(path).stat()
    return dict(path=str(path), size=st.st_size, mtime_ns=st.st_mtime_ns)


def preview_matches(image, saved):
    if saved is None:
        return True  # Older indexes did not record preview metadata.
    if not isinstance(saved, dict) or not isinstance(saved.get("path"), str):
        return False
    # Moving the data directory changes the parent path of a cached preview.
    if Path(saved["path"]).name != image.name:
        return False
    current = image.stat()
    return current.st_size == saved.get("size") and current.st_mtime_ns == saved.get("mtime_ns")


@bounded('source_metadata')
def source_metadata(path, companions=(), *, file_check_mode=None):
    policy = file_checks.current(file_check_mode)
    """缩小JPEG不携带EXIF；元数据必须独立从原片保存和读取。"""
    with _lock(path):
        record = lookup(path, companions, file_check_mode=policy)
        if record and isinstance(record.get("source_metadata"), dict):
            return record["source_metadata"]
        from .grouper import _load_image_for_analysis, _read_exif_datetime, extract_exif_summary
        source = _load_image_for_analysis(path, companions, prefer_cache=False, file_check_mode=policy)
        try:
            captured = _read_exif_datetime(source)
            metadata = dict(timestamp=captured.timestamp() if captured else None,
                            exif_summary=extract_exif_summary(source, stat(path).st_size))
        finally:
            source.close()
        if record:
            record.pop("image_path", None)
            record["source_metadata"] = metadata
            _write(ROOT / (key(path, policy) + ".json"), record, 0o600)
        return metadata


def lookup(path, companions=None, *, file_check_mode=None):
    """在线检查身份；原目录离线时只使用已经完整提交的预览。"""
    policy = file_checks.current(file_check_mode)
    try:
        index = ROOT / (key(path, policy) + ".json")
        old = source_relocation.logical(str(path))
        recorded_path = str(path)
        if old != str(path) and not index.is_file():
            index = ROOT / (key(old, policy) + ".json")
            recorded_path = old
        if index.is_symlink():
            return None
        record = json.loads(index.read_text())
        if record.get("file_check_mode", "content") != policy:
            return None
        if policy == "filename" and (record.get("identity_kind") != "filename_attributes_v1"
                or not record.get("weak_identity")
                or record.get("fingerprint") != file_checks.weak_fingerprint(record["weak_identity"])):
            return None
        if record.get("version") != 1 or record.get("path") != recorded_path:
            return None
        if recorded_path != str(path):
            root = record["folder"]
            target = source_relocation.physical(root)
            if target == root:
                return None
            record = source_relocation.project(record, root, target)
            if policy == "filename":
                record["fingerprint"] = file_checks.weak_fingerprint(record["weak_identity"])
        if companions is not None and record.get("companions") != list(companions):
            return None
        image = ROOT / record["image"]
        if image.parent != ROOT or image.suffix != ".jpg" or image.is_symlink() or not image.is_file():
            return None
        if not preview_matches(image, record.get("preview_stat")):
            return None
        if policy == "filename" and Path(record["folder"]).is_dir():
            if record.get("weak_identity") != file_checks.weak_identity(path, record["companions"]):
                return None
        for saved in record["sources"]:
            try:
                current = source_record(saved["path"])
            except FileNotFoundError:
                if Path(record["folder"]).is_dir():
                    return None  # 原目录仍在线而文件消失，不当成断盘。
            else:
                if current != saved:
                    return None
        if policy == "content" and record.get("pair_proof_version") == 1:
            reuse_pair_proof(record.get("pair_proof"), path)
        return {**record, "image_path": str(image)}
    except (OSError, ValueError, TypeError, KeyError):
        return None


def stat(path):
    try:
        return Path(path).stat()
    except OSError:
        record = lookup(path)
        if not record:
            raise
        source = record["sources"][0]
        return SimpleNamespace(st_size=source["size"], st_mtime_ns=source["mtime_ns"],
                               st_mtime=source["mtime_ns"] / 1e9)


def source_fingerprint(path, companions=(), *, file_check_mode=None):
    policy = file_checks.current(file_check_mode)
    record = lookup(path, companions, file_check_mode=policy)
    if record:
        return record["fingerprint"]
    if policy == "filename":
        raise ValueError("分析时文件名身份缺失或已变化，请新建任务")
    return _source_hashes(path, companions)[0]


@bounded('source_hash')
def _source_hashes(path, companions):
    digest, identities = hashlib.sha256(), {}
    for name in (path, *companions):
        p = Path(name)
        digest.update(str(p.resolve()).encode())
        file_hash = hashlib.sha256()
        with p.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                check_cancelled()
                digest.update(block)
                file_hash.update(block)
        identities[str(p)] = file_hash.hexdigest()
    for name in tuple(identities):
        from .rater import sidecar_path
        sidecar = sidecar_path(name, file_check_mode="content")
        try:
            identities[str(sidecar)] = hashlib.sha256(sidecar.read_bytes()).hexdigest()
        except FileNotFoundError:
            identities[str(sidecar)] = None
    return digest.hexdigest(), identities


def _publish_record(index, record):
    staged = index.with_name(index.name + "." + uuid.uuid4().hex + ".pending")
    try:
        _write(staged, record, 0o600)
        validate_resolution()
        if record.get("file_check_mode", "content") == "content":
            scope = _ACCEPT_RESOLUTION.get()
            for name, expected in record.get("write_identities", {}).items():
                if expected is not None and scope["stamps"].get(name) != _resolution_stamp(name):
                    # A read can change SMB ctime; only the saved hash can distinguish an edit.
                    with Path(name).open("rb") as stream:
                        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                            raise ValueError("文件在缓存期间发生变化，请重新读取")
        os.replace(staged, index)
    finally:
        staged.unlink(missing_ok=True)


@bounded('preview_cache')
@acceptance_resolution(validate_on_exit=False)
def ensure(path, companions=(), *, folder=None, info=None, file_check_mode=None):
    """原子提交 JPEG 后提交索引；未完成的写入不会被恢复流程使用。"""
    policy = file_checks.current(file_check_mode)
    if info is not None:
        if info.get("file_check_mode", "content") != policy:
            raise ValueError("分析信息与检查方式不一致")
        # 本地指纹含NumPy数组；索引使用JSON值，避免首次缓存时中断整个任务。
        info = json.loads(json.dumps(info, default=lambda value: value.tolist()))
    companions = list(companions)
    with _lock(path):
        scope = _ACCEPT_RESOLUTION.get()
        for name in (path, *companions):
            scope["stamps"].setdefault(str(name), _resolution_stamp(name))
        record = lookup(path, companions, file_check_mode=policy)
        if record:
            with budget('preview_cache_hit'):
                pass
            if info is not None and record.get("info") != info:
                record.pop("image_path", None)
                record["info"] = info
                _publish_record(ROOT / (key(path, policy) + ".json"), record)
                record["image_path"] = str(ROOT / record["image"])
            return record
        from .grouper import _load_image_for_analysis, _read_exif_datetime, extract_exif_summary
        sources = [source_record(p) for p in (path, *companions)]
        weak = file_checks.weak_identity(path, companions) if policy == "filename" else None
        digest, write_identities = ((file_checks.weak_fingerprint(weak), {}) if weak is not None
                                    else _source_hashes(path, companions))
        from .rater import read_rating
        original_ratings = {str(p): read_rating(p, file_check_mode=policy) for p in (path, *companions)}
        original_stars = original_ratings[str(path)]
        source = _load_image_for_analysis(path, companions, prefer_cache=False, file_check_mode=policy)
        image = None
        temporary = None
        target = None
        published = False
        try:
            captured = _read_exif_datetime(source)
            metadata = dict(timestamp=captured.timestamp() if captured else None,
                            exif_summary=extract_exif_summary(source, sources[0]["size"]))
            image = ImageOps.exif_transpose(source)
            icc = image.info.get("icc_profile")
            if icc:
                converted = ImageCms.profileToProfile(image, ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                    ImageCms.createProfile("sRGB"), outputMode="RGB")
                if image is not source:
                    image.close()
                image = converted
            rgb = image.convert("RGB")
            try:
                rgb.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
                target = ROOT / (key(path, policy) + "-" + digest + "-" + uuid.uuid4().hex + ".jpg")
                temporary = target.with_name(target.name + "." + uuid.uuid4().hex + ".tmp")
                with temporary.open("wb") as stream:
                    os.chmod(temporary, 0o600)
                    rgb.save(stream, "JPEG", quality=92)
                    stream.flush()
                    os.fsync(stream.fileno())
                if (weak is not None and file_checks.weak_identity(path, companions) != weak
                        or sources != [source_record(p) for p in (path, *companions)]):
                    raise OSError("照片在缓存期间发生变化，请重新读取")
                os.replace(temporary, target)
            finally:
                rgb.close()
            record = dict(version=1, file_check_mode=policy,
                          identity_kind="filename_attributes_v1" if weak is not None else "content_sha256",
                          weak_identity=weak, original_ratings=original_ratings, path=str(path), companions=companions, sources=sources,
                          folder=str(folder or Path(path).parent), fingerprint=digest,
                          image=target.name, width=source.info.get("source_size", source.size)[0],
                          height=source.info.get("source_size", source.size)[1], info=info,
                          renderer={k: source.info[k] for k in ("decoder", "decoder_version", "source_size", "frame") if k in source.info},
                          source_metadata=metadata,
                          preview_stat=source_record(target),
                          pair_proof=saved_pair_proof() if policy == "content" else [],
                          pair_proof_version=1,
                          write_identities=write_identities, original_stars=original_stars)
            _publish_record(ROOT / (key(path, policy) + ".json"), record)
            published = True
            return {**record, "image_path": str(target)}
        finally:
            if image is not None and image is not source:
                image.close()
            source.close()
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            if target is not None and not published:
                target.unlink(missing_ok=True)  # Only this call's unique, unpublished JPEG.


@bounded('cached_image')
def image(path, companions=None, *, file_check_mode=None):
    record = lookup(path, companions, file_check_mode=file_check_mode)
    if not record:
        return None
    try:
        result = Image.open(record["image_path"])
        try:
            result.load()
            return result
        except OSError:
            result.close()
            return None
    except OSError:
        return None
