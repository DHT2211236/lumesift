"""Write-ahead reversal of one archive operation; receipts survive every file boundary."""
from pathlib import Path

from . import file_checks, file_transfers, rating_decisions_v2 as ratings


def latest(state):
    entries = [e for g in state.groups for e in g.move_log if e.get("kind") == "score"]
    return max(entries, key=lambda e: e.get("operation_at", ""), default={}).get("operation_id")


@file_checks.for_state
@file_transfers.for_state
def undo(state, *, save, transfer, operation_id=None):
    operation_id = operation_id or latest(state)
    paths = set()
    for group in state.groups:
        entries = [entry for entry in group.move_log if entry.get("operation_id") == operation_id]
        paths.update(entry[key] for entry in entries for key in ("src", "dst"))
        if state.mode == "move":
            for entry in entries:
                if entry.get("kind") != "score":
                    continue
                path = entry["src"]
                paths.update(state.companions.get(entry["dst"], []))
                written = group.rating_writes.get(path, {})
                paths.update(ratings.operation_paths(state, path, written,
                    companions=group.rating_decisions.get(path, {}).get("original_ratings", {})))
    # Keep restored sources protected through rating restoration and the final
    # receipt save; releasing at each unlink would expose a rearchive gap.
    with file_transfers.operation_lock(*paths):
        return _undo(state, save=save, transfer=transfer, operation_id=operation_id)


@file_checks.for_state
@file_transfers.for_state
def undo_for_reanalysis(state, *, save, transfer):
    """Check every recorded transfer before reversing the first one."""
    folder, archive = Path(state.folder).resolve(), Path(state.archive_root).resolve()
    entries = [entry for group in state.groups for entry in group.move_log]
    if any(group.applied and not group.move_log and (group.winner or group.extra_winners or group.losers)
           for group in state.groups):
        raise ValueError("任务缺少完整的归档记录，请先核对原片和归档文件")
    paths = [entry[key] for entry in entries for key in ("src", "dst")]
    normalized = {file_checks.normalized(path).casefold() for path in paths}
    if len(normalized) != len(paths):
        raise ValueError("归档记录中有重叠文件，请先核对原片和归档文件")
    if state.mode == "move":
        for group in state.groups:
            for entry in group.move_log:
                if entry.get("kind") == "score":
                    path = entry["src"]
                    paths.extend(state.companions.get(entry["dst"], []))
                    paths.extend(ratings.operation_paths(state, path, group.rating_writes.get(path, {}),
                        companions=group.rating_decisions.get(path, {}).get("original_ratings", {})))
    with file_transfers.operation_lock(*paths):
        for entry in entries:
            source, target = Path(entry["src"]), Path(entry["dst"])
            if (not source.is_relative_to(folder) or not target.is_relative_to(archive)
                    or source.resolve() != source or target.resolve() != target):
                raise ValueError(f"归档路径已变化，已保留文件：{target.name}")
            if entry.get("kind") not in {"score", "score_companion", "winner", "winner_companion",
                                         "loser", "loser_companion"}:
                raise ValueError(f"缺少有效的归档回执，已保留文件：{target.name}")
            if state.mode == "copy" and not entry.get("generated"):
                _, receipt = file_transfers._read(source, target.parent, "copy")
                if not receipt or not file_transfers._matches(source, receipt, source=True):
                    raise ValueError(f"原片缺失或已变化，已保留副本：{target.name}")
            if entry.get("undo_status") == "restored":
                if (state.mode == "move" and not source.is_file()) or (state.mode == "copy" and target.exists()):
                    raise ValueError(f"已撤销的文件位置发生变化，请核对：{target.name}")
                continue
            if not target.exists() and not target.is_symlink():
                if state.mode == "copy" and (entry.get("undo_status") == "deleting" or
                        entry.get("generated") and entry.get("pending_after_hash")):
                    continue
                if state.mode == "move" and entry.get("undo_status") == "moving" and _restored(entry):
                    continue
            if (state.mode == "move" and (source.exists() or source.is_symlink())
                    and not (entry.get("undo_status") == "moving" and _restored(entry))):
                raise ValueError(f"原位置已有同名文件：{source.name}")
            if not _archive_matches(entry, state.mode):
                raise ValueError(f"归档文件缺失或已变化，已保留文件：{target.name}")
        return _undo(state, save=save, transfer=transfer, operation_id=None, reanalysis=True)


