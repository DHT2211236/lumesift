"""分数接受和人工星级独立于选片/归档。写星仅记录原星级，不复制文件。"""
import copy
import hashlib
import shutil
import stat
import uuid
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import file_checks
from .edition import DATA
from .rater import (read_rating, write_rating, rating_write_paths, read_rating_fields,
                    rating_bytes, _atomic_metadata, _MS_RATING, sidecar_path)
from .rater import metadata_receipt
from .scoring_v42 import photo_id
from .edition import assert_no_legacy_conflict
from .rater import _ACCEPT_RESOLUTION, acceptance_resolution


def stamp():
    return datetime.now(timezone.utc).isoformat()


def identity(path):
    p = Path(path)
    if not p.exists():
        return None
    digest = hashlib.sha256()
    with p.open("rb") as stream:
        while block := stream.read(1024*1024):
            digest.update(block)
    return digest.hexdigest()


def operation_identity(path):
    return file_checks.operation_identity(path) if file_checks.current() == "filename" else identity(path)


def archive_identity_matches(entry, mode):
    owned = [entry[key] for key in ("target_identity", "pending_target_identity") if entry.get(key)]
    if owned:
        from . import file_transfers
        if not any(file_transfers._owned(entry["dst"], proof) for proof in owned):
            return False
    current = operation_identity(entry["dst"])
    if current is not None and current in {entry.get("after_hash"), entry.get("pending_after_hash")}:
        return True
    if file_checks.current() != "filename":
        return False
    from . import file_transfers
    try:
        if str(entry.get("after_hash", "")).startswith("filename:"):
            return file_checks.operation_matches(entry["dst"], entry["after_hash"],
                devices=file_transfers.legacy_devices(entry["src"], Path(entry["dst"]).parent, mode))
        proof = file_transfers.inspect(entry["src"], Path(entry["dst"]).parent, mode)
        return bool(proof and proof["status"] == "committed" and proof["target"] == entry["dst"])
    except (OSError, ValueError):
        return False


@file_checks.for_state
def targets(state, path):
    scope = _ACCEPT_RESOLUTION.get()
    key = (id(state), path)
    if scope is not None and key in scope["targets"]:
        return scope["targets"][key]
    originals = list(dict.fromkeys([path]+list(state.companions.get(path, []))))
    if not Path(state.folder).is_dir():
        from . import photo_cache
        cached = photo_cache.lookup(path, state.companions.get(path, []), **({"file_check_mode": "filename"} if file_checks.saved(state) == "filename" else {}))
        if cached and cached.get('write_identities'):
            return originals, list(cached['write_identities'])
    affected = list(dict.fromkeys(str(p) for target in originals for p in (Path(target), sidecar_path(target))))
    if scope is not None:
        scope["targets"][key] = originals, affected
    return originals, affected


@file_checks.for_state
def identities(state, path):
    if not Path(state.folder).is_dir():
        from . import photo_cache
        cached = photo_cache.lookup(path, state.companions.get(path, []), **({"file_check_mode": "filename"} if file_checks.saved(state) == "filename" else {}))
        if cached and cached.get("write_identities"):
            return {p: cached["write_identities"].get(p) for p in targets(state, path)[1]}
    return {p: identity(p) for p in targets(state, path)[1]}


@file_checks.for_state
def file_stamps(state, path):
    stamps = {}
    for name in targets(state, path)[1]:
        try:
            st = Path(name).stat()
            stamps[name] = [st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino]
        except FileNotFoundError:
            stamps[name] = None
    return stamps


def _same_file_stamp(before, after):
    # Content verification below detects edits; SMB may update only ctime on read.
    return before == after or bool(before and after and all(before[i] == after[i] for i in (0, 1, 3)))


@file_checks.for_state
def acceptance_identity(state, path):
    """Reuse preview hashes; without a cache, defer reading image bytes until write."""
    from . import photo_cache
    cached = photo_cache.lookup(path, state.companions.get(path, []), **({"file_check_mode": "filename"} if file_checks.saved(state) == "filename" else {}))
    if file_checks.saved(state) == "filename":
        if not cached or cached.get("identity_kind") != "filename_attributes_v1" or not cached.get("weak_identity"):
            raise ValueError("缺少分析时文件名身份或属性已变化，请新建任务")
        current = file_checks.weak_identity(path, state.companions.get(path, []))
        if current != cached["weak_identity"]:
            raise ValueError("照片在分析后发生变化，请新建任务")
        scope = _ACCEPT_RESOLUTION.get()
        if scope is not None:
            scope["weak"].append((path, tuple(state.companions.get(path, [])), copy.deepcopy(current)))
        return {"weak_identity": copy.deepcopy(current)}, None
    originals, affected = targets(state, path)
    saved = (cached or {}).get("write_identities") or {}
    if not Path(state.folder).is_dir():
        return ({p: saved.get(p) for p in affected}, None)
    stamps = file_stamps(state, path)
    hashes = None
    if all(saved.get(p) for p in originals):
        hashes = {p: saved.get(p) for p in affected}
    if file_stamps(state, path) != stamps:
        raise ValueError("文件在接受评级期间发生变化，请刷新后重试")
    return hashes, stamps


@file_checks.for_state
def verified_identities(state, path, decision, overrides=None):
    """Full verification belongs immediately before writing or archiving."""
    overrides = overrides or {}
    if file_checks.operation(state) == "filename":
        return verified_weak_identity(state, path, decision, overrides)
    before = file_stamps(state, path)
    saved_stamps = decision.get("file_stamps")
    has_saved_hash = bool(decision.get("file_identities") or decision.get("file_identity"))
    upgrade_weak = (not has_saved_hash and not (saved_stamps or {}).get(path)
                    and bool(decision.get("weak_identity")) and not overrides)
    if upgrade_weak:
        # A filename-only analysis has no historical hash. Verify its saved
        # attributes before using a fresh content proof for this operation.
        verified_weak_identity(state, path, decision, {})
    if saved_stamps is not None and any(
            not (_same_file_stamp(saved_stamps.get(name), before.get(name)) if has_saved_hash
                 else saved_stamps.get(name) == before.get(name))
            for name in saved_stamps.keys() | before.keys() if name not in overrides):
        raise ValueError("文件在决定后发生变化，已跳过以保护新修改")
    current = identities(state, path)
    after = file_stamps(state, path)
    if before.keys() != after.keys() or any(not _same_file_stamp(before[name], after[name]) for name in before):
        raise ValueError("文件在校验期间发生变化，已跳过以保护新修改")
    if any(name not in current or current[name] != digest for name, digest in overrides.items()):
        raise ValueError("写星后文件发生变化，已跳过以保护新修改")
    expected = decision.get("file_identities")
    if expected is not None:
        if not all(isinstance(expected.get(p), str) and len(expected[p]) == 64 for p in targets(state, path)[0]):
            raise ValueError("原片内容身份缺失或损坏")
        expected = {**expected, **overrides}
        if any(current.get(name) != expected.get(name) for name in current.keys() | expected.keys()):
            raise ValueError("文件在决定后发生变化，已跳过以保护新修改")
    elif decision.get("file_identity"):
        if current.get(path) != decision["file_identity"]:
            raise ValueError("文件在决定后发生变化，已跳过以保护新修改")
    elif not upgrade_weak and not (saved_stamps or {}).get(path):
        raise ValueError("缺少原片身份，请重新接受评级")
    if any(current.get(p) is None for p in targets(state, path)[0]):
        raise ValueError("原照片磁盘离线或文件缺失，连接磁盘后再操作")
    return current


