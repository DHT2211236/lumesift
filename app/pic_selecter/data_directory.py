"""原生启动器使用的目录核查与可回滚设置合并；不加载应用或修改照片。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid


def read_json(path):
    if path.is_symlink() or path.stat().st_size > 10_000_000:
        raise ValueError("目录记录过大或包含不支持的链接")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("目录记录格式无效")
    return value


def registry(root):
    value = read_json(root / "jobs_registry.json")
    jobs = value.get("jobs")
    if not isinstance(jobs, list) or any(not isinstance(j, dict) for j in jobs):
        raise ValueError("任务记录格式无效")
    return jobs


def locate(selected):
    root = Path(selected).expanduser().resolve(strict=True)
    candidates = [p for p in (root, root / "var", root / "app/var", root / "pianke-2.3/var")
                  if (p / "jobs_registry.json").is_file()]
    if len(candidates) != 1:
        raise ValueError("请选择含任务记录的数据目录，或其项目文件夹" if not candidates
                         else "发现多个数据目录，请直接选择需要使用的 var 文件夹")
    target = candidates[0].resolve()
    registry(target)
    if not os.access(target, os.R_OK | os.W_OK | os.X_OK):
        raise ValueError("所选目录不可读写，请检查目录权限或磁盘连接")
    return target


def configs(root):
    folder = root / "config"
    if folder.is_symlink():
        raise ValueError("配置目录不能是链接")
    result = {}
    if folder.exists():
        for path in sorted(folder.glob("*.json")):
            result[path.name] = read_json(path)
    providers = result.get("providers.json")
    if providers is not None:
        rows = providers.get("connections")
        if (providers.get("schema") != 1 or not isinstance(rows, list)
                or any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in rows)
                or len({row["id"] for row in rows}) != len(rows)):
            raise ValueError("供应商配置格式无效，请先恢复配置")
    return result


def merge_value(saved, current):
    if isinstance(saved, dict) and isinstance(current, dict):
        return {key: merge_value(saved[key], value) if key in saved else value
                for key, value in {**saved, **current}.items()}
    return current


def merged_configs(saved, current):
    merged = merge_value(saved, current)
    if "providers.json" in saved and "providers.json" in current:
        rows = {row["id"]: row for row in saved["providers.json"]["connections"]}
        def identity(row):
            return (row.get("base_url", "").rstrip("/"), row.get("api_key", ""),
                    row.get("model", ""), row.get("reasoning_effort", "auto"), row.get("quota_group", ""))
        for row in current["providers.json"]["connections"]:
            ident = row["id"]
            if ident not in rows and row.get("api_key"):
                ident = next((key for key, saved_row in rows.items() if identity(saved_row) == identity(row)), ident)
            rows[ident] = {**row, "id": ident}
        merged["providers.json"]["connections"] = list(rows.values())
    return merged


def inspect(current, selected):
    source = Path(current).expanduser().resolve()
    target = locate(selected)
    old, new = configs(source), configs(target)
    changes = sorted(name for name, value in old.items() if new.get(name) != value)
    conflicts = [name for name in changes if name in new]
    digest = hashlib.sha256()
    settings_digest = hashlib.sha256(json.dumps([old, new], sort_keys=True).encode()).hexdigest()
    for root, config in ((source, old), (target, new)):
        digest.update(str(root).encode())
        digest.update(json.dumps(config, sort_keys=True).encode())
        record = root / "jobs_registry.json"
        if record.exists():
            digest.update(record.read_bytes())
    return dict(path=str(target), tasks=len(registry(target)),
                current_tasks=len(registry(source)) if (source / "jobs_registry.json").exists() else 0,
                providers=len(merged_configs(new, old).get("providers.json", {}).get("connections", [])),
                changes=changes, conflicts=conflicts, same_directory=source == target,
                fingerprint=digest.hexdigest(), settings_fingerprint=settings_digest)


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".directory-switch-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def backup_config(root, destination):
    destination.mkdir(parents=True, mode=0o700)
    paths = [root / "jobs_registry.json", root / "backend.env"]
    folder = root / "config"
    if folder.exists():
        paths.extend(p for p in folder.iterdir() if p.is_file() and not p.name.endswith(("-wal", "-shm")))
    for path in paths:
        if not path.exists():
            continue
        if path.is_symlink():
            raise ValueError("配置文件不能是链接")
        to = destination / path.relative_to(root)
        to.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.suffix == ".sqlite3":
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2) as source_db:
                with sqlite3.connect(to) as destination_db:
                    source_db.backup(destination_db)
        else:
            shutil.copyfile(path, to)
        to.chmod(0o600)


def rollback(target, token):
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("回滚记录无效")
    target = Path(target).resolve(strict=True)
    backup = target / "directory_switch_backups" / token
    manifest = read_json(backup / "transaction.json")
    for name in manifest["changed"]:
        if Path(name).name != name or not name.endswith(".json"):
            raise ValueError("回滚文件名无效")
        previous = backup / "target/config" / name
        destination = target / "config" / name
        if previous.exists():
            atomic_json(destination, read_json(previous))
        else:
            destination.unlink(missing_ok=True)


def apply(current, selected, expected, merge=True):
    report = inspect(current, selected)
    if report["fingerprint"] != expected:
        raise ValueError("任务或设置已变化，请重新选择目录并确认")
    if report["same_directory"]:
        return {**report, "backup": ""}
    source, target = Path(current).resolve(), Path(report["path"])
    token = uuid.uuid4().hex
    backup = target / "directory_switch_backups" / token
    backup.mkdir(parents=True, mode=0o700)
    backup_config(source, backup / "current")
    backup_config(target, backup / "target")
    old, new = configs(source), configs(target)
    merged = merged_configs(new, old) if merge else new
    changed = sorted(name for name, value in merged.items() if new.get(name) != value)
    atomic_json(backup / "transaction.json", {"changed": changed, "current": str(source), "target": str(target)})
    try:
        for name in changed:
            atomic_json(target / "config" / name, merged[name])
    except Exception:
        rollback(target, token)
        raise
    return {**report, "backup": token}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--current", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected")
    parser.add_argument("--no-merge", action="store_true")
    parser.add_argument("--rollback")
    args = parser.parse_args()
    try:
        if args.rollback:
            rollback(args.target, args.rollback)
            result = {"ok": True}
        elif args.apply:
            result = apply(args.current, args.target, args.expected, not args.no_merge)
        else:
            result = inspect(args.current, args.target)
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error) as error:
        message = str(error) if type(error) is ValueError else "目录核查或设置保存失败：请检查目录、权限、磁盘空间及任务配置是否完整；原目录仍保留。"
        print(json.dumps({"error": message}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
