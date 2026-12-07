"""Separate saved analysis identities from subsequent file operation checks."""
import hashlib
import json
import unicodedata
from contextvars import ContextVar
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from . import source_relocation

DEFAULT_MODE = "filename"
# Missing fields in old task/transfer records must retain their original meaning.
_MODE = ContextVar("file_check_mode", default="content")
_INVENTORIES = ContextVar("file_check_inventories", default=None)


_UNSET = object()


def mode(value=_UNSET):
    value = _MODE.get() if value is _UNSET else value
    if not isinstance(value, str) or value not in {"content", "filename"}:
        raise ValueError("文件检查方式无效")
    return value


def saved(state, *, default="content"):
    config = state if isinstance(state, dict) else getattr(state, "selection_config", {})
    if not isinstance(config, dict):
        raise ValueError("文件检查设置需要对象")
    return mode(config.get("file_check_mode", default))


def bind(value):
    return _MODE.set(mode(value))


def operation(state):
    value = getattr(state, "operation_check_mode", "")
    return mode(value) if value else saved(state)


def operation_identity(path, *, device=None):
    """Attribute proof includes the owned file identity, never image contents."""
    p = Path(path)
    if not p.exists():
        return None
    if p.is_symlink():
        raise ValueError("文件为符号链接，无法确认操作身份")
    st = p.stat()
    return operation_stat_identity(p, st, device=device)


def operation_stat_identity(path, st, *, device=None):
    p = Path(path)
    value = dict(path=source_relocation.logical(normalized(p)), name=p.name, role=role(p), exists=True,
                 size=st.st_size, mtime_ns=st.st_mtime_ns, inode=st.st_ino)
    if device is not None:
        return weak_fingerprint(dict(value, device=device))
    # SMB remounts change st_dev; the inode, exact path and attributes remain required.
    return "filename:v2:" + weak_fingerprint(value).split(":", 1)[1]


def operation_matches(path, proof, *, devices=()):
    if operation_identity(path) == proof:
        return True
    if not isinstance(proof, str) or not proof.startswith("filename:") or proof.startswith("filename:v2:"):
        return False
    p = Path(path)
    if not p.is_file() or p.is_symlink():
        return False
    return any(operation_identity(p, device=device) == proof for device in {p.stat().st_dev, *devices})


@contextmanager
def attribute_scope():
    token = _INVENTORIES.set({}) if _INVENTORIES.get() is None else None
    try:
        yield
    finally:
        if token is not None:
            _INVENTORIES.reset(token)


def for_state(function):
    @wraps(function)
    def run(state, *args, **kwargs):
        owner = next((v for v in (state, *args, *kwargs.values()) if hasattr(v, "selection_config")), None)
        token = bind(operation(owner) if owner is not None else mode())
        roots = source_relocation.bind(owner) if owner is not None else None
        try:
            with attribute_scope():
                return function(state, *args, **kwargs)
        finally:
            if roots is not None:
                source_relocation.reset(roots)
            _MODE.reset(token)
    return run


def current(value=None):
    return mode() if value is None else mode(value)


def invalidate_inventory(*paths):
    cache = _INVENTORIES.get()
    if cache is not None:
        for path in paths:
            cache.pop(normalized(Path(path).parent), None)


def normalized(path):
    return unicodedata.normalize("NFC", str(Path(path).resolve()))


def role(path):
    from .image_io import RAW_EXTS
    suffix = Path(path).suffix.lower()
    if suffix in RAW_EXTS:
        return "raw"
    if suffix in {".jpg", ".jpeg"}:
        return "jpg"
    if suffix in {".hif", ".heif", ".heic"}:
        return "hif"
    return suffix


def filename_pair(paths):
    paths = [Path(p) for p in paths]
    names = {(normalized(p.parent), unicodedata.normalize("NFC", p.stem)) for p in paths}
    roles = [role(p) for p in paths]
    return (len(names) == 1 and len(roles) == len(set(roles))
            and set(roles) <= {"raw", "jpg", "hif"})


def attributes(path):
    p = Path(path)
    try:
        st = p.stat()
    except FileNotFoundError:
        return dict(path=normalized(p), name=p.name, role=role(p), exists=False)
    if not p.is_file():
        raise ValueError("照片身份指向非文件")
    return dict(path=normalized(p), name=p.name, role=role(p), exists=True,
                size=st.st_size, mtime_ns=st.st_mtime_ns)


def weak_identity(path, companions=()):
    from .image_io import IMAGE_EXTS, RAW_EXTS
    originals = [str(path), *map(str, companions)]
    if len(set(map(normalized, originals))) != len(originals):
        raise ValueError("照片伴随集合重复")
    files = [attributes(p) for p in originals]
    if not all(p["exists"] for p in files):
        raise ValueError("原照片缺失，不能确认文件名身份")
    sidecars = sorted({str(sidecar) for name in originals for sidecar in
                       (Path(name).with_suffix(".xmp"), Path(name).with_name(Path(name).name + ".xmp"))})
    stem = unicodedata.normalize("NFC", Path(path).stem).casefold()
    parent = Path(path).parent
    cache = _INVENTORIES.get()
    key = normalized(parent)
    candidates = cache.get(key) if cache is not None else None
    if candidates is None:
        candidates = {}
        for candidate in parent.iterdir():
            if candidate.suffix.lower() in IMAGE_EXTS | RAW_EXTS:
                candidates.setdefault(unicodedata.normalize("NFC", candidate.stem).casefold(), []).append(normalized(candidate))
        if cache is not None:
            cache[key] = candidates
    inventory = sorted(candidates.get(stem, []))
    # shortcut: same size+mtime replacements can escape this identity; use content for byte proof.
    return dict(kind="filename_attributes_v1", file_check_mode="filename", files=files,
                companions=sorted(map(normalized, companions)), inventory=inventory,
                sidecars=[attributes(p) for p in sidecars])


def weak_fingerprint(identity):
    return "filename:" + hashlib.sha256(json.dumps(identity, sort_keys=True,
        ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