def _weak_files(value):
    if not isinstance(value, dict) or value.get("kind") != "filename_attributes_v1":
        raise ValueError("文件名身份缺失或损坏，请新建任务")
    try:
        files = value["files"] + value["sidecars"]
        if (not value["files"] or value.get("file_check_mode") != "filename"
                or not isinstance(value["companions"], list) or not isinstance(value["inventory"], list)
                or any(not isinstance(p.get("path"), str) or not isinstance(p.get("name"), str)
                       or type(p.get("exists")) is not bool or not isinstance(p.get("role"), str)
                       or p["exists"] and (type(p.get("size")) is not int or type(p.get("mtime_ns")) is not int)
                       for p in files)):
            raise ValueError("文件名身份缺失或损坏，请新建任务")
        records = {p["path"]: p for p in files}
        if len(records) != len(files):
            raise ValueError("文件名身份重复，请新建任务")
        return records
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("文件名身份缺失或损坏，请新建任务") from exc


def _check_weak_transition(before, after, fields):
    old, new = _weak_files(before), _weak_files(after)
    if ({k: v for k, v in before.items() if k not in {"files", "sidecars"}}
            != {k: v for k, v in after.items() if k not in {"files", "sidecars"}} or old.keys() != new.keys()):
        raise ValueError("写星回执与照片路径或伴随集合不一致")
    allowed = {file_checks.normalized(p["path"]) for p in fields}
    if any(old[p] != new[p] for p in old if p not in allowed):
        raise ValueError("写星期间其他文件发生变化，不能更新身份")


def verified_weak_identity(state, path, decision, overrides):
    baseline = getattr(state, "operation_identities", {}).get(path) or decision.get("weak_identity")
    _weak_files(baseline)
    if not getattr(state, "operation_identities", {}).get(path) and decision.get("file_check_mode") != "filename":
        raise ValueError("决定与保存的检查方式不一致")
    current = file_checks.weak_identity(path, state.companions.get(path, []))
    if overrides:
        record = next((g.rating_writes.get(path, {}) for g in state.groups if path in g.images), {})
        fields = record.get("rating_fields", [])
        if (record.get("status") != "written" or record.get("version") != decision.get("version")
                or record.get("weak_identity_before") != baseline or not record.get("weak_identity_after")
                or record.get("undo_kind") != "rating_fields_v1"
                or overrides != {p["path"]: p["after_hash"] for p in fields if "after_hash" in p}):
            raise ValueError("写星身份回执缺失或无效")
        _check_weak_transition(baseline, record["weak_identity_after"], fields)
        for item in fields:
            if ("after_hash" not in item or item["after_hash"] not in {item.get("before_hash"), item.get("write_hash")}
                    or operation_identity(item["path"]) != item["after_hash"]):
                raise ValueError("写星回执内容校验失败")
        baseline = record["weak_identity_after"]
    if baseline != current:
        raise ValueError("照片路径、属性或伴随集合在分析后发生变化，请新建任务")
    return current


def formal(score):
    from .star_rules import valid_original
    from .scoring_ordinal import valid_record
    if valid_record(score) or (isinstance(score, dict) and valid_original(score)):
        return True
    return (isinstance(score, dict) and score.get("score_status") == "scored"
            and score.get("review_required") is not True and type(score.get("total_score")) in (float, int)
            and 0 <= score["total_score"] <= 100 and type(score.get("stars")) is int and 1 <= score["stars"] <= 4
            and bool(score.get("evaluation_id")))


def valid_decision(decision, score):
    return (not decision.get("arena_pending") and type(decision.get("effective_stars")) is int and 0 <= decision["effective_stars"] <= 5 and
            (decision.get("manual_stars") is not None or
             (formal(score) and decision.get("accepted_evaluation_id") == score["evaluation_id"])))


def original_ratings(path, companions=()):
    from . import photo_cache
    files = list(dict.fromkeys([path, *companions]))
    cached = photo_cache.lookup(path, companions)
    if cached and set(cached.get("original_ratings", {})) == set(files):
        return dict(cached["original_ratings"])
    values = {}
    for target in files:
        if Path(target).is_file():
            values[target] = read_rating(target)
        else:
            cached = photo_cache.lookup(target, []) or (photo_cache.lookup(path, companions) if target == path else {})
            values[target] = (cached or {}).get("original_stars")
    return values


def archive_level(group, path):
    d = group.rating_decisions.get(path, {})
    if d.get("arena_pending"):
        return None
    if type(d.get("archive_stars")) is int and 0 <= d["archive_stars"] <= 5:
        return d["archive_stars"]
    if d.get("rating_source") in {"manual_reject", "manual_arena"} and d.get("archive_level") in {0, 3}:
        return d["archive_level"]
    from .scoring_ordinal import valid_record, FIVE_EXPERIMENTS
    sc = group.ai_scores.get(path)
    if valid_record(sc) and sc.get("experiment_id", "baseline") not in FIVE_EXPERIMENTS and d.get("accepted_evaluation_id") == sc["evaluation_id"]:
        return sc["ordinal_result"]["prediction"] + 1
    return None


