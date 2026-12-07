"""只清理登记过的本版本缓存；不遍历原照片、任务断点或归档目录。"""
import hashlib
import json
import errno
import os
import stat
from pathlib import Path


def inventory(data, project, *, include_models=False, preserve_analysis=False, include_rating_backups=False):
    data, project = Path(data), Path(project)
    analysis_names = {"analysis_previews", "evaluation_cache", "scores", "local_features", "local_matches", "local_picks"}
    task_reason = "未完成任务需要的分析与离线缓存"
    roots = [(data / name, label, task_reason if preserve_analysis and name in analysis_names else "") for name, label in (
        ("analysis_previews", "分析预览与离线照片"), ("evaluation_cache", "API分析缓存"),
        ("scores", "评分缓存"), ("logs", "调试日志"), ("pycache", "运行缓存"),
        ("tmp", "临时文件"), ("model_runtime", "本地模型运行缓存"), ("local_features", "局部特征缓存"),
        ("local_matches", "几何匹配缓存"), ("local_picks", "组内选优缓存"))]
    roots.append((data / "rating_backups", "写星撤销备份",
                  "旧版文件备份，清理后无法撤销对应旧写星操作，需单独勾选；新版原星级记录保留" if not include_rating_backups else ""))
    model_reason = "默认保留已下载模型" if not include_models else ""
    roots += [(project / "models", "已下载视觉模型", model_reason),
              (project / "var" / "local_models", "本版本本地选优模型", model_reason),
              (project / "__pycache__", "运行缓存", ""),
              (project / "pic_selecter" / "__pycache__", "运行缓存", "")]
    if (project / "release.json").is_file():
        # 发行包内的模型与程序只读；只清理当前用户下载或展开的副本。
        roots = [row for row in roots if row[0].is_relative_to(data)]
        roots.append((data / "models", "视觉模型缓存", model_reason))
    files = [(data / "config" / name, "模型与调度缓存", "") for name in (
        "model_image_probes.json", "scheduler.json", "concurrency.json")]
    work = data / "work"
    if work.is_dir() and not work.is_symlink():
        for folder in sorted(work.iterdir()):
            if not folder.is_dir() or folder.is_symlink():
                continue
            roots.extend((folder / "_shiguang2" / name, label,
                          task_reason if preserve_analysis and name == "thumbs" else "") for name, label in (
                ("thumbs", "照片缩略图"), ("jobs", "调试日志")))
            files.append((folder / ".pic_selecter_infos_cache.json", "图片特征缓存", task_reason if preserve_analysis else ""))
            files.extend((folder / "_shiguang2" / name, "调试日志", "") for name in (
                "log.txt", "log.txt.1", "log.txt.2", "skipped.log"))
    entries, errors, totals, preserved, notices = [], [], {}, {}, []
    def add(path, root, label, keep):
        if path in {project / "models" / "huggingface" / "token", project / "models" / "huggingface" / "stored_tokens"}:
            return
        try:
            st = path.lstat()
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                return
            size = st.st_size if stat.S_ISREG(st.st_mode) else 0
            if keep:
                key = (label, keep)
                preserved[key] = preserved.get(key, 0) + size
                return
            entries.append(dict(path=str(path), root=str(root), anchor=str(data if root.is_relative_to(data) else project), size=size, device=st.st_dev,
                                inode=st.st_ino, mtime_ns=st.st_mtime_ns, label=label))
            totals[label] = totals.get(label, 0) + size
        except FileNotFoundError:
            pass
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    for root, label, keep in roots:
        # 跳过指向别处的缓存目录，也不经过任何符号链接目录。
        anchor = data if root.is_relative_to(data) else project
        if root.is_symlink() or any(p.is_symlink() for p in root.parents if p != anchor and p.is_relative_to(anchor)):
            notices.append(f"已保留共享或链接目录（大小未计入统计，不影响清理完成）：{root}")
            continue
        if not root.is_dir():
            continue
        def walk_error(exc):
            errors.append(str(exc))
        for parent, dirs, names in os.walk(root, followlinks=False, onerror=walk_error):
            for name in list(dirs):
                p = Path(parent) / name
                if p.is_symlink():
                    add(p, root, label, keep)
                    dirs.remove(name)
            for name in names:
                add(Path(parent) / name, root, label, keep)
    for path, label, keep in files:
        if any(p.is_symlink() for p in (path.parent, *path.parent.parents)
               if p.is_relative_to(data)):
            notices.append(f"已保留共享或链接目录（大小未计入统计，不影响清理完成）：{path.parent}")
            continue
        add(path, path.parent, label, keep)
    entries.sort(key=lambda e: e["path"])
    revision = hashlib.sha256(json.dumps(dict(entries=entries, include_models=include_models,
                                              include_rating_backups=include_rating_backups,
                                              preserve_analysis=preserve_analysis), sort_keys=True).encode()).hexdigest()
    return dict(entries=entries, revision=revision, bytes=sum(totals.values()),
                categories=[dict(name=k, bytes=v) for k, v in totals.items()], errors=errors,
                preserved_bytes=sum(preserved.values()),
                preserved_categories=[dict(name=k[0], reason=k[1], bytes=v) for k, v in preserved.items()],
                notices=sorted(set(notices)))


def clear(plan):
    """通过不跟随链接的目录描述符删除；只处理清单里的文件，逐项核对身份。"""
    removed, size, errors, failed_paths = 0, 0, list(plan["errors"]), []
    failed = {}  # 类别 → 失败项数、大小、是否全为「设备忙」（V4 结果按类别说明）
    for entry in plan["entries"]:
        path, root = Path(entry["path"]), Path(entry["root"])
        descriptor = None
        try:
            anchor = Path(entry["anchor"])
            descriptor = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            parts = path.relative_to(anchor).parts
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            current = os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)
            if (current.st_dev, current.st_ino, current.st_mtime_ns) != (entry["device"], entry["inode"], entry["mtime_ns"]):
                raise OSError("清理期间文件变化，已保留")
            os.unlink(parts[-1], dir_fd=descriptor)
            removed += 1
            size += entry["size"]
        except FileNotFoundError:
            pass
        except OSError as exc:
            errors.append(f"{path}: {exc}")
            failed_paths.append(str(path))
            item = failed.setdefault(entry.get("label") or "其他缓存", dict(count=0, bytes=0, busy=True))
            item["count"] += 1
            item["bytes"] += entry["size"]
            item["busy"] = item["busy"] and exc.errno in {errno.EBUSY, errno.ETXTBSY}
        finally:
            if descriptor is not None:
                os.close(descriptor)
    return dict(removed_files=removed, removed_bytes=size, errors=errors, failed_paths=failed_paths,
                failed_categories=[dict(label=k, **v) for k, v in failed.items()],
                preserved_bytes=plan.get("preserved_bytes", 0),
                preserved_categories=plan.get("preserved_categories", []), notices=plan.get("notices", []))
