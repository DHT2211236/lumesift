"""Keep task identity and receipts at their original paths; project I/O onto a confirmed root."""
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path


_ROOTS = ContextVar("task_source_roots", default=())


def translate(value, old, new):
    if isinstance(value, str):
        if value == old:
            return new
        if value.startswith(old + os.sep):
            return new + value[len(old):]
    return value


def project(value, old, new):
    if isinstance(value, dict):
        return {translate(k, old, new): project(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [project(v, old, new) for v in value]
    if isinstance(value, tuple):
        return tuple(project(v, old, new) for v in value)
    return translate(value, old, new)


def home(state):
    return getattr(state, "_source_home", None) or state.folder


def roots(state):
    if state is None:
        return ()
    children = tuple(getattr(state, "_part_sessions", {}).values()) or (state,)
    return tuple(sorted({(s.folder, home(s)) for s in children if s.folder != home(s)},
                        key=lambda pair: -len(pair[0])))


def bind(state):
    return _ROOTS.set(roots(state))


def reset(token):
    _ROOTS.reset(token)


def logical(path):
    for actual, saved in _ROOTS.get():
        original = translate(path, actual, saved)
        if original != path:
            return original
    return path


def physical(path):
    matches = {translate(path, saved, actual) for actual, saved in _ROOTS.get()} - {path}
    if len(matches) > 1:
        raise ValueError("多个任务部分的原片位置不同，请在所属部分操作")
    return next(iter(matches), path)


def overlaps(a, b):
    return a == b or translate(a, b, "_") != a or translate(b, a, "_") != b


def _file_witness(name, root, *, optional=False):
    path = Path(name)
    if not path.is_relative_to(root) or path.is_symlink():
        raise ValueError("文件在所选目录外或是链接")
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("不是所选目录内的普通文件")
        info = path.stat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    return [str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def match(children, jobs, current, destination, projected):
    """Read-only verification against recorded originals and completed operation receipts."""
    from . import file_checks, rating_decisions_v2 as ratings

    result = dict(matched=0, missing=0, conflict=0, archived=0)
    witnesses = []
    with file_checks.attribute_scope():
        for child, preview in zip(children, projected):
            saved = home(child)
            records = {translate(item["path"], saved, current): project(item, saved, current)
                       for item in (jobs[child.job_id].input_manifest or [])}
            groups = {path: group for group in child.groups for path in group.images}
            if not records or not set(groups) <= records.keys():
                raise ValueError("原片清单不完整，不能安全更换位置")
            for path, item in records.items():
                if not Path(path).is_relative_to(current):
                    raise ValueError("存在原目录以外的照片，不能批量定位")
                group = groups.get(path)
                move = next((e for e in group.move_log if e.get("kind") == "score" and e.get("src") == path), None) if group else None
                write = group.rating_writes.get(path, {}) if group else {}
                decision = group.rating_decisions.get(path, {}) if group else {}
                try:
                    if move and child.mode == "move":
                        # A completed moved image must stay archived, even if the new root contains its duplicate.
                        related = [move]
                        for companion in item.get("companions", []):
                            record = next((e for e in group.move_log if e.get("kind") == "score_companion"
                                           and e.get("src") == companion), None)
                            if record is None:
                                raise ValueError("已移动照片缺少配对回执")
                            related.append(record)
                        root_token = bind(preview)
                        check_token = file_checks.bind(file_checks.operation(child))
                        try:
                            for entry in related:
                                projected_entry = project(entry, current, destination)
                                target = Path(projected_entry["dst"])
                                if not target.is_file():
                                    raise FileNotFoundError(target)
                                if not ratings.archive_identity_matches(projected_entry, "move"):
                                    raise ValueError("归档文件与回执不符")
                                witnesses.append([str(target), target.stat().st_ino, target.stat().st_mtime_ns])
                        finally:
                            file_checks._MODE.reset(check_token)
                            reset(root_token)
                        result["archived"] += 1
                        continue
                    weak = (child.operation_identities.get(path) or decision.get("weak_identity") or item.get("weak_identity"))
                    if write.get("status") == "written" and write.get("weak_identity_after"):
                        weak = write["weak_identity_after"]
                    baseline = project(weak, current, destination)
                    candidate = translate(path, current, destination)
                    companions = [translate(p, current, destination) for p in item.get("companions", [])]
                    originals = [candidate, *companions]
                    stats = {name: _file_witness(name, destination) for name in originals}
                    for target in map(Path, originals):
                        for sidecar in (target.with_suffix(".xmp"), target.with_name(target.name + ".xmp")):
                            stats[str(sidecar)] = _file_witness(str(sidecar), destination, optional=True)
                    if baseline:
                        proof = file_checks.weak_identity(candidate, companions)
                        if proof != baseline:
                            raise ValueError("照片属性或配对不一致")
                    else:
                        rows = [item, *item.get("companion_stats", [])]
                        if {r["path"] for r in rows} != {path, *item.get("companions", [])}:
                            raise ValueError("原配对清单不完整")
                        for row in rows:
                            name = translate(row["path"], current, destination)
                            if tuple(stats[name][3:5]) != (row.get("size"), row.get("mtime_ns")):
                                raise ValueError("照片属性不一致")
                    if file_checks.operation(child) == "content":
                        hashes = decision.get("file_identities") or ({path: decision["file_identity"]}
                                  if decision.get("file_identity") else {})
                        overrides = {field["path"]: field["after_hash"] for field in write.get("rating_fields", [])
                                     if write.get("status") == "written" and write.get("operation_check_mode") == "content"
                                     and "after_hash" in field}
                        if any((new_name := translate(name, current, destination)) not in stats
                               or (ratings.identity(new_name) if stats[new_name] else None) != digest
                               for name, digest in {**hashes, **overrides}.items()):
                            raise ValueError("照片内容不一致")
                        for name, stamp in (decision.get("file_stamps") or {}).items():
                            if name in overrides:
                                continue
                            new_name = translate(name, current, destination)
                            if new_name not in stats:
                                raise ValueError("原任务配对回执无效")
                            info = stats[new_name]
                            new_stamp = [info[3], info[4], info[5], info[2]] if info else None
                            if not (ratings._same_file_stamp(stamp, new_stamp) if hashes else stamp == new_stamp):
                                raise ValueError("照片属性与已接受评级不一致")
                    result["matched"] += 1
                    witnesses.append([decision.get("version"), write.get("status"), stats])
                except FileNotFoundError:
                    result["missing"] += 1
                except (OSError, ValueError):
                    result["conflict"] += 1
    token = hashlib.sha256(json.dumps([current, destination, sorted(c.job_id for c in children), result, witnesses],
                                     sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return dict(**result, can_use=bool(result["matched"] and not result["missing"] and not result["conflict"]), token=token)