@file_checks.for_state
def capture_originals(state, group, path):
    """一次保存每个原文件的星级；后续写星、归档不能改变这份快照。"""
    decision = group.rating_decisions.setdefault(path, {})
    if "original_ratings" not in decision:
        score = group.ai_scores.get(path) or {}
        originals = score.get("original_ratings") or original_ratings(path, state.companions.get(path, []))
        decision["original_ratings"] = dict(originals)
        decision.setdefault("original_stars", originals.get(path))
    return decision


def preserve_original(state, decision):
    if type(decision.get("preserve_original_override")) is bool:
        return decision["preserve_original_override"]
    if "preserve_original" in decision:
        return bool(decision["preserve_original"])
    return (state.selection_config.get("rating_policy", "preserve_manual") == "preserve_manual"
            and any((v or 0) > 0 for v in decision.get("original_ratings", {}).values()))


def protection_locked(group, path):
    return bool(group.applied or group.move_log or group.rating_writes.get(path, {}).get("status") in {"writing", "written", "failed"})


def can_undo(record, *, verify_files=True):
    if record.get("status") not in {"written", "failed", "writing"}:
        return False
    if record.get("no_changes") is True and record.get("backups") == []:
        return True
    if record.get("undo_kind") == "rating_fields_v1":
        return bool(record.get("rating_fields")) and all(
            isinstance(item.get("original_fields"), dict)
            and set(item["original_fields"]) == {"xmp", "microsoft"}
            for item in record["rating_fields"])
    if not record.get("backups"):
        return False
    try:
        return all(not b.get("exists") or bool(b.get("backup")) and
                   (not verify_files or Path(b["backup"]).is_file()) for b in record["backups"])
    except OSError:
        return False


def saved_originals(group, path, companions=()):
    """Display only complete saved snapshots; an explicit None means recorded unrated."""
    files = {path, *companions}
    for record in (group.rating_decisions.get(path, {}), group.ai_scores.get(path) or {}):
        values = record.get("original_ratings")
        if (isinstance(values, dict) and files <= values.keys()
                and all(v is None or type(v) is int and 0 <= v <= 5 for v in values.values())):
            return {p: values[p] for p in files}
    return None


def saved_photo_id(*records):
    values = [r["photo_id"] for r in records if isinstance(r, dict) and r.get("photo_id") is not None]
    if any(not isinstance(v, str) for v in values):
        return None
    ids = set(values)
    if len(ids) == 1:
        pid = ids.pop()
        if isinstance(pid, str) and len(pid) == 24 and all(c in "0123456789abcdef" for c in pid):
            return pid
    return None


def verified_photo_id(group, path, pid=None):
    pid = photo_id(path) if pid is None else pid
    records = (group.rating_decisions.get(path), group.ai_scores.get(path), group.rating_writes.get(path))
    if any(isinstance(r, dict) and r.get("photo_id") is not None and r["photo_id"] != pid for r in records):
        raise ValueError("保存的照片ID与原有算法不一致，请核对任务记录后再操作")
    return pid


def protection_can_locate(group, path):
    return all(record.get("photo_id") is None for record in (
        group.rating_decisions.get(path, {}), group.ai_scores.get(path) or {}, group.rating_writes.get(path, {})))


def view(group, path, state=None):
    decision = group.rating_decisions.get(path, {})
    sc = group.ai_scores.get(path)
    companions = state.companions.get(path, []) if state is not None else []
    originals = saved_originals(group, path, companions)
    original = max((v or 0 for v in originals.values()), default=0) if originals is not None else None
    # Legacy scalar snapshots describe only the main file, not unknown companions.
    if originals is None and not companions:
        for record in (decision, sc or {}):
            if type(record.get("original_stars")) is int and 0 <= record["original_stars"] <= 5:
                original = record["original_stars"]
                break
    protection = dict(decision)
    protection["original_ratings"] = originals if originals is not None else ({path: original} if original is not None else {})
    shown = copy.deepcopy(decision)
    shown["is_backup"] = bool(shown.get("is_backup", shown.get("rating_source") == "manual_backup"))
    pid = saved_photo_id(decision, sc, group.rating_writes.get(path))
    return {"photo_id": pid, "photo_id_known": pid is not None, "rating_decision": shown, "is_backup": shown["is_backup"],
            "original_stars": original, "original_stars_known": original is not None,
            "preserve_original": preserve_original(state, protection) if state is not None else bool(decision.get("preserve_original")),
            "rating_protection_locked": protection_locked(group, path),
            "rating_protection_can_locate": pid is None and protection_can_locate(group, path),
            "effective_stars": None if decision.get("arena_pending") else decision.get("effective_stars"), "rating_source": decision.get("rating_source"),
            "score_accepted": bool(not decision.get("arena_pending") and formal(sc) and decision.get("accepted_evaluation_id") == sc["evaluation_id"]),
            "can_write_rating": pid is not None and valid_decision(decision, sc),
            "rating_write_state": _rating_write_state(group, path),
            "can_undo_rating": can_undo(group.rating_writes.get(path, {}), verify_files=False),
            "rating_write": copy.deepcopy(group.rating_writes.get(path, {}))}


def archive_status(state, group, path):
    """One photo's saved receipt, not the unrelated members' group flag."""
    entry = next((e for e in group.move_log if e.get("src") == path and e.get("kind") == "score"), None)
    if entry is None:
        return "completed" if group.applied and not state.pipeline_version else "pending"
    if entry.get("verification_error") or any(e.get("verification_error") and e.get("kind") == "score_companion"
            and Path(e["dst"]).parent == Path(entry["dst"]).parent
            and Path(e["dst"]).name.startswith(Path(entry["dst"]).stem + ".") for e in group.move_log):
        return "conflict"
    if (entry.get("companion_failed") or (state.mode == "copy"
            and state.selection_config.get("archive_layout") == "levels_0123"
            and entry.get("rating_status") != "written")):
        return "partial"
    if path in getattr(state, "_archive_uncommitted", set()):
        return "pending"
    return "completed"


def progress(state, group):
    """Derive task progress from the same per-photo versions used by writes."""
    confirmed = bool(group.images) and all(valid_decision(group.rating_decisions.get(p, {}), group.ai_scores.get(p)) for p in group.images)
    complete = bool(group.applied)
    if state.mode == "rate":
        complete = confirmed and all(
            bool(group.rating_decisions[p].get("version"))
            and group.rating_writes.get(p, {}).get("status") == "written"
            and group.rating_writes[p].get("version") == group.rating_decisions[p].get("version")
            for p in group.images)
    return {"confirmed": confirmed, "complete": complete}