def _archive_matches(entry, mode):
    if entry.get("kind") in {"score", "score_companion"}:
        return ratings.archive_identity_matches(entry, mode)
    proof = file_transfers.inspect(entry["src"], Path(entry["dst"]).parent, mode)
    return bool(proof and proof["status"] == "committed" and proof["target"] == entry["dst"])


def _undo(state, *, save, transfer, operation_id, reanalysis=False):
    restored, failed, ratings_restored = [], [], []
    for group in state.groups:
        entries = list(group.move_log) if reanalysis else [e for e in group.move_log if e.get("operation_id") == operation_id]
        if not entries:
            continue
        matches = _archive_matches if reanalysis else ratings.archive_identity_matches
        failure_count = len(failed)
        for entry in entries:
            source, target = Path(entry["src"]), Path(entry["dst"])
            try:
                if not Path(state.folder).is_dir() or not Path(state.archive_root).is_dir():
                    raise ValueError("原目录或归档目录离线，请连接后继续撤销")
                if entry.get("undo_status") == "restored":
                    current = ratings.operation_identity(source)
                    fields = [item for record in group.rating_writes.values()
                              for item in (record.get("operation_rating_fields") or record.get("rating_fields", []))]
                    restored_metadata = entry.get("undo_rating_started") and any(
                        f["path"] == str(source) and "restore_hash" in f and f["restore_hash"] == current for f in fields)
                    if state.mode == "move" and not (current == entry.get("undo_after_hash") or restored_metadata or _restored(entry)):
                        raise ValueError("已移回的原文件发生变化，已保留记录")
                    continue
                if state.mode == "copy":
                    if not source.is_file() and not entry.get("generated"):
                        raise ValueError("原片缺失，保留归档副本")
                    if source.is_file():
                        _, receipt = file_transfers._read(source, target.parent, "copy")
                        if not receipt or not file_transfers._matches(source, receipt, source=True):
                            raise ValueError("原片已变化或缺少原片归档回执，保留归档副本")
                    if entry.get("generated") and entry.get("pending_after_hash") and not target.exists() and not target.is_symlink():
                        entry["undo_status"] = "restored"
                        save(state)
                        continue
                    if not target.exists() and not target.is_symlink() and entry.get("undo_status") == "deleting":
                        if reanalysis:
                            file_transfers._sync_directory(target.parent)
                        entry["undo_status"] = "restored"
                        save(state)
                        continue
                    if not matches(entry, state.mode):
                        raise ValueError("归档副本缺失或已修改，保留文件与撤销记录")
                    entry["undo_status"] = "deleting"
                    save(state)
                    if not matches(entry, state.mode):
                        raise ValueError("删除前归档副本发生变化，已停止撤销")
                    target.unlink()
                    if reanalysis:
                        file_transfers._sync_directory(target.parent)
                else:
                    if not target.exists():
                        if entry.get("undo_status") != "moving" or not _restored(entry):
                            raise ValueError("归档目标缺失，无法确认原文件已移回")
                    else:
                        if (source.exists() or source.is_symlink()) and not (
                                reanalysis and entry.get("undo_status") == "moving" and _restored(entry)):
                            raise ValueError("原位置已有文件，请解决同名冲突后继续撤销")
                        if not matches(entry, state.mode):
                            raise ValueError("归档文件已修改，保留文件与撤销记录")
                        entry["undo_status"] = "moving"
                        entry["undo_target"] = str(source)
                        save(state)
                        ok, reason = transfer(str(target), source, "move")
                        if not ok:
                            raise ValueError(reason)
                        if not _restored(entry):
                            raise ValueError("移回文件缺少完整归档回执，已保留记录")
                    if str(target) in state.meta:
                        state.meta[str(source)] = state.meta.pop(str(target))
                entry["undo_status"] = "restored"
                entry["undo_after_hash"] = ratings.operation_identity(source) if state.mode == "move" else None
                save(state)
            except (OSError, ValueError) as exc:
                failed.append(dict(path=str(target), reason=str(exc)))
        if len(failed) != failure_count or any(e.get("undo_status") != "restored" for e in entries):
            group.applied = False
            save(state)
            continue
        primary = [e for e in entries if e.get("kind") == "score"]
        if state.mode == "move":
            for entry in entries:
                entry["undo_rating_started"] = True
            for entry in primary:
                path = entry["src"]
                originals = group.rating_decisions.get(path, {}).get("original_ratings", {})
                state.companions.pop(entry["dst"], None)
                state.companions[path] = [p for p in originals if p != path]
                written = group.rating_writes.get(path, {})
                if file_checks.current() == "filename" and written.get("weak_identity_after"):
                    current = file_checks.weak_identity(path, state.companions.get(path, []))
                    existing = written.get("operation_rating_fields")
                    if existing:
                        try:
                            ratings._check_weak_transition(written["weak_identity_after"], current, existing)
                            if any(ratings.operation_identity(item["path"]) not in
                                   {item.get("after_hash"), item.get("restore_hash", item.get("after_hash"))}
                                   for item in existing):
                                raise ValueError("移回照片属性与撤销回执不符")
                        except ValueError as exc:
                            failed.append(dict(path=path, reason=str(exc)))
                        continue
                    if current != written["weak_identity_after"]:
                        failed.append(dict(path=path, reason="移回照片属性与写星回执不符"))
                        continue
                    fields = []
                    for item in written.get("rating_fields", []):
                        moved = next((e for e in entries if e["src"] == item["path"]), None)
                        proof = file_checks.operation_identity(item["path"])
                        if proof is not None and (not moved or not _restored(moved)):
                            failed.append(dict(path=item["path"], reason="移回写星文件缺少独占归档回执"))
                            break
                        fields.append(dict(item, before_hash=item.get("operation_before", item["before_hash"]),
                                           after_hash=proof, write_hash=proof))
                    else:
                        written.setdefault("operation_rating_fields", fields)
            save(state)
            result = ratings.undo(state, save, [ratings.photo_id(e["src"]) for e in primary])
            failed.extend(result["failed"])
            ratings_restored.extend(result["restored"])
            if len(failed) != failure_count or any(group.rating_writes.get(e["src"], {}).get("status") in
                    {"written", "writing", "failed"} for e in primary):
                continue
            if reanalysis:
                original_paths = {e["dst"]: e["src"] for e in entries}
                for entry in entries:
                    if entry["kind"] in {"winner", "loser"}:
                        prior = state.companions.pop(entry["dst"], [])
                        if prior:
                            state.companions[entry["src"]] = [original_paths.get(path, path) for path in prior]
                group.winner = original_paths.get(group.winner, group.winner)
                for name in ("extra_winners", "losers"):
                    setattr(group, name, [original_paths.get(path, path) for path in getattr(group, name)])
        group.move_log = [e for e in group.move_log if e not in entries]
        group.applied = False
        restored.extend(e["src"] for e in primary)
        save(state)
    return dict(ok=not failed, operation_id=operation_id, restored=restored,
                ratings_restored=ratings_restored, failed=failed)


def _restored(entry):
    proof = file_transfers.inspect(entry["dst"], Path(entry["src"]).parent, "move")
    return bool(proof and proof["status"] == "committed" and proof["target"] == entry["src"])
