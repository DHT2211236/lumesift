"""Reconcile saved receipts without writing ratings, transferring or deleting photos."""
import copy
from pathlib import Path

from . import file_checks, file_transfers, rating_decisions_v2 as ratings
from .rater import companion_suffix


@file_transfers.for_state
def _evidence(state, path, target, mode, logged):
    try:
        return file_transfers.inspect(path, target, mode)
    except file_transfers.OwnershipError:
        raise
    except ValueError:
        # A recorded metadata write can legitimately supersede the transfer proof.
        if (logged and Path(logged["dst"]).parent == target and logged.get("after_hash")
                and ratings.archive_identity_matches(logged, mode)):
            return dict(status="committed", target=logged["dst"], hash=logged["after_hash"])
        raise


@file_checks.for_state
def reconcile(state, *, owner_for, target_for, save, report):
    plans, pending, failures = [], [], []
    for group in state.groups:
        owner = owner_for(state, group)
        if not Path(owner.folder).is_dir() or not Path(owner.archive_root).is_dir():
            failures.append(dict(path=owner.folder, reason="原目录或归档目录离线，请连接后重新核对"))
            continue
        for path in dict.fromkeys(group.images):
            decision = group.rating_decisions.get(path, {})
            if not ratings.valid_decision(decision, group.ai_scores.get(path)):
                continue
            report(path, "processing")
            try:
                target = target_for(owner, group, path)
                old = next((e for e in group.move_log if e.get("kind") == "score" and e.get("src") == path), None)
                evidence = _evidence(owner, path, target, owner.mode, old)
                if evidence is None:
                    if old:
                        dest = Path(old["dst"])
                        if dest.parent != target or not old.get("after_hash") or not ratings.archive_identity_matches(old, owner.mode):
                            raise ValueError("已归档文件缺失或变化，请保留现场并检查")
                        evidence = dict(status="committed", target=str(dest), hash=old["after_hash"])
                    elif (Path(path).is_file() and not (target / Path(path).name).exists()
                          and not (target / Path(path).name).is_symlink()):
                        evidence = dict(status="pending")
                    else:
                        raise ValueError("缺少可验证的文件转移记录，请核对源文件与目标文件")
                if evidence["status"] == "pending":
                    if old:
                        raise ValueError("移动记录与文件位置不一致，请保留记录并检查")
                    written = group.rating_writes.get(path, {})
                    overrides = {item["path"]: item["after_hash"] for item in written.get("rating_fields", [])
                                 if written.get("status") == "written" and "after_hash" in item}
                    ratings.verified_identities(owner, path, decision, overrides)
                    pending.append(path)
                    report(path, "skipped")
                    continue
                dest = Path(evidence["target"])
                if owner.mode == "move" and Path(path).exists():
                    if old or file_checks.current() != "filename" and file_transfers.digest(path) != evidence["hash"]:
                        raise ValueError("原位置和目标同时有文件，请核对冲突后继续")
                    if file_checks.current() == "filename":
                        _, receipt = file_transfers._read(path, target, owner.mode)
                        if not receipt or not file_transfers._matches(path, receipt, source=True):
                            raise ValueError("原文件属性与转移回执不符，请保留现场并检查")
                    pending.append(path)  # A verified copy not yet committed as a move.
                    report(path, "skipped")
                    continue
                if owner.mode == "copy" and not Path(path).is_file():
                    raise ValueError("原片无法访问，已保留归档副本")
                originals = list(dict.fromkeys([
                    *owner.companions.get(path, []),
                    *decision.get("original_ratings", {}),
                    *[f["path"] for f in group.rating_writes.get(path, {}).get("rating_fields", []) if f.get("after_hash")],
                ]))
                pairs, missing = [], []
                for companion in originals:
                    if companion == path:
                        continue
                    expected = dest.with_suffix(companion_suffix(companion))
                    logged = next((e for e in group.move_log if e.get("kind") == "score_companion"
                                   and e.get("src") == companion and e.get("dst") == str(expected)), None)
                    proof = _evidence(owner, companion, target, owner.mode, logged)
                    valid = bool(proof and proof["status"] == "committed" and proof["target"] == str(expected))
                    if not valid and logged and logged.get("after_hash"):
                        valid = ratings.archive_identity_matches(logged, owner.mode)
                    if valid and (owner.mode != "move" or not Path(companion).exists()):
                        pair = copy.deepcopy(logged) if logged else dict(
                            src=companion, dst=str(expected), kind="score_companion")
                        pair.setdefault("target_identity", [expected.stat().st_dev, expected.stat().st_ino])
                        pair["after_hash"] = ratings.operation_identity(expected)
                        pairs.append(pair)
                    elif (valid and owner.mode == "move" and Path(companion).is_file()
                          and (file_checks.current() == "filename" or file_transfers.digest(companion) == (proof or logged).get("hash", (logged or {}).get("after_hash")))):
                        missing.append(dict(path=companion, reason="伴随文件移动尚未提交"))
                    elif Path(companion).is_file() and not expected.exists() and not expected.is_symlink():
                        missing.append(dict(path=companion, reason="伴随文件尚未归档"))
                    else:
                        raise ValueError("伴随文件归档结果无法确认：" + companion)
                entry = copy.deepcopy(old) if old else dict(src=path, dst=str(dest), kind="score",
                    after_hash=evidence["hash"], evaluation_id=(group.ai_scores.get(path) or {}).get("evaluation_id"))
                entry["after_hash"] = evidence["hash"]
                entry.setdefault("target_identity", [dest.stat().st_dev, dest.stat().st_ino])
                entry["companion_failed"] = missing
                for pair in pairs:
                    if entry.get("operation_id"):
                        pair.setdefault("operation_id", entry["operation_id"])
                        pair.setdefault("operation_at", entry.get("operation_at", ""))
                entry.pop("verification_error", None)
                if owner.mode == "copy" and owner.selection_config.get("archive_layout") == "levels_0123":
                    entry.setdefault("rating_status", "pending")
                plans.append((owner, group, entry, pairs))
                complete = not missing and (owner.mode != "copy" or entry.get("rating_status") == "written"
                    or owner.selection_config.get("archive_layout") != "levels_0123")
                if not complete:
                    pending.append(path)
                report(path, "completed" if complete else "skipped")
            except (OSError, ValueError) as exc:
                failures.append(dict(path=path, reason=str(exc)))
                report(path, "failed")
    if failures:
        return dict(ok=False, recovery_required=True, failed=failures,
                    error="部分归档文件无法确认，请检查目录或冲突文件后重新核对")
    previous = [(group, copy.deepcopy(group.move_log)) for group in state.groups]
    try:
        for owner, group, entry, pairs in plans:
            group.move_log = [e for e in group.move_log if not (e.get("kind") == "score" and e.get("src") == entry["src"])]
            group.move_log.append(entry)
            for pair in pairs:
                group.move_log = [e for e in group.move_log if not (e.get("src") == pair["src"] and e.get("kind") == "score_companion")]
                group.move_log.append(pair)
        save(state)
        for owner, group, entry, pairs in plans:
            owner._archive_uncommitted = getattr(owner, "_archive_uncommitted", set()) - {entry["src"]}
    except (OSError, ValueError):
        for group, log in previous:
            group.move_log = log
        raise
    return dict(ok=True, recovered=True, failed=[], pending_paths=pending,
                message=f"已核对文件；{len(pending)} 张尚未完成归档，可在确认后继续。未移动或改写照片。")