def _protection_sources(owner, path):
    from .source_relocation import _file_witness

    root = Path(owner.folder).resolve()
    try:
        files = [Path(name) for name in dict.fromkeys([path, *owner.companions.get(path, [])])]
        sidecars = dict.fromkeys(side for file in files for side in
                                (file.with_name(file.name + ".xmp"), file.with_suffix(".xmp")))
        witnesses = [_file_witness(name, root) for name in files]
        witnesses += [found for name in sidecars if (found := _file_witness(name, root, optional=True))]
        for name, *_ in witnesses:
            with Path(name).open("rb"):
                pass
        return witnesses
    except OSError as exc:
        raise ValueError("无法读取原片或配对文件，请连接原片磁盘并重试") from exc


@file_checks.for_state
def set_protection(state, pid, preserve, *, photo_path=None):
    if type(preserve) is not bool:
        raise ValueError("保留原星级必须为布尔值")
    if photo_path is not None:
        if pid is not None or not isinstance(photo_path, str):
            raise ValueError("照片定位信息无效，请刷新后再操作")
        if sum(photo_path in group.images for group in state.groups) != 1:
            raise ValueError("照片不属于当前任务或组记录重复")
    elif not isinstance(pid, str):
        raise ValueError("照片定位信息无效，请刷新后再操作")
    for group in state.groups:
        for path in group.images:
            if (path != photo_path if photo_path is not None else photo_id(path) != pid):
                continue
            if protection_locked(group, path):
                raise ValueError("本照片已写星或归档，请先撤销对应操作再调整原星级保护")
            if preserve and (not group.ai_picked and not group.finished and len(group.images) > 1
                             and (group.left or group.right or group.pending)):
                raise ValueError("此组正在擂台裁决，请完成裁决后再调整原星级保护")
            owner = getattr(state, "_part_sessions", {}).get(getattr(state, "_part_sources", {}).get(group.id), state)
            if photo_path is not None:
                if not protection_can_locate(group, path):
                    raise ValueError("照片身份记录已变化，请刷新后再操作")
                before = _protection_sources(owner, path)
            pid = verified_photo_id(group, path)
            if photo_path is not None:
                with acceptance_resolution():
                    d = capture_originals(owner, group, path)
                if before != _protection_sources(owner, path):
                    raise ValueError("文件在核对原星级时发生变化，请刷新后再操作")
            else:
                d = capture_originals(owner, group, path)
            d["photo_id"] = pid
            d["preserve_original_override"] = preserve
            if preserve and d.get("is_backup", d.get("rating_source") == "manual_backup"):
                d["is_backup"] = False
            sc = group.ai_scores.get(path)
            if valid_decision(d, sc):
                # 已接受的评级重新计算待写星级，不重新接受或请求 API。
                return accept(state, state.selection_config.get("rating_policy", "preserve_manual"), [], only_ids={pid})
            return {"updated": [pid]}
    raise ValueError("照片不属于当前任务")


@file_checks.for_state
def accept(state, policy, selected, *, only_ids=None, progress=None):
    previous = copy.deepcopy([g.rating_decisions for g in state.groups])
    try:
        with acceptance_resolution():
            if getattr(state, "_part_sessions", None):
                combined = {key: [] for key in ("accepted", "skipped", "unchanged")}
                all_ids = {photo_id(p) for g in state.groups for p in g.images}
                if not isinstance(selected, list) or any(not isinstance(pid, str) for pid in selected) or not set(selected) <= all_ids:
                    raise ValueError("所选照片不属于当前任务")
                total = len((all_ids if only_ids is None else all_ids & set(only_ids))
                            & (set(selected) if policy == "selected_backup" else all_ids))
                def child_progress(**values):
                    counts = {key: len(combined[key]) + values[key] for key in combined}
                    progress(**dict(values, **counts, processed=sum(counts.values()), total=total))
                for child in state._part_sessions.values():
                    ids = {photo_id(p) for g in child.groups for p in g.images}
                    chosen = [pid for pid in selected if pid in ids]
                    if policy == "selected_backup" and not chosen:
                        continue
                    result = accept(child, policy, chosen, only_ids=only_ids,
                                    progress=child_progress if progress else None)
                    for key in combined:
                        combined[key].extend(result[key])
                return combined
            return _accept(state, policy, selected, only_ids=only_ids, progress=progress)
    except Exception:
        for group, decisions in zip(state.groups, previous):
            group.rating_decisions = decisions
        raise


