"""Durable ownership of dedicated in-source outputs; never infer ownership from names."""
import json
import os
from pathlib import Path

from .edition import DATA
from . import source_relocation


def data_root():
    return DATA


def identity(path):
    p = Path(path)
    if p.is_symlink():
        raise ValueError("归档目录被替换为链接，请恢复原目录")
    st = p.stat()
    return [st.st_dev, st.st_ino]


def overlaps(folder, parent):
    source = Path(folder).resolve(strict=True)
    target = Path(parent).resolve(strict=True)
    # Directory identity also catches case aliases on case-insensitive volumes.
    sid = identity(source)
    return any(identity(p) == sid for p in (target, *target.parents))


def _record(owner):
    if not owner or not owner.isalnum():
        raise ValueError("任务归档身份无效")
    return data_root() / "archive_ownership" / (owner + ".json")


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())


def create(folder, parent, owner):
    parent = Path(parent).resolve(strict=True)
    root = parent / ("拾光归档-" + owner)
    root.mkdir()  # Exclusive: existing user directories are never adopted.
    record = dict(schema=2, owner=owner, folder=source_relocation.logical(str(Path(folder).resolve(strict=True))),
                  parent=source_relocation.logical(str(parent)), root=source_relocation.logical(str(root)), parent_identity=identity(parent),
                  root_identity=identity(root), source_identity=identity(Path(folder)))
    _write(root / ".shiguang-output.json", record)
    _write(_record(owner), record)
    return str(root)


def validate(root, owner, folder=None):
    record = json.loads(_record(owner).read_text(encoding="utf-8"))
    if (record.get("schema") != 2 or record.get("owner") != owner
            or record.get("root") != source_relocation.logical(str(root))
            or (folder is not None and record.get("folder") != source_relocation.logical(str(folder)))):
        raise ValueError("任务归档归属不匹配，请保留原任务记录")
    path = Path(root)
    if (str(path.resolve(strict=True)) != str(path)
            or identity(path)[1] != record["root_identity"][1]
            or identity(path.parent)[1] != record["parent_identity"][1]
            or identity(Path(folder or source_relocation.physical(record["folder"])))[1] != record["source_identity"][1]):
        raise ValueError("任务归档目录身份或链接已变化，请恢复原目录")
    marker = path / ".shiguang-output.json"
    if marker.is_symlink() or json.loads(marker.read_text(encoding="utf-8")) != record:
        raise ValueError("任务归档身份标记不匹配，请保留原任务记录")
    return record


def excluded_roots(folder=None):
    records = data_root() / "archive_ownership"
    result = set()
    if not records.exists():
        return result
    for entry in records.glob("*.json"):
        # Fail closed for broken durable records: silently rescanning output is unsafe.
        record = json.loads(entry.read_text(encoding="utf-8"))
        root = Path(source_relocation.physical(record["root"]))
        if folder is not None:
            source = Path(folder).resolve(strict=True)
            if not (root.is_relative_to(source) or source.is_relative_to(root)):
                continue
        if not root.exists() and not root.is_symlink():
            continue
        validate(str(root), record["owner"])
        result.add(root.resolve())
    return result


def prune(dirs, root, exclusions):
    dirs[:] = [d for d in dirs if not d.startswith(".") and
               (Path(root) / d).resolve() not in exclusions]