def _accept(state, policy, selected, *, only_ids=None, progress=None):
    from .star_rules import MAIN_ALT, ORIGINAL_5, valid_original
    if policy not in {"preserve_manual", "use_ai", "selected_backup", ORIGINAL_5}:
        raise ValueError("无效星级处理选项")
    ids = {p: photo_id(p) for g in state.groups for p in g.images}
    valid_ids = set(ids.values())
    if not isinstance(selected, list) or any(not isinstance(x, str) for x in selected) or not set(selected) <= valid_ids:
        raise ValueError("所选照片不属于当前任务")
    if policy == "selected_backup" and not selected:
        raise ValueError("请先勾选要标记或取消备用的照片")
    accepted, skipped, unchanged = [], [], []
    total = sum(1 for g in state.groups for p in g.images
                if (only_ids is None or ids[p] in only_ids)
                and (policy != "selected_backup" or ids[p] in selected))
    def report(stage):
        if progress:
            progress(stage=stage, processed=len(accepted)+len(skipped)+len(unchanged), total=total, accepted=len(accepted),
                     skipped=len(skipped), unchanged=len(unchanged))
    report("validating")
    for g in state.groups:
        for path in g.images:
            pid = ids[path]
            if only_ids is not None and pid not in only_ids:
                continue
            sc = g.ai_scores.get(path)
            prev = g.rating_decisions.get(path, {})
            d = copy.deepcopy(prev)
            is_formal = formal(sc)
            backup = policy == "selected_backup" and pid in selected
            if policy == "selected_backup" and not backup:
                continue
            if backup and view(g, path, state)["preserve_original"]:
                skipped.append({"photo_id": pid, "reason": "已保留原星级"})
                continue
            if not backup and not g.ai_picked and not g.finished and len(g.images) > 1 and (g.left or g.right or g.pending):
                skipped.append({"photo_id": pid, "reason": "此组还在擂台裁决"})
                continue
            report("accepting")
            try:
                verified_photo_id(g, path, pid)
            except ValueError as exc:
                skipped.append({"photo_id": pid, "reason": str(exc)})
                continue
            d["photo_id"] = pid
            if backup:
                d["is_backup"] = not bool(d.get("is_backup", d.get("rating_source") == "manual_backup"))
                d.update(previous=prev, operation_id=getattr(state, "_accept_operation_id", None), operation_at=stamp())
                g.rating_decisions[path] = d
                accepted.append(pid)
                continue
            arena = g.finished and g.review_status == "confirmed" and g.decision_source == "manual_arena"
            kept = arena and path in {g.winner, *g.extra_winners}
            rejected = (g.finished and g.review_status == "confirmed" and path in g.losers
                        and g.decision_source.startswith("manual"))
            if not is_formal and not backup and not rejected and not kept:
                skipped.append({"photo_id": pid, "reason": (sc or {}).get("score_status", "未评分")})
                continue
            if arena and d.pop("arena_pending", None):
                prev = {k: value for k, value in prev.items() if k != "arena_pending"}
            if "original_ratings" not in d:
                report("originals")
                originals = (sc or {}).get("original_ratings") or original_ratings(path, state.companions.get(path, []))
                original = originals.get(path)
                if not Path(state.folder).is_dir():
                    from . import photo_cache
                    cached = photo_cache.lookup(path, state.companions.get(path, []), **({"file_check_mode": "filename"} if file_checks.saved(state) == "filename" else {}))
                    if not cached or not cached.get("write_identities"):
                        skipped.append({"photo_id": pid, "code": "source_identity", "reason": "磁盘离线且缺少原片身份，请连接磁盘后接受分数"})
                        continue
                    original = cached.get("original_stars")
                d.update(original_stars=original, original_ratings=originals)
            if is_formal and not backup:
                d.update(accepted_evaluation_id=sc["evaluation_id"], accepted_at=d.get("accepted_at") if d.get("accepted_evaluation_id") == sc["evaluation_id"] else stamp())
            keep_original = d.get("preserve_original_override", not arena and policy == "preserve_manual"
                                  and any((v or 0) > 0 for v in d.get("original_ratings", {}).values()))
            if arena and not keep_original:
                d["preserve_original_override"] = False
            if kept:
                stars = 5 if state.selection_config.get("star_mapping", "123") in {"345", MAIN_ALT} else 3
                effective = (d.get("original_stars") or 0) if keep_original else stars
                d.update(manual_stars=stars, effective_stars=effective, rating_source="manual_arena", archive_level=3,
                         preserve_original=keep_original)
            elif rejected:
                original = d.get("original_stars")
                stars = original if keep_original and original and original > 0 else 0
                d.update(manual_stars=stars, effective_stars=stars, rating_source="manual_reject", archive_level=0,
                         preserve_original=keep_original)
            elif keep_original:
                d.update(manual_stars=d.get("original_stars") or 0, effective_stars=d.get("original_stars") or 0,
                         rating_source="manual_preserved", preserve_original=True)
            elif is_formal and (policy == "use_ai" or d.get("preserve_original_override") is False):
                d.update(manual_stars=None, effective_stars=sc["stars"], rating_source="ai")
                d["preserve_original"] = False
            elif d.get("manual_stars") is not None:
                d.update(effective_stars=d["manual_stars"], rating_source=d.get("rating_source") if d.get("rating_source", "").startswith("manual") else "manual_preserved")
            elif is_formal:
                d.update(effective_stars=sc["stars"], rating_source="ai", preserve_original=False)
            original_5 = is_formal and valid_original(sc) and not (kept or rejected)
            if original_5 and not keep_original:
                d.update(manual_stars=None, effective_stars=5, rating_source=ORIGINAL_5, preserve_original=False)
            if state.selection_config.get("star_mapping") == MAIN_ALT or original_5:
                d["archive_stars"] = 0 if rejected else d["manual_stars"] if kept else sc["stars"]
            elif rejected or kept:
                d.pop("archive_stars", None)
            comparable = lambda x: {k: v for k, v in x.items() if k not in {"photo_id", "version", "previous", "file_identity", "file_identities", "file_stamps", "decided_at", "weak_identity", "file_check_mode", "operation_id", "operation_at"}}
            if comparable(prev) == comparable(d):
                if prev.get("photo_id") is None:
                    # ID enrichment is not a new star decision; retain receipt/version guards.
                    g.rating_decisions[path] = {**prev, "photo_id": pid}
                unchanged.append(pid)
                continue
            try:
                report("identity")
                if arena and prev:
                    # Our write/undo advances decision proofs, not the original preview.
                    proof = verified_identities(state, path, prev)
                    file_identities, stamps = (({"weak_identity": proof}, None)
                        if file_checks.operation(state) == "filename" else (proof, file_stamps(state, path)))
                    scope = _ACCEPT_RESOLUTION.get()
                    if scope is not None and file_checks.operation(state) == "filename":
                        scope["weak"].append((path, tuple(state.companions.get(path, [])), copy.deepcopy(proof)))
                else:
                    file_identities, stamps = acceptance_identity(state, path)
            except (OSError, ValueError) as exc:
                skipped.append({"photo_id": pid, "code": "source_identity", "reason": str(exc)})
                continue
            weak = (file_identities or {}).get("weak_identity")
            if not weak and not (file_identities or {}).get(path) and not (stamps or {}).get(path):
                previous_identities = prev.get("file_identities") or {}
                if (not Path(state.folder).is_dir() and previous_identities.get(path)
                        and set(previous_identities) == set(file_identities)):
                    file_identities = dict(previous_identities)
                else:
                    skipped.append({"photo_id": pid, "code": "source_identity", "reason": "无法确认原片身份，请连接磁盘后接受分数"})
                    continue
            d.update(version=uuid.uuid4().hex, decided_at=stamp(), previous=prev, photo_id=pid,
                     file_identity=(file_identities or {}).get(path), file_identities=file_identities,
                     file_stamps=stamps, file_check_mode=file_checks.saved(state))
            d.update(operation_id=getattr(state, "_accept_operation_id", None), operation_at=stamp())
            if weak:
                d.update(weak_identity=weak, file_identities=None, file_identity=None)
            g.rating_decisions[path] = d
            accepted.append(pid)
    report("accepting")
    return {"accepted": accepted, "skipped": skipped, "unchanged": unchanged}


def operation_paths(state, path, record=None, companions=()):
    """Include both possible XMP names before resolution or metadata replacement."""
    originals = {str(path), *getattr(state, "companions", {}).get(path, []), *companions}
    paths = set(originals)
    for original in originals:
        target = Path(original)
        paths.update((str(target.with_suffix(".xmp")), str(target.with_name(target.name + ".xmp"))))
    for field in ("rating_fields", "operation_rating_fields", "backups"):
        for item in (record or {}).get(field, []):
            paths.update(item[key] for key in ("path", "backup") if item.get(key))
    return paths


_WRITE_ISSUES = {
    "unconfirmed": "尚未接受正式分数或人工定星",
    "completed": "此决定已写入",
    "decision_changed": "决定版本已变化，请刷新",
    "dry_run": "演练模式，不修改照片",
    "source_offline": "原片所在磁盘未连接",
    "source_missing": "找不到原片目录，请检查原挂载位置",
    "source_inaccessible": "无法访问原片目录或文件，请检查权限和磁盘连接",
    "primary_missing": "原片缺失",
    "companion_missing": "配对照片缺失，本组文件均未写星",
    "already_moved": "照片已移动归档，请在原任务查看归档记录",
    "recovery_required": "存在未完成写入记录，请先撤销该次写入再重试",
    "identity_conflict": "无法确认原片身份，未写入",
    "write_failed": "写入星级失败",
}


def _folder_issue(folder):
    path = Path(folder)
    try:
        return None if stat.S_ISDIR(path.stat().st_mode) else "source_missing"
    except (FileNotFoundError, NotADirectoryError):
        anchor = (Path(*path.parts[:3]) if len(path.parts) >= 3 and path.parts[:2] == ("/", "Volumes")
                  else Path(path.anchor) if path.drive else None)
        try:
            return "source_offline" if anchor and not anchor.is_dir() else "source_missing"
        except OSError:
            return "source_inaccessible"
    except OSError:
        return "source_inaccessible"


def _rating_write_state(group, path):
    decision, record = group.rating_decisions.get(path, {}), group.rating_writes.get(path, {})
    if not decision.get("version") or not valid_decision(decision, group.ai_scores.get(path)):
        return "unconfirmed"
    if record.get("version") == decision["version"] and record.get("status") == "written":
        return "completed"
    return "pending"


def _requested_photo_id(group, path, versions, folder_issue=None):
    saved = saved_photo_id(group.rating_decisions.get(path), group.ai_scores.get(path), group.rating_writes.get(path))
    # Preserve the requested identity when a changed symlink would resolve to a different path.
    return saved if saved in versions or folder_issue else photo_id(path)


def _write_issue(state, group, path, folder_issue):
    if state.dry_run:
        return "dry_run"
    if state.mode == "move" and any(entry.get("kind") == "score" and entry.get("src") == path
                                     and entry.get("undo_status") != "restored" for entry in group.move_log):
        return "already_moved"
    if folder_issue:
        return folder_issue
    try:
        for target in (path, *state.companions.get(path, [])):
            try:
                if stat.S_ISREG(Path(target).stat().st_mode):
                    continue
            except (FileNotFoundError, NotADirectoryError):
                pass
            return "primary_missing" if target == path else "companion_missing"
    except OSError:
        return "source_inaccessible"
    if group.rating_writes.get(path, {}).get("status") in {"writing", "failed"}:
        # An interruption may have committed part of the pair. Do not replay it.
        return "recovery_required"
    return None


def _issue(pid, code, reason=None):
    return {"photo_id": pid, "code": code, "reason": reason or _WRITE_ISSUES[code]}


def _write_result():
    return dict(written=[], preserved=[], skipped=[], failed=[], blocked=[],
                summary=dict(unconfirmed=0, completed=0, pending=0, ready=0, written=0,
                             preserved=0, failed=0, blocked=0, reasons=Counter()))


def _add_issue(result, pid, code, reason=None):
    item = _issue(pid, code, reason)
    summary = result["summary"]
    summary["reasons"][code] += 1
    if code == "write_failed":
        summary["failed"] += 1
        result["failed"].append(item)
    elif code in {"unconfirmed", "completed"}:
        summary[code] += 1
        result["skipped"].append(item)
    else:
        summary["blocked"] += 1
        result["blocked"].append(item)
        # Legacy callers use these fields to detect pending/unsafe writes.
        result["failed" if code in {"identity_conflict", "recovery_required"} else "skipped"].append(item)


def _combine_write_results(results):
    combined = _write_result()
    for result in results:
        for key in combined.keys() - {"summary"}:
            combined[key].extend(result[key])
        for key in combined["summary"].keys() - {"reasons"}:
            combined["summary"][key] += result["summary"][key]
        combined["summary"]["reasons"].update(result["summary"]["reasons"])
    return combined


def write_source_status(state, folder=None):
    """Check the saved source again without modifying state, metadata or file ownership."""
    if folder is not None and (not isinstance(folder, str) or not folder or Path(folder) != Path(state.folder)):
        raise ValueError("所选位置不是任务保存的原片目录，请把原盘重新连接到原挂载位置")
    children = list(getattr(state, "_part_sessions", {}).values()) or [state]
    folders = {name: _folder_issue(name) for name in dict.fromkeys(child.folder for child in children)}

    def inspect(child):
        result = _write_result()
        for group in child.groups:
            for path in group.images:
                status = _rating_write_state(group, path)
                if status != "pending":
                    result["summary"][status] += 1
                    continue
                result["summary"]["pending"] += 1
                issue = _write_issue(child, group, path, folders[str(child.folder)])
                if issue:
                    pid = saved_photo_id(group.rating_decisions.get(path), group.ai_scores.get(path))
                    _add_issue(result, pid, issue)
                else:
                    result["summary"]["ready"] += 1
        return result

    result = _combine_write_results(inspect(child) for child in children)
    return {"summary": result["summary"], "blocked": result["blocked"], "identity_verified": False,
            "sources": [{"folder": name, "code": code or "available"} for name, code in folders.items()]}


@file_checks.for_state
def write(state, save, versions):
    folder_issue = _folder_issue(state.folder)
    if state.dry_run or getattr(state, "_part_sessions", None) or folder_issue:
        return _write(state, save, versions, folder_issue)
    from .file_transfers import operation_lock
    paths = set()
    for group in state.groups:
        for path in group.images:
            if (_rating_write_state(group, path) == "pending"
                    and _requested_photo_id(group, path, versions) in versions):
                paths.update(operation_paths(state, path, group.rating_writes.get(path)))
    with operation_lock(*paths):
        return _write(state, save, versions, _folder_issue(state.folder))


def _write(state, save, versions, folder_issue):
    assert_no_legacy_conflict(state.folder)
    if getattr(state, "_part_sessions", None):
        operation_id = getattr(state, "_rating_operation_id", None) or uuid.uuid4().hex
        for child in state._part_sessions.values():
            child._rating_operation_id = operation_id
        return _combine_write_results(write(child, save, versions) for child in state._part_sessions.values())
    operation_id = getattr(state, "_rating_operation_id", None) or uuid.uuid4().hex
    result = _write_result()
    for g in state.groups:
        for path in g.images:
            d = g.rating_decisions.get(path, {})
            record = g.rating_writes.get(path, {})
            status = _rating_write_state(g, path)
            pid = _requested_photo_id(g, path, versions, folder_issue)
            if status == "unconfirmed":
                _add_issue(result, pid, status)
                continue
            if status == "completed" and (pid not in versions or versions[pid] == d["version"]):
                _add_issue(result, pid, status)
                continue
            if pid not in versions:
                continue
            result["summary"]["pending"] += 1
            if versions.get(pid) != d["version"]:
                _add_issue(result, pid, "decision_changed")
                continue
            issue = _write_issue(state, g, path, folder_issue)
            if issue:
                _add_issue(result, pid, issue)
                continue
            try:
                verified_photo_id(g, path)
                verified_identities(state, path, d)
            except (OSError, ValueError) as exc:
                _add_issue(result, pid, "identity_conflict", str(exc))
                continue
            result["summary"]["ready"] += 1
            fields = []
            try:
                target_paths, _ = targets(state, path)
                no_changes = bool(d.get("preserve_original"))
                # RAW/HIF only change their XMP; JPEG/PNG can also fall back to XMP.
                affected = [] if no_changes else list(dict.fromkeys(
                    item for target in target_paths for item in rating_write_paths(target)))
                record = {"photo_id": pid, "version": d["version"], "status": "writing", "target": d["effective_stars"],
                          "operation_id": operation_id,
                          "previous_rating": read_rating(path), "source": d["rating_source"], "backups": [],
                          "undo_kind": "rating_fields_v1", "rating_fields": fields,
                          "no_changes": no_changes, "at": stamp()}
                record["operation_check_mode"] = file_checks.operation(state)
                light = record["operation_check_mode"] == "filename"
                record["weak_identity_before"] = (copy.deepcopy(getattr(state, "operation_identities", {}).get(path) or d["weak_identity"])
                    if light else file_checks.weak_identity(path, state.companions.get(path, [])))
            except (OSError, ValueError, ET.ParseError) as exc:
                _add_issue(result, pid, "write_failed", str(exc))
                continue
            try:
                for affected_path in affected:
                    item = {"path": affected_path, "exists": Path(affected_path).exists(),
                            "original_fields": read_rating_fields(affected_path), "before_hash": operation_identity(affected_path),
                            "operation_before": file_checks.operation_identity(affected_path)}
                    try:
                        stars = d["effective_stars"]
                        if not light:
                            item["write_hash"] = hashlib.sha256(rating_bytes(affected_path,
                                {"xmp": str(stars), "microsoft": str(_MS_RATING[stars])})).hexdigest()
                    except (OSError, ValueError, ET.ParseError):
                        pass  # An embedded image can remain unchanged when XMP fallback is used.
                    fields.append(item)
                g.rating_writes[path] = record
                save(state)  # 写前日志成功落盘，才允许修改图片。
                if any(operation_identity(item["path"]) != item["before_hash"] for item in fields):
                    raise ValueError("写星前文件发生变化，已停止以保护新修改")
                for target in target_paths:
                    if d.get("preserve_original"):
                        continue
                    def prepared(dest, temporary, data):
                        item = next(item for item in fields if item["path"] == str(dest))
                        item["write_hash"] = file_checks.operation_stat_identity(dest, temporary.stat())
                        item["after_hash"] = item["write_hash"]
                        item["operation_after"] = item["write_hash"]
                        save(state)
                    with metadata_receipt(prepared if light else None):
                        error, _ = write_rating(target, d["effective_stars"])
                    if error:
                        raise OSError(error)
                    if read_rating(target) != d["effective_stars"]:
                        raise OSError("写入后读回星级不一致")
                for item in fields:
                    current = operation_identity(item["path"])
                    if not light and current not in {item["before_hash"], item.get("write_hash", item["before_hash"])}:
                        raise ValueError("写星期间文件发生变化，已停止以保护新修改")
                    item["after_hash"] = current
                    item["operation_after"] = file_checks.operation_identity(item["path"])
                    if light:
                        item["write_hash"] = current
                if light:
                    after = file_checks.weak_identity(path, state.companions.get(path, []))
                    _check_weak_transition(record["weak_identity_before"], after, fields)
                    record["weak_identity_after"] = after
                else:
                    record["weak_identity_after"] = file_checks.weak_identity(path, state.companions.get(path, []))
                record["status"] = "written"
                save(state)
                result["written"].append(pid)
                if no_changes:
                    result["preserved"].append(pid)
                    result["summary"]["preserved"] += 1
                else:
                    result["summary"]["written"] += 1
            except (OSError, ValueError, ET.ParseError) as exc:
                record.update(status="failed", error=str(exc))
                for item in fields:
                    current = operation_identity(item["path"])
                    if current in {item["before_hash"], item.get("write_hash", item["before_hash"])}:
                        item.setdefault("after_hash", current)
                g.rating_writes[path] = record
                save(state)
                _add_issue(result, pid, "write_failed", str(exc))
    return result


def _undo_rating_fields(record, state, save):
    # Persist intended restore hashes before touching files, so interrupted undo is repeatable.
    pending = []
    for item in record["rating_fields"]:
        current = operation_identity(item["path"])
        if current in {item["before_hash"], item.get("restore_hash", item["before_hash"])}:
            continue
        expected = {item["after_hash"]} if "after_hash" in item else {item.get("write_hash", item["before_hash"])}
        if current not in expected:
            raise ValueError("写入后文件已被其他操作修改，不能覆盖")
        # No previous XMP means only this operation's unchanged, newly created sidecar can be removed.
        data = rating_bytes(item["path"], item["original_fields"]) if item["exists"] else None
        restored_hash = (hashlib.sha256(data).hexdigest() if data is not None else None) if file_checks.current() == "content" else None
        if file_checks.current() == "content" and "restore_hash" in item and restored_hash != item["restore_hash"]:
            raise ValueError("撤销内容与已保存记录不一致")
        item["restore_hash"] = restored_hash
        pending.append((item, current, data))
    save(state)
    for item, previous_hash, data in pending:
        if operation_identity(item["path"]) != previous_hash:
            raise ValueError("撤销前文件发生变化，已停止以保护新修改")
        target = Path(item["path"])
        if data is None:
            target.unlink()
        else:
            if file_checks.current() == "filename":
                def prepared(temporary):
                    item["restore_hash"] = file_checks.operation_stat_identity(target, temporary.stat())
                    save(state)
                _atomic_metadata(target, data, before_replace=prepared)
            else:
                _atomic_metadata(target, data)
        if file_checks.current() == "filename":
            item["restore_hash"] = operation_identity(target)
            save(state)
        if operation_identity(target) != item["restore_hash"] or (data is not None and read_rating_fields(target) != item["original_fields"]):
            raise ValueError("撤销后原星级校验失败")


@file_checks.for_state
def undo(state, save, selected=None):
    if getattr(state, "_part_sessions", None):
        return _undo(state, save, selected)
    selected = latest_write_ids(state) if selected is None else selected
    from .file_transfers import operation_lock
    paths = set()
    for group in state.groups:
        for path, record in group.rating_writes.items():
            if photo_id(path) in selected and record.get("status") in {"written", "failed", "writing"}:
                paths.update(operation_paths(state, path, record))
    with operation_lock(*paths):
        return _undo(state, save, selected)


def _undo(state, save, selected=None):
    assert_no_legacy_conflict(state.folder)
    if getattr(state, "_part_sessions", None):
        if selected is None:
            selected = latest_write_ids(state)
        combined = {key: [] for key in ("restored", "failed")}
        for child in state._part_sessions.values():
            result = undo(child, save, selected)
            for key in combined:
                combined[key].extend(result[key])
        return combined
    if selected is None:
        selected = latest_write_ids(state)
    restored, failed = [], []
    for g in state.groups:
        for path, record in g.rating_writes.items():
            if selected is not None and photo_id(path) not in selected:
                continue
            if record.get("status") not in {"written", "failed", "writing"}:
                continue
            try:
                if not can_undo(record):
                    raise ValueError("写星撤销备份已清理或缺失，无法撤销；当前星级和评分不受影响")
                weak_before = None
                if file_checks.operation(state) == "filename":
                    if record.get("operation_check_mode") != "filename":
                        if "operation_rating_fields" not in record:
                            if (record.get("status") != "written" or not record.get("weak_identity_after")
                                    or any("operation_after" not in item or "operation_before" not in item
                                           or file_checks.operation_identity(item["path"]) != item["operation_after"]
                                           for item in record.get("rating_fields", []))
                                    or file_checks.weak_identity(path, state.companions.get(path, [])) != record["weak_identity_after"]):
                                raise ValueError("旧内容回执缺少文件名属性身份，不能自动撤销")
                            record["operation_rating_fields"] = [dict(item, before_hash=item["operation_before"],
                                after_hash=item["operation_after"], write_hash=item["operation_after"])
                                for item in record.get("rating_fields", [])]
                    if record.get("undo_kind") != "rating_fields_v1" or not record.get("weak_identity_before"):
                        raise ValueError("文件名模式撤销身份回执缺失")
                    weak_before = file_checks.weak_identity(path, state.companions.get(path, []))
                    _check_weak_transition(record["weak_identity_before"], weak_before, record["rating_fields"])
                if record.get("undo_kind") == "rating_fields_v1":
                    if not record.get("no_changes") and not all(Path(p).is_file() for p in targets(state, path)[0]):
                        raise ValueError("原照片磁盘离线或文件缺失，连接磁盘后再撤销")
                    _undo_rating_fields({**record, "rating_fields": record["operation_rating_fields"]}
                        if file_checks.operation(state) == "filename" and "operation_rating_fields" in record else record, state, save)
                backups = record.get("backups", [])
                for b in backups:
                    current = operation_identity(b["path"])
                    known = b.get("after_hash")
                    if current == b["before_hash"]:
                        pass  # 撤销后落盘中断，可幂等恢复日志。
                    elif known is None and record["status"] == "writing":
                        if current != b["before_hash"]:
                            raise ValueError("中断写入后文件发生变化，无法自动确认撤销范围")
                    elif current != known:
                        raise ValueError("写入后文件已被其他操作修改，不能覆盖")
                    if b["exists"] and operation_identity(b["backup"]) != b["before_hash"]:
                        raise ValueError("撤销备份缺失或损坏")
                for b in backups:
                    if b["exists"]:
                        shutil.copy2(b["backup"], b["path"])
                    elif Path(b["path"]).exists():
                        Path(b["path"]).unlink()  # 仅删除本次创建、hash已核对的边车。
                record["status"] = "undone"
                if weak_before is not None:
                    after = file_checks.weak_identity(path, state.companions.get(path, []))
                    _check_weak_transition(weak_before, after, record["rating_fields"])
                    if getattr(state, "operation_check_mode", ""):
                        state.operation_identities[path] = after
                    else:
                        g.rating_decisions[path]["weak_identity"] = after
                        g.rating_decisions[path]["file_identity"] = None
                        g.rating_decisions[path]["file_identities"] = None
                else:
                    g.rating_decisions[path]["file_identity"] = identity(path)
                    g.rating_decisions[path]["file_identities"] = identities(state, path)
                if not getattr(state, "operation_check_mode", ""):
                    g.rating_decisions[path].pop("file_stamps", None)
                save(state)
                restored.append(record["photo_id"])
            except (OSError, ValueError, ET.ParseError) as exc:
                failed.append({"photo_id": record["photo_id"], "reason": str(exc)})
    return {"restored": restored, "failed": failed}


def latest_write_ids(state):
    records = [(p, r) for g in state.groups for p, r in g.rating_writes.items()
               if r.get("status") in {"written", "failed", "writing"}]
    latest = max(records, key=lambda item: item[1].get("at", ""), default=(None, {}))[1]
    operation_id = latest.get("operation_id")
    return [photo_id(p) for p, record in records if record.get("operation_id") == operation_id]
