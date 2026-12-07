"""本地照片擂台选片工具。

启动:
    python app.py [--port 5058]

打开 http://localhost:5058，在网页里输入要处理的文件夹路径。
"""

from __future__ import annotations

import argparse
import copy
import contextlib
import errno
import gc
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from dataclasses import asdict, dataclass, field
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Optional

from flask import has_request_context, Flask, Response, abort, g, jsonify, request, send_file, send_from_directory
from PIL import Image, ImageOps
from itsdangerous import BadData, URLSafeTimedSerializer

from pic_selecter import grouper, llm_config, photo_cache
from pic_selecter import archive_paths, archive_progress, star_rules
from pic_selecter import image_io, file_checks, file_transfers, source_relocation
from pic_selecter import platform as platform_compat
from pic_selecter.rater import sidecar_path, companion_suffix, acceptance_resolution
from pic_selecter import cache_cleanup
from pic_selecter.edition import BUILD_NUMBER, DATA, VERSION
from pic_selecter.grouper import (
    CancelledError,
    ImageInfo,
    THRESHOLD_NEAR,
    THRESHOLD_FAR,
    NEAR_SECONDS,
    build_groups,
    group_infos,
)
from pic_selecter import task_statistics

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass


STATE_FILENAME = ".shiguang2_state.json"
AUTOSAVE_SCHEMA = 1
AUTOSAVE_INTERVAL_SECONDS = 30.0
AUTOSAVE_LARGE_INPUTS = 500
STATE_SCHEMA = 7
PIC_DIR = "_shiguang2"
THUMB_MAX = 1600
_FOLDER_PREVIEW_SIGNER = URLSafeTimedSerializer(os.urandom(32), salt="folder-preview")
_FOLDER_PREVIEW_SLOTS = threading.BoundedSemaphore(2)

# 可选：用于脚本/curl 访问的 token（默认不开启）
# 设置 PIC_SELECTER_TOKEN 环境变量即启用
SCRIPT_TOKEN = os.environ.get("PIC_SELECTER_TOKEN") or None

# 静态占位图（解码失败时给前端）
_BROKEN_PLACEHOLDER_SVG = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 480 360'>
<rect width='100%' height='100%' fill='#efeadd'/>
<g transform='translate(240 160)' fill='none' stroke='#cc785c' stroke-width='4' stroke-linecap='round'>
<circle r='44'/><line x1='-22' y1='-22' x2='22' y2='22'/><line x1='22' y1='-22' x2='-22' y2='22'/>
</g>
<text x='50%' y='75%' text-anchor='middle' font-family='-apple-system, sans-serif'
font-size='22' fill='#6b6256'>无法读取</text>
</svg>""".encode("utf-8")


def _normalize_runtime(value: str | None) -> str:
    runtime = (value or "").strip().lower()
    return runtime if runtime in ("auto", "cpu", "gpu") else "auto"


def _apply_runtime_selection(runtime: str) -> None:
    runtime = _normalize_runtime(runtime)
    prev = _normalize_runtime(os.environ.get("PIC_SELECTER_RUNTIME"))
    os.environ["PIC_SELECTER_RUNTIME"] = runtime
    if prev != runtime:
        try:
            from pic_selecter import vision
            vision.reset_runtime_state()
        except Exception:
            pass


# ---------------- 状态 ----------------

@dataclass
class GroupState:
    images: list[str]
    pending: list[str] = field(default_factory=list)
    left: Optional[str] = None
    right: Optional[str] = None
    losers: list[str] = field(default_factory=list)
    winner: Optional[str] = None
    # 通过"全要"决定共同获胜的图片（与 winner 一起进 winners/）
    extra_winners: list[str] = field(default_factory=list)
    finished: bool = False
    applied: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    move_log: list[dict] = field(default_factory=list)
    auto_rejected: list[str] = field(default_factory=list)
    auto_reject_reasons: dict[str, str] = field(default_factory=dict)
    auto_selected: bool = False
    manual_restored: list[str] = field(default_factory=list)
    # ---- 土豪模式 v2：AI 分组/选最佳/评分（待复核，可推翻） ----
    ai_picked: bool = False                       # 本组是否由 AI 提供了推荐（建议，非最终决定）
    ai_pick_reason: str = ""                      # AI 推荐的一句话理由
    ai_ratings: dict[str, int] = field(default_factory=dict)   # path → 0-4 星（仅胜者/独照）
    ai_scores: dict[str, dict] = field(default_factory=dict)   # path → 评分详情（题材/分数/修标记等）
    ai_unscored_paths: list[str] = field(default_factory=list)  # 评分范围主动排除，区别于评分失败
    loser_reasons: dict[str, str] = field(default_factory=dict)  # AI 推荐阶段落选者 path → 问题
    # ---- A1.1：AI 建议 / 人工决定 / 实际归档 三者分离 ----
    # AI 只是建议；winner/losers 只在人工确认（或明确的自动规则）后写入。
    ai_suggested_winner: Optional[str] = None     # AI 建议的组内最佳（多图组）
    ai_suggested_runner_up: Optional[str] = None  # AI 建议的备选
    recommendation_status: str = ""               # recommended | single | unknown | ""
    ai_review_reasons: list[str] = field(default_factory=list)  # 推荐/评分需要人工注意的原因
    review_status: str = "pending"                # pending | confirmed（人工决定是否已保存）
    decision_source: str = ""                     # manual_confirm | manual_override | manual_arena |
                                                  # auto_solo | auto_solo_reject | legacy
    decided_at: str = ""                          # ISO 时间戳
    version: int = 1                              # 决定版本号：每次确认/改选 +1，用于幂等与冲突检测
    review_resolutions: dict[str, str] = field(default_factory=dict)  # path → 复核处理方式说明
    rating_decisions: dict[str, dict] = field(default_factory=dict)
    rating_writes: dict[str, dict] = field(default_factory=dict)
    arena_number: int = 0


@dataclass
class SessionState:
    folder: str
    dry_run: bool
    mode: str = "copy"                              # copy | move | rate（打星）
    engine: str = "fast"                            # fast | expert（极速 vs 专家）
    runtime: str = "auto"                           # auto | cpu | gpu
    groups: list[GroupState] = field(default_factory=list)
    current_group: int = 0
    threshold_near: int = THRESHOLD_NEAR
    threshold_far: int = THRESHOLD_FAR
    near_seconds: int = NEAR_SECONDS
    prescreen_enabled: bool = True
    prescreen_strength: str = "standard"
    prescreen_reviewed: bool = False
    prescreen_rejected: list[str] = field(default_factory=list)
    prescreen_reject_reasons: dict[str, str] = field(default_factory=dict)
    prescreen_restored: list[str] = field(default_factory=list)
    # 撤销栈：每项 (group_index, group_snapshot_dict)，仅当前未完结组上允许
    undo_stack: list[dict] = field(default_factory=list)
    # 当前组与其它正在使用的图片的 EXIF 摘要（path -> dict）
    meta: dict[str, dict] = field(default_factory=dict)
    # ---- 偏好学习（Wave 3） ----
    # 每次擂台选择都会更新：用户更倾向哪个维度。值是 (winner_value, loser_value) 累积。
    # 用作 AI 候选排序的微调权重。
    pref_decisions: int = 0
    pref_aesthetic_chosen: float = 0.0   # 当美学分高的被选时 += 1
    pref_aesthetic_passed: float = 0.0   # 当美学分高的未被选 += 1
    pref_sharper_chosen: float = 0.0
    pref_sharper_passed: float = 0.0
    pref_brighter_chosen: float = 0.0
    pref_brighter_passed: float = 0.0
    # ---- RAW + JPG 同名配对（v6） ----
    # primary path → 同 stem 同目录的伴随文件（搬运时一起搬，分析时不参与）。
    # 典型：{".../IMG_001.CR2": [".../IMG_001.JPG"]}
    companions: dict[str, list[str]] = field(default_factory=dict)
    # ---- 文件类型筛选（v6+，可选字段，老 state 缺失时按全选处理）----
    # ("jpg","hif","raw") 的子集；prefer_preview=True 时 RAW+JPG/HIF 组用成片上擂台
    file_types: list[str] = field(default_factory=lambda: ["jpg", "hif", "raw"])
    prefer_preview: bool = False
    # ---- 土豪模式模型 ----
    llm_model: Optional[str] = None
    llm_provider: str = ""
    llm_base_url: str = ""
    llm_pool: bool = False
    # ---- 土豪模式 v2：AI 两阶段分组/评分复核 ----
    tycoon_ai: bool = False            # 本 session 是否为 AI 分组+评分产物
    ai_reviewed: bool = False          # 用户是否已确认 AI 结果（确认后才落星/搬运）
    # ---- 任务照片网格：刷新页面后仍保留完整照片清单 ----
    photo_items: list[dict] = field(default_factory=list)
    # ---- 多任务标识（20261012j 新增：异步分组完成后写回 SESSIONS 快照需要）----
    job_id: str = ""
    score_profile: str = "standard"
    raw_relax: bool = True
    genre_hint: str = ""
    score_granularity: str = "single"
    score_scope: str = "selected_only"
    score_image_side: int = 512
    pipeline_version: str = ""
    selection_config: dict = field(default_factory=dict)
    operation_check_mode: str = ""
    operation_identities: dict = field(default_factory=dict)

    @property
    def file_check_mode(self):
        return file_checks.saved(self)

    # Empty transport version preserves legacy paths; selection layout only describes rating levels.
    archive_parent: str = ""
    archive_owner: str = ""
    archive_root: str = ""
    archive_layout: str = ""


@dataclass
class JobState:
    """异步分组任务的进度。"""
    folder: str
    dry_run: bool
    mode: str = "copy"
    engine: str = "fast"
    status: str = "pending"  # pending | checking | scanning | hashing | grouping | done | error | cancelled
    done: int = 0
    total: int = 0
    label: str = ""
    error: Optional[str] = None
    skipped: list[tuple[str, str]] = field(default_factory=list)
    created_at: float = 0.0
    started_at: float = 0.0
    finished_at: float = 0.0
    cancel_requested: bool = False
    threshold_near: int = THRESHOLD_NEAR
    threshold_far: int = THRESHOLD_FAR
    near_seconds: int = NEAR_SECONDS
    prescreen_enabled: bool = True
    prescreen_strength: str = "standard"
    face_aware: bool = True
    # 土豪模式：用户选定的 Ark 模型 ID
    llm_model: Optional[str] = None
    llm_provider: str = ""
    llm_base_url: str = ""
    llm_pool: bool = False
    llm_api_key: str = field(default="", repr=False)  # 仅内存；磁盘记录服务商与端点
    # 流式事件——每过一张图后端追加一条，前端 streaming log 用
    recent_events: list[dict] = field(default_factory=list)
    score_events: dict[str, dict] = field(default_factory=dict, repr=False)
    event_seq: int = 0
    # 文件类型筛选（仅记录，供 /api/job 回显）
    file_types: list[str] = field(default_factory=lambda: ["jpg", "hif", "raw"])
    prefer_preview: bool = False
    # 多任务标识
    job_id: str = ""
    start_request_id: str = ""
    session_phase: str = ""
    # 扫描阶段照片计数（真实张数，进入 AI 阶段后锁定，不被覆盖）
    scan_done: int = 0
    scan_total: int = 0
    # 土豪模式 AI 阶段子进度（grouping 分组 / picking 选最佳 / scoring 评分）
    ai_stage: str = ""
    ai_done: int = 0
    ai_total: int = 0
    # 土豪模式最后评分设置与双重进度
    score_granularity: str = "single"
    score_scope: str = "selected_only"
    score_image_side: int = 512
    pipeline_version: str = ""
    selection_config: dict = field(default_factory=dict)
    operation_check_mode: str = ""

    @property
    def file_check_mode(self):
        return file_checks.saved(self)

    # Empty transport version preserves legacy paths; selection layout only describes rating levels.
    archive_parent: str = ""
    archive_owner: str = ""
    archive_root: str = ""
    archive_layout: str = ""
    pause_reason: str = ""
    paused_at: float = 0.0
    rate_limit_retries: int = 5
    api_error: bool = False
    api_error_kind: str = ""
    worker_active: bool = False
    request_control: Any = field(default=None, repr=False)
    ai_batch_done: int = 0
    ai_batch_total: int = 0
    # 当前 AI 阶段开始时间戳（用于估算该阶段预计剩余时间）
    ai_stage_started: float = 0.0
    scoring_progress: dict = field(default_factory=dict)
    wall_groups: dict = field(default_factory=dict, repr=False)
    local_grouping_progress: dict = field(default_factory=dict)
    ai_run_baseline: int = 0
    scoring_snapshot_id: str = ""
    scoring_snapshot_seq: int = 0
    # 任务开始后固定的完整照片清单与缩略图预生成进度
    photo_items: list[dict] = field(default_factory=list)
    thumb_done: int = 0
    thumb_total: int = 0
    thumb_failed: int = 0
    cache_active: bool = False
    cache_current: str = ""
    performance_profile: str = "auto"
    group_strictness: str = "standard"
    score_profile: str = "standard"
    raw_relax: bool = True
    genre_hint: str = ""
    recursive: bool = True
    resume_checkpoint_id: str = ""
    autosave_status: str = "未开始"
    autosave_at: float = 0.0
    checkpoint_stage: str = ""
    checkpoint_completed: int = 0
    checkpoint_unit: str = ""
    input_manifest: Optional[list[dict]] = None
    input_candidates: Optional[list[dict]] = None
    pairing_complete: bool = True  # Legacy manifests have already been verified.
    preparation_progress: dict = field(default_factory=dict)
    resume_history: list[dict] = field(default_factory=list)
    resume_source_config: Optional[dict] = None
    restart_requested: bool = False
    review_rerate: dict = field(default_factory=dict)
    source_offline: bool = False
    pending_sources: list[str] = field(default_factory=list)
    project_id: str = ""
    part_index: int = 0
    part_count: int = 0
    part_size: int = 0
    part_hold: bool = False
    project_merged: bool = False


# ---------------- 路径 / 日志 ----------------

_WORK_DIR_CACHE: dict[str, Path] = {}


def _work_dir_for(folder: str) -> Path:
    """2.0任务状态、缓存和归档均使用独立工作目录。"""
    if folder in _WORK_DIR_CACHE:
        return _WORK_DIR_CACHE[folder]
    p = Path(folder)
    # Task folders are canonicalized at creation. Restored read views must not resolve the source again.
    saved_view = has_request_context() and (request.path == "/api/activate" or _scoped_task_route()
                                          or request.path in {"/api/jobs", "/api/task_parts/merge"}) and request.method == "GET"
    saved_view = saved_view or (has_request_context() and request.path == "/api/activate")
    h = hashlib.sha256((str(p) if saved_view else str(p.resolve())).encode("utf-8")).hexdigest()[:12]
    safe = "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in p.name)[:50]
    wd = DATA / "work" / f"{safe}_{h}"
    try:
        wd.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        raise PermissionError(f"无法创建本地工作目录 {wd}: {e}") from e
    _WORK_DIR_CACHE[folder] = wd
    return wd


def work_dir(folder: str) -> Path:
    """对外暴露的当前工作目录（可能是原目录，也可能是本地 fallback）。"""
    return _task_dir(folder)


def _task_dir(folder: str, job_id: str = "") -> Path:
    job = JOBS.get(job_id) if job_id else _current_thread_job()
    folder = source_relocation.logical(folder)
    root = _work_dir_for(folder)
    if job and job.folder == folder and job.project_id:
        return root / "parts" / hashlib.sha256(job.job_id.encode()).hexdigest()[:24]
    return root


def _inherit_archive(state, source):
    if source is None:
        return
    get = source.get if isinstance(source, dict) else lambda name, default: getattr(source, name, default)
    state.archive_parent = get("archive_parent", "")
    state.archive_owner = get("archive_owner", "")
    state.archive_root = get("archive_root", "")
    state.archive_layout = get("archive_layout", "")
    state.selection_config = copy.deepcopy(get("selection_config", state.selection_config))
    state.operation_check_mode = get("operation_check_mode", "")


def _validate_archive_root(folder, raw):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("请选择本次复制或移动的目标根目录")
    selected = Path(raw).expanduser()
    if not selected.is_absolute():
        raise ValueError("目标根目录必须是绝对路径")
    root = selected.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("目标根目录不存在或不是目录")
    if not os.access(root, os.W_OK | os.X_OK):
        raise PermissionError("目标根目录没有写入权限")
    from pic_selecter.storage import check_space
    check_space(root)
    return str(root)


def _validate_session_archive(state):
    if state.archive_layout == "task_root_v2":
        archive_paths.validate(state.archive_root, state.archive_owner, state.folder)
        _validate_archive_root(state.folder, state.archive_parent)
        return
    if state.archive_layout != "selected_root_v1":
        raise ValueError("无法识别任务归档布局，请保留原任务记录")
    if archive_paths.overlaps(state.folder, state.archive_root):
        raise ValueError("旧任务目标目录与原照片目录重叠，请保留原任务记录")
    if _validate_archive_root(state.folder, state.archive_root) != state.archive_root:
        raise ValueError("任务目标根目录链接已变化，请恢复原目标目录")


def _archive_base(state):
    if state.archive_layout in {"selected_root_v1", "task_root_v2"}:
        if not state.archive_root:
            raise ValueError("任务缺少目标根目录，请保留任务记录")
        return Path(state.archive_root)
    if state.archive_layout:
        raise ValueError("无法识别任务归档布局")
    # A root without an explicit transport version never migrates historical tasks.
    return _task_dir(state.folder, state.job_id)


def _score_archive_base(state):
    root = _archive_base(state)
    return root if state.archive_layout in {"selected_root_v1", "task_root_v2"} else root / "按评分归档"


def _archive_category(state, name):
    root = _archive_base(state)
    target = root / name
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError("归档分类目录链接指向目标根目录以外")
    if state.archive_layout == "selected_root_v1" and target.resolve().is_relative_to(Path(state.folder).resolve()):
        raise ValueError("归档分类目录不能落入原照片目录")
    return target


def _score_archive_dir(state, level, stars=None):
    if level is not None and (state.selection_config.get("star_mapping") == star_rules.MAIN_ALT or level == 5):
        return (_archive_category(state, f"{level}星") if state.archive_layout in {"selected_root_v1", "task_root_v2"}
                else _score_archive_base(state) / f"{level}星")
    if state.archive_layout in {"selected_root_v1", "task_root_v2"}:
        # selection_config layout is a semantic 0/low/mid/high scale, not a path version.
        if level is not None:
            stars = 0 if level == 0 else level + (2 if state.selection_config.get("star_mapping", "123") == "345" else 0)
        return _archive_category(state, f"{stars}星")
    return _score_archive_base(state) / (str(level) if level is not None else f"{stars}星")


def _archive_fallback_file(state, folder, original, root):
    # Historical fallbacks were flat; selected roots preserve the input parent directory.
    parent = _archive_target_dir(folder, original, root) if state and state.archive_layout in {"selected_root_v1", "task_root_v2"} else root
    return parent / Path(original).name


def winners_dir(folder: str, state=None) -> Path:
    return _archive_category(state, "winners") if state else _task_dir(folder) / "winners"


def losers_dir(folder: str, state=None) -> Path:
    return _archive_category(state, "losers") if state else _task_dir(folder) / "losers"


def pic_dir(folder: str) -> Path:
    return _work_dir_for(folder) / PIC_DIR


def thumbs_dir(folder: str) -> Path:
    return pic_dir(folder) / "thumbs"


def skipped_log_path(folder: str) -> Path:
    return pic_dir(folder) / "skipped.log"


def state_path(folder: str, job_id: str = "") -> Path:
    return _task_dir(folder, job_id) / STATE_FILENAME


def _source_location_file():
    return DATA / "task_source_locations.json"


def _source_locations():
    try:
        return json.loads(_source_location_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _project_source(state, destination):
    if state.folder == destination:
        return state
    state_copy = copy.copy(state)
    state_copy._source_home = source_relocation.home(state)
    for name in SessionState.__dataclass_fields__:
        value = getattr(state, name)
        if name == "groups":
            value = [_group_from_dict(source_relocation.project(asdict(g), state.folder, destination)) for g in value]
        else:
            value = source_relocation.project(value, state.folder, destination)
        setattr(state_copy, name, value)
    return state_copy


def _restore_source(state):
    rec = _source_locations().get(state.job_id)
    if not rec:
        return state
    if rec.get("home") != state.folder:
        raise ValueError("保存的原片位置与任务不匹配")
    return _project_source(state, rec["folder"])


def autosave_path(folder: str, job_id: str = "") -> Path:
    return _task_dir(folder, job_id) / ".pic_selecter_autosave.json"


INFOS_CACHE_FILENAME = ".pic_selecter_infos_cache.json"


def infos_cache_path(folder: str, job_id: str = "") -> Path:
    return _task_dir(folder, job_id) / INFOS_CACHE_FILENAME


def _atomic_json_write(path: Path, payload: dict, *, default=None) -> None:
    from pic_selecter.storage import check_space
    check_space(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(temp, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"), default=default)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        try:
            platform_compat.sync_directory(path.parent)
        except OSError:
            pass
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _saved_selection_config(data):
    config = copy.deepcopy(data.get("selection_config") or {})
    policy = file_checks.saved(config)
    if "file_check_mode" in data and file_checks.mode(data["file_check_mode"]) != policy:
        raise ValueError("任务保存的检查方式不一致")
    config["file_check_mode"] = policy
    return config


def _checkpoint_fingerprint(config: dict, infos, *, input_records=None) -> tuple[str, str]:
    config = copy.deepcopy(config)
    policy = file_checks.saved(config.get("selection_config", {}))
    if policy == "content":
        config.pop("file_check_mode", None)
        if isinstance(config.get("selection_config"), dict):
            config["selection_config"].pop("file_check_mode", None)
    stable_config = {k: v for k, v in config.items() if k not in {"model", "score_granularity", "score_image_side"}}
    normalized = json.dumps(stable_config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    config_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    infos = list(infos)
    if input_records is None:
        with file_checks.attribute_scope():
            input_records = [_input_record(info.path, getattr(info, "companions", []) or [],
                                           file_check_mode=policy) for info in infos]
    inputs = []
    for info, record in sorted(zip(infos, input_records), key=lambda pair: pair[0].path):
        item = [info.path, record["size"], record["mtime_ns"], getattr(info, "phash", "")]
        if policy == "filename":
            item.append(record.get("weak_identity"))
        inputs.append(item)
    input_hash = hashlib.sha256(json.dumps(inputs, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    return config_hash, input_hash


def _input_record(path: str, companions=(), *, file_check_mode=None) -> dict:
    policy = file_checks.current(file_check_mode)
    try:
        stat = Path(path).stat()
        size, mtime = stat.st_size, stat.st_mtime_ns
    except OSError:
        size = mtime = None
    cached = photo_cache.lookup(path, companions, file_check_mode=policy) if size is None else None
    if cached:
        size, mtime = cached["sources"][0]["size"], cached["sources"][0]["mtime_ns"]
    companion_stats = [dict(s, companions=[], companion_stats=[]) for s in cached["sources"][1:]] if cached else [_input_record(p, file_check_mode=policy) for p in companions]
    if size is None:
        job = getattr(globals().get("_THREAD_JOB"), "job", None)
        if job and not Path(job.folder).is_dir():
            saved = next((r for r in job.input_manifest or [] if r.get("path") == path), None)
            if saved:
                return copy.deepcopy(saved)
    return {**({"file_check_mode": policy, "weak_identity": file_checks.weak_identity(path, companions)}
               if policy == "filename" and size is not None and Path(path).is_file() else {}),
            "path": path, "size": size, "mtime_ns": mtime, "companions": list(companions),
            "companion_stats": companion_stats}


def job_checkpoint_path(folder: str, job_id: str) -> Path:
    name = hashlib.sha256(job_id.encode()).hexdigest()[:24]
    return _work_dir_for(folder) / "checkpoints" / f"{name}.json"


def _valid_ai_checkpoint(data, job_id: str = "") -> bool:
    return (isinstance(data, dict) and data.get("schema") == AUTOSAVE_SCHEMA
            and data.get("kind") == "tycoon_ai_checkpoint"
            and (not job_id or data.get("job_id") == job_id)
            and isinstance(data.get("checkpoint"), dict)
            and all(isinstance(data["checkpoint"].get(key, {}), dict) for key in
                    ("groups", "group_reviews", "grouping_result", "group_rejections", "content_policy", "picks", "scores", "score_batches", "v42_stages", "resume_stage_keys")))


def _read_job_checkpoint(folder: str, job_id: str = "") -> dict:
    path = job_checkpoint_path(folder, job_id) if job_id else autosave_path(folder)
    if job_id and not path.exists() and not path.with_suffix(".previous.json").exists():
        path = autosave_path(folder, job_id)
    error = None
    for candidate in (path, path.with_suffix(".previous.json")):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"), object_hook=_memory_object)
            if not _valid_ai_checkpoint(data, job_id):
                raise ValueError("断点格式或任务编号不匹配")
            return data
        except (OSError, ValueError, TypeError) as exc:
            error = error or exc
    raise error


def load_ai_checkpoint(folder: str, config: dict, infos, *, job_id: str = "",
                       diagnostics: Optional[list] = None, source_config: Optional[dict] = None) -> Optional[dict]:
    path = autosave_path(folder)
    try:
        data = _read_job_checkpoint(folder, job_id)
        if data.get("schema") != AUTOSAVE_SCHEMA or data.get("kind") != "tycoon_ai_checkpoint":
            return None
        if job_id and isinstance(source_config, dict):
            source_fields = {"provider", "base_url", "model"}
            previous = {k: v for k, v in source_config.items() if k not in source_fields}
            current = {k: v for k, v in config.items() if k not in source_fields}
            if previous == current:
                imported = load_ai_checkpoint(folder, source_config, infos, job_id=job_id)
                if imported is not None:
                    # 只迁移用户明确恢复的同一任务；不放宽全局缓存的账号隔离。
                    imported = copy.deepcopy(imported)
                    transfers = {}
                    for p, stage in imported.get("v42_stages", {}).items():
                        if not isinstance(stage, dict) or not stage.get("cache_key"):
                            continue
                        previous = imported.get("resume_stage_keys", {}).get(p, {})
                        previous = previous if isinstance(previous, dict) and previous.get("cache_key") == stage["cache_key"] else {}
                        transfers[p] = {"cache_key": stage["cache_key"],
                            "provider": stage.get("provider") or previous.get("provider") or source_config.get("provider"),
                            "base_url": stage.get("base_url") or previous.get("base_url") or source_config.get("base_url")}
                    imported["resume_stage_keys"] = transfers
                    if diagnostics is not None:
                        diagnostics.append("已校验原任务断点，保留成功结果，使用所选 API 配置处理未完成部分。")
                    return imported
        config_hash, input_hash = _checkpoint_fingerprint(config, infos)
        compatible_hash = data.get("config_hash") == config_hash
        if not compatible_hash and not data.get("provider"):
            # 旧断点没有服务商字段，仅为已知原生模型接受旧指纹。
            model = str(config.get("model") or "").lower()
            provider = config.get("provider")
            legacy_provider_matches = ((provider == "zhipu" and model.startswith("glm-"))
                                       or (provider == "ark" and model.startswith(("doubao", "seed"))))
            if legacy_provider_matches:
                legacy_config = {k: v for k, v in config.items() if k not in {"provider", "base_url"}}
                legacy_hash, _ = _checkpoint_fingerprint(legacy_config, infos)
                compatible_hash = data.get("config_hash") == legacy_hash
        score_only_change = False
        if not compatible_hash and isinstance(data.get("config"), dict):
            score_keys = {"model", "score_profile", "raw_relax", "genre_hint", "score_scope",
                          "score_granularity", "score_image_side"}
            previous = {k: v for k, v in data["config"].items() if k not in score_keys}
            current = {k: v for k, v in config.items() if k not in score_keys}
            score_only_change = previous == current
        pending = set(data.get("pending_sources") or [])
        input_matches = data.get("input_hash") == input_hash
        if pending and not input_matches:
            saved_inputs = {r["path"]: r for r in data.get("inputs", [])}
            input_matches = set(saved_inputs) == {i.path for i in infos} and all(
                all(_input_record(i.path).get(k) == saved_inputs[i.path].get(k) for k in ("size", "mtime_ns"))
                and (i.path in pending or str(getattr(i, "phash", "")) == str(saved_inputs[i.path].get("phash", "")))
                for i in infos)
        if (not compatible_hash and not score_only_change) or not input_matches:
            logger.info("忽略配置或输入已变化的 AI checkpoint: %s", path)
            if diagnostics is not None:
                diagnostics.append("照片指纹已变化，需核对原文件与本地分析缓存。"
                                   if data.get("input_hash") != input_hash else
                                   "分组配置或 API 服务配置已变化，当前断点与该配置不兼容。")
            return None
        checkpoint = data.get("checkpoint")
        if not isinstance(checkpoint, dict):
            return None
        if not all(isinstance(checkpoint.get(key, {}), dict) for key in ("groups", "picks", "scores", "score_batches")):
            return None
        if score_only_change:
            checkpoint = copy.deepcopy(checkpoint)
            for key in ("scores", "score_batches", "v42_stages"):
                checkpoint.pop(key, None)
            if diagnostics is not None:
                diagnostics.append("评分设置已变化，保留分组和组内推荐，仅重新评分。")
        return checkpoint
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.warning("忽略损坏的 AI checkpoint %s: %s", path, exc)
        if diagnostics is not None:
            diagnostics.append("任务断点及上一份备份均无法读取或格式不匹配。")
        return None


def checkpoint_progress(checkpoint: dict, stage: str) -> tuple[int, str]:
    """按保存记录计数；不同阶段的批、组、照片不混用单位。"""
    bucket, unit = {
        "groups": ("groups", "批"), "grouping": ("groups", "批"),
        "picks": ("picks", "组"), "picking": ("picks", "组"),
        "v42_stages": ("v42_stages", "张"),
        "scoring": ("v42_stages", "张") if checkpoint.get("v42_stages") else ("score_batches", "批"),
        "score_batches": ("score_batches", "批"),
    }.get(stage, (None, "项"))
    if bucket:
        return len(checkpoint.get(bucket, {})), unit
    return sum(len(checkpoint.get(key, {})) for key in ("groups", "picks", "score_batches", "v42_stages")), unit


def _remember_grouping_display(job, stage, done, total, label, detail):
    if not detail:
        return
    groups = detail.get("groups")
    if groups is None and detail.get("group_paths"):
        groups = [detail["group_paths"]]
    if groups is not None:
        snapshot = dict(job.wall_groups)
        for paths in groups:
            paths = list(dict.fromkeys(p for p in paths if isinstance(p, str) and p))
            if not paths:
                continue
            key = hashlib.sha256(json.dumps(sorted(paths)).encode()).hexdigest()[:16]
            group = dict(snapshot.get(key) or {"id": key, "number": len(snapshot) + 1, "paths": paths})
            if detail.get("group_paths"):
                best = detail.get("best") or (detail.get("path") if stage == "picking" else None)
                if best in paths:
                    group["best"] = best
                runner = detail.get("runner_up")
                if runner in paths and runner != group.get("best"):
                    group["runner_up"] = runner
                if isinstance(detail.get("selected"), list):
                    group["selected"] = list(dict.fromkeys(p for p in detail["selected"] if isinstance(p, str) and p in paths))
            snapshot[key] = group
        job.wall_groups = snapshot
    if detail.get("local_phase"):
        job.local_grouping_progress = dict(phase=detail["local_phase"], done=done, total=total,
            label=label, unit=detail.get("unit", "项"), path=detail.get("path"),
            group_count=(sum(len(g["paths"]) > 1 for g in job.wall_groups.values())
                         if job.wall_groups or detail["local_phase"] in {"grouped", "completed"} else None))


def _remember_scoring_result(job, detail, seq=None):
    path = detail.get("path")
    if not path:
        return
    if seq is None:
        job.event_seq += 1
    job.score_events[path] = {
        "seq": job.event_seq if seq is None else seq, "kind": "ai", "ai_stage": "scoring", "engine": "tycoon",
        "path": path, "name": detail.get("name") or os.path.basename(path),
        "ok": True, "ai": {k: v for k, v in detail.items() if k != "scoring_progress"},
    }


def _restore_scoring_progress(job, checkpoint):
    from pic_selecter.scoring_pipeline_v42 import dimension_snapshot, genre_fields
    stages = (checkpoint or {}).get("v42_stages", {})
    if not isinstance(stages, dict) or not stages:
        return False
    states = [s for s in stages.values() if isinstance(s, dict)]
    if not any(s.get("profile") or s.get("classifications") or s.get("rounds") or s.get("result") for s in states):
        return False
    counts = {
        "classified": sum((s.get("profile") or {}).get("classification_status") == "ready" for s in states),
        "scored": sum((s.get("result") or {}).get("score_status") == "scored" for s in states),
        "processed": sum(bool(s.get("result")) for s in states),
        "provisional": sum(isinstance((s.get("result") or {}).get("provisional_score"), (int, float)) for s in states),
        "targets": len(set((checkpoint or {}).get("v42_targets", [])) | set(stages)),
        "retrying": sum(bool(s.get("auto_retry")) for s in states),
    }
    settings = (checkpoint or {}).get("v42_image_settings", {})
    if settings.get("scoring_protocol", "").startswith("paper-giaa"):
        counts["classification_required"] = False
    job.ai_stage = "scoring"
    job.ai_done, job.ai_total = counts["processed"], counts["targets"]
    job.ai_batch_done = job.ai_batch_total = 0
    job.ai_stage_started = time.time()
    job.ai_run_baseline = counts["processed"]
    job.scoring_snapshot_id = uuid.uuid4().hex
    job.scoring_progress = counts
    job.score_events = {}
    for path, state in stages.items():
        if isinstance(state, dict):
            record = state.get("result") or {}
            partial = dimension_snapshot(state)
            if record or partial:
                _remember_scoring_result(job, {"score_status": "analyzing", "reason": "已保存逐维分析进度",
                                              **record, **partial, **genre_fields(state.get("profile")), "path": path})
    job.label = f"继续照片评分 · 已分类 {counts['classified']} 张 · 已出分 {counts['provisional'] + counts['scored']} 张 · 自动补评 {counts['retrying']} 张"
    if counts.get("classification_required") is False:
        job.label = f"继续整体评级 · 已完成 {counts['scored']} 张"
    return True


def save_ai_checkpoint(folder: str, config: dict, infos, checkpoint: dict,
                       *, job_id: str = "", status: str = "running",
                       stage: str = "", error: Optional[str] = None) -> None:
    started = time.monotonic()
    infos = list(infos)
    policy = file_checks.saved(config.get("selection_config", {}))
    # A checkpoint must share one fresh directory inventory and one input snapshot.
    with file_checks.attribute_scope():
        inputs = [dict(_input_record(info.path, getattr(info, "companions", []) or [],
                                     file_check_mode=policy),
                       phash=getattr(info, "phash", ""),
                       **({"info": asdict(info)} if isinstance(info, ImageInfo) else {})) for info in infos]
    config_hash, input_hash = _checkpoint_fingerprint(config, infos, input_records=inputs)
    manifest_seconds = time.monotonic() - started
    payload = {
        "schema": AUTOSAVE_SCHEMA,
        "kind": "tycoon_ai_checkpoint",
        "folder": str(Path(folder).resolve()),
        "job_id": job_id,
        "config_hash": config_hash,
        "archive_parent": getattr(JOBS.get(job_id), "archive_parent", ""),
        "archive_owner": getattr(JOBS.get(job_id), "archive_owner", ""),
        "archive_root": getattr(JOBS.get(job_id), "archive_root", ""),
        "archive_layout": getattr(JOBS.get(job_id), "archive_layout", ""),
        "config": {k: config[k] for k in (
            "engine", "model", "provider", "base_url", "group_strictness", "score_profile",
            "raw_relax", "genre_hint", "score_granularity", "score_scope", "score_image_side",
            "file_types", "prefer_preview", "recursive", "pipeline_version", "selection_config") if k in config},
        "provider": config.get("provider"),
        "base_url": config.get("base_url"),
        "model": config.get("model"),
        "input_hash": input_hash,
        "inputs": inputs,
        "status": status,
        "stage": stage,
        "error": error,
        "pending_sources": list(getattr(_current_thread_job(), "pending_sources", []) or []),
        "updated_at": time.time(),
        "checkpoint": copy.deepcopy(checkpoint),
    }
    with _STATE_LOCK:
        targets = ([job_checkpoint_path(folder, job_id)] if job_id else []) + [autosave_path(folder, job_id)]
        for target in targets:
            try:
                previous = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                previous = None
            if _valid_ai_checkpoint(previous, job_id) and previous.get("job_id") == job_id:
                _atomic_json_write(target.with_suffix(".previous.json"), previous, default=_memory_json)
            _atomic_json_write(target, payload, default=_memory_json)
    elapsed = time.monotonic() - started
    if elapsed >= 1:
        logger.info("AI checkpoint slow job=%s stage=%s inputs=%d manifest_ms=%d total_ms=%d",
                    job_id, stage, len(infos), round(manifest_seconds * 1000), round(elapsed * 1000))


logger = logging.getLogger("pic_selecter")


# ---------------- 火山引擎 API Key 持久化 ----------------
#
# 限制：Python 子进程没法回写父 shell 的环境变量（OS 决定的）。
# 折中方案：UI 录入 → 写本地配置文件 + 立即设到 os.environ → 当前进程生效；
# 下次启动从文件读回设到 os.environ。等价于"网页录入持久化环境变量"。
ARK_KEY_FILE = llm_config.LEGACY_KEY_FILE


def _mask_key(k: str) -> str:
    """仅显示配置状态，不返回任何密钥片段。"""
    return "已配置" if k else ""


def _load_ark_key_from_file() -> None:
    """已保存的非空密钥优先于环境变量；不输出密钥或其片段。"""
    try:
        if ARK_KEY_FILE.exists():
            key = ARK_KEY_FILE.read_text(encoding="utf-8").strip()
            if key:
                os.environ["ARK_API_KEY"] = key
                logger.info(f"已从 {ARK_KEY_FILE} 载入 ARK_API_KEY")
    except OSError as e:
        logger.warning(f"读取 ARK key 文件失败: {e}")


def _save_ark_key_to_file(key: str) -> None:
    """写到2.0独立配置目录，0600权限。"""
    ARK_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    ARK_KEY_FILE.write_text(key, encoding="utf-8")
    try:
        os.chmod(ARK_KEY_FILE, 0o600)
    except OSError:
        pass  # Windows 没 chmod，不致命


def _load_backend_env_file() -> None:
    """桌面壳（拾光.app）会 source backend.env；手动 python app.py 启动时
    也补读一次，保证 ARK_API_KEY / ARK_BASE_URL 等凭据一致。
    环境变量优先：已存在的（用户显式 export 的）不动。"""
    env_path = Path(__file__).resolve().parent / "backend.env"
    if not env_path.exists():
        return
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and k not in os.environ:
                os.environ[k] = v
    except OSError as e:
        logger.warning(f"读取 backend.env 失败: {e}")


# 已保存密钥优先于环境变量，避免桌面壳携带的旧值覆盖用户保存的值。
_load_ark_key_from_file()
_load_backend_env_file()
llm_config.apply_environment()


def setup_logger(folder: Optional[str]) -> None:
    """配置 rotating log handler。folder 变化时移除旧 handler，避免重复。"""
    for h in list(logger.handlers):
        logger.removeHandler(h)
    logger.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(sh)
    if folder:
        try:
            d = pic_dir(folder)
            d.mkdir(exist_ok=True)
            fh = RotatingFileHandler(d / "log.txt", maxBytes=2_000_000, backupCount=2,
                                     encoding="utf-8")
            fh.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(fh)
        except Exception as e:
            logger.warning(f"日志文件初始化失败: {e}")


# ---------------- 单任务日志（debug 用，每次 /api/start 一个文件） ----------------
#
# 共享 log.txt 跨任务追加，时间一长很难找"这一次跑"的范围。
# 这个 JobLogger 在 /api/start 启动一个新文件，处理完追加 summary 行后关闭。
# 文件名：<folder>/_pic_selecter/jobs/<YYYYMMDD-HHMMSS>-<engine>.log
# 路径暴露给 UI 让用户能在 done 页面下载这个文件。

JOB_LOG: Optional["JobLogger"] = None
_JOB_LOGS: dict[str, "JobLogger"] = {}
_JOB_LOG_LOCK = threading.Lock()


class JobLogger:
    """一次任务一个日志文件。线程安全。"""

    def __init__(self, folder: str, engine: str, llm_model: Optional[str] = None,
                 job_id: str = ""):
        ts = time.strftime("%Y%m%d-%H%M%S")
        suffix = f"-{engine}"
        if engine == "tycoon" and llm_model:
            # llm_model 可能含 slash 或 dot，用基础名
            safe = "".join(c if c.isalnum() else "_" for c in llm_model)[:40]
            suffix += f"-{safe}"
        if job_id:
            suffix += f"-{job_id[:8]}"
        self.path = pic_dir(folder) / "jobs" / f"{ts}{suffix}.log"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fh = open(self.path, "w", encoding="utf-8", buffering=1)  # 行缓冲
        self.closed = False
        self._started_at = time.time()
        self._counts = {"pass": 0, "reject": 0, "fail": 0}

    def header(self, **fields) -> None:
        lines = ["=" * 78, f"Job started  {time.strftime('%Y-%m-%d %H:%M:%S')}"]
        for k, v in fields.items():
            lines.append(f"  {k}: {v}")
        lines.append("=" * 78)
        self.write("\n".join(lines) + "\n")

    def write(self, line: str) -> None:
        if self.closed:
            return
        with self._lock:
            try:
                self._fh.write(line)
                if not line.endswith("\n"):
                    self._fh.write("\n")
            except Exception:
                pass

    def log_image(self, *, name: str, engine: str, ok: bool, reject: bool,
                  reason: Optional[str], quality: Optional[dict],
                  info_extras: Optional[dict] = None) -> None:
        """每张图一行结构化数据，便于 grep 和复盘。"""
        if ok:
            self._counts["pass"] += 1
            verdict = "PASS"
        elif reject:
            self._counts["reject"] += 1
            verdict = f"REJECT[{reason or '?'}]"
        else:
            self._counts["fail"] += 1
            verdict = f"FAIL[{reason or '?'}]"

        ts = time.strftime("%H:%M:%S")
        # 选关键字段输出，省得日志爆炸；engine 不同字段也不同
        q = quality or {}
        parts = [f"score={q.get('quality_score')}"]
        flags = q.get("flags") or []
        if flags:
            parts.append(f"flags={flags}")
        if engine == "fast":
            parts.extend([
                f"blur_combined={q.get('blur_combined')}",
                f"focus_ratio={q.get('focus_ratio')}",
                f"motion_aniso={q.get('motion_anisotropy')}",
                f"edge_w={q.get('edge_width_pix')}",
                f"salient={q.get('salient_sharpness')}",
                f"horizon={q.get('horizon_tilt_deg')}",
                f"sharp={q.get('blur_score')}",
                f"bright={q.get('brightness_mean')}",
                f"under/over={q.get('underexposed_ratio')}/{q.get('overexposed_ratio')}",
                f"entropy={q.get('entropy')}",
                f"size={q.get('width')}x{q.get('height')}",
                f"file={q.get('file_size')}",
            ])
        elif engine == "tycoon":
            parts.extend([
                f"llm_verdict={q.get('llm_verdict')}",
                f"reason='{q.get('llm_reason')}'",
                f"face_count={q.get('face_count')}",
                f"bright={q.get('brightness_mean')}",
            ])
        else:  # expert
            parts.extend([
                f"face_count={q.get('face_count')}",
                f"face_sharp={q.get('face_sharpness')}",
                f"eyes={q.get('eyes_open_score')}",
                f"nima={q.get('aesthetic_score')}",
                f"musiq={q.get('musiq_score')}",
                f"clipiqa={q.get('clipiqa_score')}",
                f"salient={q.get('salient_sharpness')}",
            ])
        if info_extras:
            for k, v in info_extras.items():
                parts.append(f"{k}={v}")
        self.write(f"[{ts}] {verdict:30s} {name:50s} | {' | '.join(parts)}")

    def event(self, kind: str, msg: str) -> None:
        """非每张图事件：scan 开始、能力校验、错误、cancel 等。"""
        ts = time.strftime("%H:%M:%S")
        self.write(f"[{ts}] -- {kind:10s} | {msg}")

    def footer(self, status: str, error: Optional[str] = None,
               extra: Optional[dict] = None) -> None:
        dur = time.time() - self._started_at
        lines = [
            "-" * 78,
            f"Job finished status={status} duration={dur:.1f}s",
            f"  pass={self._counts['pass']}  reject={self._counts['reject']}"
            f"  fail={self._counts['fail']}",
        ]
        if error:
            lines.append(f"  error: {error}")
        if extra:
            for k, v in extra.items():
                lines.append(f"  {k}: {v}")
        lines.append("=" * 78)
        self.write("\n".join(lines) + "\n")

    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.closed = True
            try:
                self._fh.close()
            except Exception:
                pass


def _open_job_log(job_id: str, folder: str, engine: str,
                  llm_model: Optional[str]) -> Optional[JobLogger]:
    """开启一个任务的专属日志（多任务并存，各写各的文件）。失败不致命。"""
    try:
        jlog = JobLogger(folder, engine, llm_model, job_id=job_id)
        with _JOB_LOG_LOCK:
            _JOB_LOGS[job_id] = jlog
        return jlog
    except Exception as e:
        logger.warning(f"per-job log 初始化失败: {e}")
        return None


def _close_job_log(job_id: str) -> None:
    with _JOB_LOG_LOCK:
        jlog = _JOB_LOGS.pop(job_id, None)
        if jlog is not None:
            try:
                jlog.close()
            except Exception:
                pass


# ---------------- State 持久化 + 迁移 ----------------

# 多任务并发时，同一文件夹可能同时写 .pic_selecter_state.json（如 redo 与旧任务并存）。
# 全局锁保证写盘串行，避免 tmp 文件被另一任务 replace 移走后 rename 报 FileNotFoundError。
_STATE_LOCK = threading.Lock()

def save_state(state: SessionState) -> None:
    if getattr(state, "_part_sessions", None):
        _save_merged_state(state)
        return
    job = JOBS.get(state.job_id)
    if job is not None:
        job.operation_check_mode = state.operation_check_mode
        _sync_session_phase(job, state)
    view = state
    state = _project_source(view, source_relocation.home(view))
    data = {
        "schema": STATE_SCHEMA,
        "folder": state.folder,
        "dry_run": state.dry_run,
        "mode": state.mode,
        "engine": state.engine,
        "current_group": state.current_group,
        "threshold_near": state.threshold_near,
        "threshold_far": state.threshold_far,
        "near_seconds": state.near_seconds,
        "prescreen_enabled": state.prescreen_enabled,
        "prescreen_strength": state.prescreen_strength,
        "prescreen_reviewed": state.prescreen_reviewed,
        "prescreen_rejected": state.prescreen_rejected,
        "prescreen_reject_reasons": state.prescreen_reject_reasons,
        "prescreen_restored": state.prescreen_restored,
        "companions": state.companions,
        "file_types": list(state.file_types or ["jpg", "hif", "raw"]),
        "prefer_preview": bool(state.prefer_preview),
        "llm_model": state.llm_model,
        "llm_provider": state.llm_provider,
        "llm_base_url": state.llm_base_url,
        "llm_pool": state.llm_pool,
        "tycoon_ai": bool(state.tycoon_ai),
        "ai_reviewed": bool(state.ai_reviewed),
        "job_id": state.job_id or "",
        "score_profile": state.score_profile,
        "raw_relax": bool(state.raw_relax),
        "genre_hint": state.genre_hint,
        "score_granularity": state.score_granularity,
        "score_scope": state.score_scope,
        "score_image_side": state.score_image_side,
        "pipeline_version": state.pipeline_version,
        "selection_config": state.selection_config,
        "file_check_mode": state.file_check_mode,
        "operation_check_mode": state.operation_check_mode,
        "operation_identities": state.operation_identities,
        "archive_parent": state.archive_parent,
        "archive_owner": state.archive_owner,
        "archive_root": state.archive_root,
        "archive_layout": state.archive_layout,
        "photo_items": list(state.photo_items or []),
        "groups": [asdict(g) for g in state.groups],
    }
    p = state_path(state.folder, state.job_id)
    with _STATE_LOCK:
        _atomic_json_write(p, data)
        if state.job_id and (getattr(JOBS.get(state.job_id), "project_id", "") or _session_memory_path(state.folder, state.job_id).exists()):
            _save_session_memory(view)
    _publish_review_images(view)


def _fill_group_a11_fields(g: dict, tycoon_ai: bool) -> None:
    """为老 state 的分组补 A1.1 字段。不凭旧 finished 认定人工确认。"""
    g.setdefault("ai_suggested_winner", None)
    g.setdefault("ai_suggested_runner_up", None)
    g.setdefault("recommendation_status", "")
    g.setdefault("ai_review_reasons", [])
    g.setdefault("review_resolutions", {})
    g.setdefault("version", 1)
    g.setdefault("review_status", "pending")
    g.setdefault("decision_source", "")
    g.setdefault("decided_at", "")

    merged = set(g.get("images") or []) | set(g.get("losers") or [])
    if g.get("winner"):
        merged.add(g["winner"])

    if g.get("applied"):
        # 已物理写盘的历史组：记录来源，保持现状，不再要求重新确认。
        g["review_status"] = "confirmed"
        g["decision_source"] = g.get("decision_source") or "legacy"
        return

    if tycoon_ai and g.get("ai_picked"):
        # 旧 AI 组：finished 既可能来自「全部接受」，也可能来自自动路径，
        # 无法区分 → 一律回到待确认，用新确认接口显式保存人工决定。
        g["finished"] = False
        g["winner"] = None
        g["losers"] = []
        best = None
        for p in g.get("images") or []:
            sc = (g.get("ai_scores") or {}).get(p)
            if isinstance(sc, dict) and sc.get("stars") is not None:
                best = p
                break
        g["ai_suggested_winner"] = best
        g["recommendation_status"] = "recommended" if best else "unknown"
        g["review_status"] = "pending"
        g["decision_source"] = ""
        if not g["ai_review_reasons"]:
            g["ai_review_reasons"] = ["旧版本状态已升级，请重新确认组内决定"]
        return

    if g.get("finished"):
        # fast/expert 人工擂台打完的组：属于人工决定。
        g["review_status"] = "confirmed"
        g["decision_source"] = g.get("decision_source") or "manual_arena"


def _migrate_state(data: dict) -> dict:
    """老版本 state 升级到 STATE_SCHEMA。
    遇到太老的版本直接报错让用户重跑（项目无 git、单 session）。"""
    schema = data.get("schema", 1)
    if schema == STATE_SCHEMA:
        return data
    if schema == 4:
        # v4 → v5: 加预筛字段
        for g in data.get("groups", []):
            g.setdefault("auto_rejected", [])
            g.setdefault("auto_reject_reasons", {})
            g.setdefault("auto_selected", False)
            g.setdefault("manual_restored", [])
        data.setdefault("prescreen_enabled", True)
        data.setdefault("prescreen_strength", "standard")
        data.setdefault("prescreen_reviewed", False)
        data.setdefault("prescreen_rejected", [])
        data.setdefault("prescreen_reject_reasons", {})
        data.setdefault("prescreen_restored", [])
        data["schema"] = 5
        # 继续 fallthrough 升到下一档
        schema = 5
    if schema == 5:
        # v5 → v6: 加 RAW+JPG 配对支持
        data.setdefault("companions", {})
        data["schema"] = 6
        schema = 6
    if schema == 6:
        # v6 → v7: A1.1 拆分 AI 建议 / 人工决定 / 归档状态。
        tycoon_ai = bool(data.get("tycoon_ai", False))
        for g in data.get("groups", []):
            _fill_group_a11_fields(g, tycoon_ai)
        data.setdefault("llm_model", None)
        data.setdefault("ai_reviewed", False)
        data.setdefault("job_id", "")
        data["schema"] = STATE_SCHEMA
        return data
    raise ValueError(
        f"state schema {schema} 太旧（仅支持 v4+）。"
        f"请删除 .pic_selecter_state.json 重新跑。"
    )


def load_state(folder: str, job_id: str = "") -> Optional[SessionState]:
    p = state_path(folder, job_id)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text())
        data = _migrate_state(data)
        groups = [_group_from_dict(g) for g in data["groups"]]
        sess = SessionState(
            folder=data["folder"],
            dry_run=data.get("dry_run", False),
            mode=data.get("mode", "copy"),
            engine=data.get("engine", "expert"),
            groups=groups,
            current_group=data.get("current_group", 0),
            threshold_near=data.get("threshold_near", THRESHOLD_NEAR),
            threshold_far=data.get("threshold_far", THRESHOLD_FAR),
            near_seconds=data.get("near_seconds", NEAR_SECONDS),
            prescreen_enabled=data.get("prescreen_enabled", True),
            prescreen_strength=data.get("prescreen_strength", "standard"),
            prescreen_reviewed=data.get("prescreen_reviewed", False),
            prescreen_rejected=data.get("prescreen_rejected", []),
            prescreen_reject_reasons=data.get("prescreen_reject_reasons", {}),
            prescreen_restored=data.get("prescreen_restored", []),
            undo_stack=[],
            meta={},
            companions=data.get("companions", {}),
            file_types=list(data.get("file_types") or ["jpg", "hif", "raw"]),
            prefer_preview=bool(data.get("prefer_preview", False)),
            photo_items=list(data.get("photo_items") or []),
            llm_model=data.get("llm_model"),
            llm_provider=data.get("llm_provider", ""),
            llm_base_url=data.get("llm_base_url", ""),
            llm_pool=bool(data.get("llm_pool", False)),
            tycoon_ai=bool(data.get("tycoon_ai", False)),
            ai_reviewed=bool(data.get("ai_reviewed", False)),
            job_id=data.get("job_id", ""),
            score_profile=data.get("score_profile", "standard"),
            raw_relax=bool(data.get("raw_relax", True)),
            genre_hint=data.get("genre_hint", ""),
            score_granularity=data.get("score_granularity", "single"),
            score_scope=data.get("score_scope", "selected_only"),
            score_image_side=data.get("score_image_side", 512),
            pipeline_version=data.get("pipeline_version", ""),
            selection_config=_saved_selection_config(data),
            operation_check_mode=data.get("operation_check_mode", ""),
            operation_identities=data.get("operation_identities", {}),
            archive_parent=data.get("archive_parent", ""),
            archive_owner=data.get("archive_owner", ""),
            archive_root=data.get("archive_root", ""),
            archive_layout=data.get("archive_layout", ""),
        )
        sess = _restore_source(sess)
        _publish_review_images(sess)
        return sess
    except Exception as e:
        logger.exception(f"读取状态失败: {e}")
        return None


def _group_from_dict(g: dict) -> GroupState:
    return GroupState(
        images=g.get("images", []),
        pending=g.get("pending", []),
        left=g.get("left"),
        right=g.get("right"),
        losers=g.get("losers", []),
        winner=g.get("winner"),
        extra_winners=g.get("extra_winners", []),
        finished=g.get("finished", False),
        applied=g.get("applied", False),
        id=g.get("id") or uuid.uuid4().hex,
        move_log=g.get("move_log", []),
        auto_rejected=g.get("auto_rejected", []),
        auto_reject_reasons=g.get("auto_reject_reasons", {}),
        auto_selected=g.get("auto_selected", False),
        manual_restored=g.get("manual_restored", []),
        ai_picked=g.get("ai_picked", False),
        ai_pick_reason=g.get("ai_pick_reason", ""),
        ai_ratings=g.get("ai_ratings", {}) or {},
        # CP21 R25：补评任务不写入任务注册表，重启后不可能仍在运行；读回的逐维进度记录按中断收尾。
        ai_scores={p: (_settle_interrupted_score(sc) if isinstance(sc, dict) and sc.get("dimension_active") else sc)
                   for p, sc in (g.get("ai_scores", {}) or {}).items()},
        ai_unscored_paths=g.get("ai_unscored_paths", []) or [],
        loser_reasons=g.get("loser_reasons", {}) or {},
        ai_suggested_winner=g.get("ai_suggested_winner"),
        ai_suggested_runner_up=g.get("ai_suggested_runner_up"),
        recommendation_status=g.get("recommendation_status", ""),
        ai_review_reasons=g.get("ai_review_reasons", []) or [],
        review_status=g.get("review_status", "pending"),
        decision_source=g.get("decision_source", ""),
        decided_at=g.get("decided_at", ""),
        version=g.get("version", 1),
        review_resolutions=g.get("review_resolutions", {}) or {},
        rating_decisions=g.get("rating_decisions", {}) or {},
        rating_writes=g.get("rating_writes", {}) or {},
        arena_number=g.get("arena_number") or 0,
    )


# ---------------- 任务注册表：后端重启后仍能看到并恢复任务 ----------------
JOBS_REGISTRY_SCHEMA = 1
_RUNNING_STATUSES = {"pending", "checking", "scanning", "hashing", "grouping", "paused"}
_JOBS_REGISTRY_SAVE_LOCK = threading.Lock()
_last_jobs_registry_save = 0.0


def _jobs_registry_path() -> Path:
    return DATA / "jobs_registry.json"


def _api_account_popup(job):
    kind = getattr(job.request_control, "error_kind", "") or job.api_error_kind
    return job.status in {"paused", "error", "interrupted"} and kind in {"api_balance", "api_authentication"}


def _job_to_registry(job: "JobState") -> dict:
    """把 JobState 压成可 JSON 序列化的最小快照（不含线程/控制器）。"""
    return {
        "job_id": job.job_id,
        "project_id": job.project_id, "part_index": job.part_index,
        "part_count": job.part_count, "part_size": job.part_size,
        "part_hold": job.part_hold,
        "project_merged": job.project_merged,
        "start_request_id": job.start_request_id,
        "session_phase": job.session_phase,
        "folder": job.folder,
        "dry_run": bool(job.dry_run),
        "mode": job.mode,
        "engine": job.engine,
        "status": job.status,
        "done": int(job.done or 0),
        "total": int(job.total or 0),
        "label": job.label or "",
        "error": job.error,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "threshold_near": job.threshold_near,
        "threshold_far": job.threshold_far,
        "near_seconds": job.near_seconds,
        "prescreen_enabled": bool(job.prescreen_enabled),
        "prescreen_strength": job.prescreen_strength,
        "face_aware": bool(job.face_aware),
        "llm_model": job.llm_model,
        "llm_provider": job.llm_provider,
        "llm_base_url": job.llm_base_url,
        "llm_pool": job.llm_pool,
        "rate_limit_retries": job.rate_limit_retries,
        "api_error": job.api_error,
        "api_error_kind": job.api_error_kind,
        "file_types": list(job.file_types or ["jpg", "hif", "raw"]),
        "prefer_preview": bool(job.prefer_preview),
        "score_granularity": job.score_granularity,
        "score_scope": job.score_scope,
        "score_image_side": int(job.score_image_side),
        "pipeline_version": job.pipeline_version,
        "selection_config": job.selection_config,
        "file_check_mode": job.file_check_mode,
        "operation_check_mode": job.operation_check_mode,
        "archive_parent": job.archive_parent,
        "archive_owner": job.archive_owner,
        "archive_root": job.archive_root,
        "archive_layout": job.archive_layout,
        "performance_profile": job.performance_profile,
        "group_strictness": job.group_strictness,
        "score_profile": job.score_profile,
        "raw_relax": bool(job.raw_relax),
        "genre_hint": job.genre_hint,
        "recursive": bool(job.recursive),
        "checkpoint_completed": int(job.checkpoint_completed or 0),
        "checkpoint_unit": job.checkpoint_unit,
        "autosave_status": job.autosave_status,
        "autosave_at": job.autosave_at,
        "input_manifest": job.input_manifest,
        "input_candidates": job.input_candidates,
        "pairing_complete": job.pairing_complete,
        "preparation_progress": job.preparation_progress,
        "skipped": job.skipped,
        "resume_history": job.resume_history,
        "resume_source_config": job.resume_source_config,
        "restart_requested": job.restart_requested,
        "source_offline": job.source_offline, "pending_sources": list(job.pending_sources),
        "scan_done": job.scan_done, "scan_total": job.scan_total,
        "ai_stage": job.ai_stage, "ai_done": job.ai_done, "ai_total": job.ai_total,
        "scoring_progress": job.scoring_progress,
        "wall_groups": job.wall_groups,
        "local_grouping_progress": job.local_grouping_progress,
        "checkpoint_stage": job.checkpoint_stage,
    }


def save_jobs_registry(force: bool = False, strict: bool = False) -> bool:
    """把任务列表落盘，供后端重启后恢复。节流写入，失败不影响主流程。"""
    global _last_jobs_registry_save
    if os.environ.get("PIC_SELECTER_NO_REGISTRY") == "1":
        return True
    now = time.time()
    with _JOBS_REGISTRY_SAVE_LOCK:
        if not force and now - _last_jobs_registry_save < 1.0:
            return True
        try:
            jobs = [_job_to_registry(job) for job in list(JOBS.values())]
            payload = {"schema": JOBS_REGISTRY_SCHEMA, "updated_at": now, "jobs": jobs}
            _atomic_json_write(_jobs_registry_path(), payload)
            _last_jobs_registry_save = now
            for job in list(JOBS.values()):
                if job.error == "任务列表尚未保存，请检查磁盘空间和权限":
                    job.error = None
            return True
        except Exception:
            for job in list(JOBS.values()):
                if job.worker_active or job.status == "queued":
                    job.autosave_status = "保存失败"
                    job.error = "任务列表尚未保存，请检查磁盘空间和权限"
            if strict:
                raise
            logger.warning("保存任务注册表失败", exc_info=True)
            return False


def _skipped_sample(records):
    """跳过列表：带上原因类别（供统计和筛选）；前端显示的是 reason 原文。旧任务里的旧原因文本照原样显示、类别为空。"""
    return [{"path": p, "reason": r,
             "kind": image_io.HEADER_CORRUPT if str(r).startswith(image_io.HEADER_CORRUPT_REASON) else None}
            for p, r in records]


def _restore_skipped(job, saved):
    if isinstance(saved, list):
        return [tuple(row) for row in saved if isinstance(row, (list, tuple)) and len(row) == 2
                and all(isinstance(value, str) for value in row)]
    # Older registries omitted skips. Accept only evidence from this run and its frozen inputs.
    if not job.status.startswith("done") or not 0 < job.started_at <= job.finished_at:
        return []
    inputs = {row["path"] for row in job.input_manifest or []}
    found = {}
    try:
        with skipped_log_path(job.folder).open(encoding="utf-8") as stream:
            for line in stream:
                values = line.rstrip("\n").split("\t", 2)
                if len(values) != 3 or values[1] not in inputs:
                    continue
                try:
                    stamp = int(values[0])
                except ValueError:
                    continue
                if int(job.started_at) <= stamp <= int(job.finished_at):
                    found[values[1]] = values[2]
    except OSError:
        pass
    return list(found.items())


def load_jobs_registry() -> None:
    """启动时读回任务列表；上次仍在运行的任务标为 interrupted，等待用户恢复。"""
    global JOB, SESSION, ACTIVE_JOB
    if os.environ.get("PIC_SELECTER_NO_REGISTRY") == "1":
        return
    path = _jobs_registry_path()
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("schema") != JOBS_REGISTRY_SCHEMA:
            return
        with _state_lock():
            for item in data.get("jobs") or []:
                job_id = str(item.get("job_id") or "")
                if not job_id or job_id in JOBS:
                    continue
                status = item.get("status") or "interrupted"
                if status in _RUNNING_STATUSES:
                    status = "interrupted"
                if status == "queued":
                    status = "part-paused"
                job = JobState(
                    job_id=job_id,
                    project_id=str(item.get("project_id") or ""),
                    part_index=int(item.get("part_index") or 0),
                    part_count=int(item.get("part_count") or 0),
                    part_size=int(item.get("part_size") or 0),
                    part_hold=bool(item.get("part_hold")) or status == "part-paused" or bool(item.get("project_id") and status == "interrupted"),
                    project_merged=bool(item.get("project_merged", False)),
                    start_request_id=str(item.get("start_request_id") or ""),
                    # 写星阶段以保存的决定及回执为准，注册表可能比它们早或晚落盘。
                    session_phase="" if item.get("mode") == "rate" else str(item.get("session_phase") or ""),
                    folder=item.get("folder") or "",
                    dry_run=bool(item.get("dry_run", False)),
                    mode=item.get("mode", "copy"),
                    engine=item.get("engine", "fast"),
                    status=status,
                    done=int(item.get("done") or 0),
                    total=int(item.get("total") or 0),
                    label=item.get("label") or ("上次退出时任务未完成，可恢复" if status == "interrupted" else ""),
                    error=item.get("error") or ("应用退出导致任务中断" if status == "interrupted" else None),
                    created_at=float(item.get("created_at") or 0.0),
                    started_at=float(item.get("started_at") or 0.0),
                    finished_at=float(item.get("finished_at") or 0.0),
                    threshold_near=int(item.get("threshold_near") or THRESHOLD_NEAR),
                    threshold_far=int(item.get("threshold_far") or THRESHOLD_FAR),
                    near_seconds=int(item.get("near_seconds") or NEAR_SECONDS),
                    prescreen_enabled=bool(item.get("prescreen_enabled", True)),
                    prescreen_strength=item.get("prescreen_strength", "standard"),
                    face_aware=bool(item.get("face_aware", True)),
                    llm_model=item.get("llm_model"),
                    llm_provider=item.get("llm_provider", ""),
                    llm_base_url=item.get("llm_base_url", ""),
                    llm_pool=bool(item.get("llm_pool", False)),
                    rate_limit_retries=item.get("rate_limit_retries", 5),
                    api_error=bool(item.get("api_error", False)),
                    api_error_kind=str(item.get("api_error_kind", "")),
                    file_types=list(item.get("file_types") or ["jpg", "hif", "raw"]),
                    prefer_preview=bool(item.get("prefer_preview", False)),
                    score_granularity=item.get("score_granularity", "single"),
                    score_scope=item.get("score_scope", "selected_only"),
                    score_image_side=int(item.get("score_image_side") or 512),
                    pipeline_version=item.get("pipeline_version", ""),
                    selection_config=_saved_selection_config(item),
                    operation_check_mode=item.get("operation_check_mode", ""),
                    archive_parent=item.get("archive_parent", ""),
                    archive_owner=item.get("archive_owner", ""),
                    archive_root=item.get("archive_root", ""),
                    archive_layout=item.get("archive_layout", ""),
                    performance_profile=item.get("performance_profile", "auto"),
                    group_strictness=item.get("group_strictness", "standard"),
                    score_profile=item.get("score_profile", "standard"),
                    raw_relax=bool(item.get("raw_relax", True)),
                    genre_hint=item.get("genre_hint") or "",
                    recursive=bool(item.get("recursive", True)),
                    checkpoint_completed=int(item.get("checkpoint_completed") or 0),
                    checkpoint_unit=item.get("checkpoint_unit") or "",
                    autosave_status=item.get("autosave_status") or "未开始",
                    autosave_at=float(item.get("autosave_at") or 0.0),
                    input_manifest=item.get("input_manifest"),
                    input_candidates=item.get("input_candidates"),
                    pairing_complete=bool(item.get("pairing_complete", True)),
                    preparation_progress=item.get("preparation_progress") or {},
                    resume_history=list(item.get("resume_history") or []),
                    resume_source_config=item.get("resume_source_config") if isinstance(item.get("resume_source_config"), dict) else None,
                    restart_requested=bool(item.get("restart_requested", False)),
                    source_offline=bool(item.get("source_offline", False)),
                    pending_sources=list(item.get("pending_sources") or []),
                    scan_done=int(item.get("scan_done") or 0), scan_total=int(item.get("scan_total") or 0),
                    ai_stage=item.get("ai_stage") or "", ai_done=int(item.get("ai_done") or 0),
                    ai_total=int(item.get("ai_total") or 0), checkpoint_stage=item.get("checkpoint_stage") or "",
                    scoring_progress=item.get("scoring_progress") if isinstance(item.get("scoring_progress"), dict) else {},
                    wall_groups=item.get("wall_groups") if isinstance(item.get("wall_groups"), dict) else {},
                    local_grouping_progress=item.get("local_grouping_progress") if isinstance(item.get("local_grouping_progress"), dict) else {},
                )
                if not job.checkpoint_unit:
                    try:
                        checkpoint_data = _read_job_checkpoint(job.folder, job_id)
                        checkpoint = checkpoint_data.get("checkpoint")
                        if (checkpoint_data.get("schema") == AUTOSAVE_SCHEMA
                                and isinstance(checkpoint, dict)):
                            job.checkpoint_stage = checkpoint_data.get("stage") or "started"
                            job.checkpoint_completed, job.checkpoint_unit = checkpoint_progress(checkpoint, job.checkpoint_stage)
                            if job.input_manifest is None:
                                job.input_manifest = checkpoint_data.get("inputs")
                    except (OSError, ValueError, TypeError):
                        pass
                job.skipped = _restore_skipped(job, item.get("skipped"))
                JOBS[job_id] = job
            if ACTIVE_JOB is None and JOBS:
                ACTIVE_JOB = max(JOBS.values(), key=lambda j: j.created_at or 0.0).job_id
                JOB = JOBS[ACTIVE_JOB]
                SESSION = SESSIONS.get(ACTIVE_JOB)
    except Exception:
        logger.warning("读取任务注册表失败", exc_info=True)


def _infos_from_state(session: SessionState) -> list[ImageInfo]:
    """用已保存的照片清单重建最小 ImageInfo，供恢复后的再次评分使用。"""
    infos: list[ImageInfo] = []
    seen: set[str] = set()
    companions = session.companions or {}
    for item in session.photo_items or []:
        path = item.get("path")
        if not path or path in seen:
            continue
        seen.add(path)
        infos.append(ImageInfo(
            file_check_mode=session.file_check_mode,
            path=path,
            phash=str(item.get("phash") or ""),
            timestamp=item.get("timestamp"),
            size=int(item.get("size") or 0),
            mtime=float(item.get("mtime") or 0.0),
            companions=list(companions.get(path, [])),
        ))
    for group in session.groups:
        for path in group.images:
            if not path or path in seen:
                continue
            seen.add(path)
            infos.append(ImageInfo(
            file_check_mode=session.file_check_mode,
                path=path,
                phash="",
                companions=list(companions.get(path, [])),
            ))
    job = JOBS.get(session.job_id)
    saved = _saved_input_infos(job) if job else {}
    for info in infos:
        previous = (saved.get(info.path) or {}).get("info") or {}
        for name in ImageInfo.__dataclass_fields__:
            if not getattr(info, name) and previous.get(name) is not None:
                setattr(info, name, copy.deepcopy(previous[name]))
    return infos


def _saved_input_infos(job):
    records = {}
    try:
        records.update(json.loads((_work_dir_for(job.folder) / ".shiguang2_inputs.json").read_text()).get("files", {}))
    except (OSError, ValueError, TypeError):
        pass
    try:
        data = _read_job_checkpoint(job.folder, job.job_id)
        for item in data.get("inputs", []):
            if isinstance(item.get("info"), dict):
                previous = records.get(item["path"]) or {}
                info = dict(item["info"])
                for name, value in (previous.get("info") or {}).items():
                    current = info.get(name)
                    if current is None or isinstance(current, (str, list, dict, int, float, bool)) and not current:
                        info[name] = value
                records[item["path"]] = {**previous, **item, "info":info}
    except (OSError, ValueError, TypeError):
        pass
    return {p: r for p, r in records.items()
            if (r.get("info") or {}).get("file_check_mode", "content") == job.file_check_mode}


def _sync_session_phase(job: JobState, state: Optional[SessionState] = None) -> None:
    """分析结束不等于已选片、已写入；所有入口从实际会话推导同一阶段。"""
    from pic_selecter.rating_decisions_v2 import progress as rating_progress
    if state is None:
        phase = job.session_phase
        if not phase:
            return
    elif state.mode == "rate" and state.tycoon_ai and state.selection_config.get("archive_layout") == "levels_0123":
        records = [rating_progress(state, group) for group in state.groups]
        if records and all(record["confirmed"] for record in records):
            phase = "complete" if not state.dry_run and all(record["complete"] for record in records) else "write"
        else:
            phase = "ai-review"
    elif state.groups and state.tycoon_ai and state.selection_config.get("archive_layout") == "levels_0123" and all(
            rating_progress(state, g)["confirmed"] for g in state.groups):
        phase = "complete" if all(rating_progress(state, g)["complete"] for g in state.groups) else "write"
    elif state.groups and all(g.applied and (g.finished or
            (state.tycoon_ai and state.selection_config.get("archive_layout") == "levels_0123")) for g in state.groups):
        phase = "complete"
    elif state.prescreen_enabled and not state.prescreen_reviewed and not state.tycoon_ai:
        phase = "prescreen"
    elif state.tycoon_ai and not state.ai_reviewed and any(
            not g.finished or g.review_status != "confirmed" for g in state.groups):
        phase = "ai-review"
    elif any(not g.finished for g in state.groups):
        phase = "selection"
    elif any(not g.applied for g in state.groups):
        phase = "write"
    else:
        phase = "complete"
    job.session_phase = phase
    if job.status in {"done", "done(ai-review)", "done(prescreen)"}:
        job.status = "done(ai-review)" if phase == "ai-review" else "done"
        job.label = {"prescreen": "初筛完成，待确认", "ai-review": "评分完成，待确认",
                     "selection": "分组完成，待选片", "write": "选片完成，待写入",
                     "complete": "任务完成"}[phase]


def _repair_terminal_job(job: JobState) -> None:
    if job.worker_active or job.status not in {"done", "done(ai-review)", "done(prescreen)"}:
        return
    state = SESSIONS.get(job.job_id)
    if state is None and not job.session_phase:
        try:
            memory = _load_session_memory(job)
            state = memory[0] if memory else load_state(job.folder, job.job_id)
            if state is not None and state.job_id != job.job_id:
                state = None
        except (OSError, ValueError, TypeError, KeyError):
            logger.warning("任务阶段读取失败：%s", job.job_id, exc_info=True)
    if state is None and not job.session_phase and job.mode == "rate":
        # 缺少结果或写星回执时，不能仅凭旧 done 状态宣称星级已经写完。
        job.session_phase = "write"
    if state is not None or job.session_phase:
        _sync_session_phase(job, state)


def _job_can_delete(job: JobState) -> bool:
    return (job.status in {"done", "error", "cancelled", "interrupted"}
            and not job.worker_active
            and job.review_rerate.get("status") not in {"pending", "running"}
            and (job.status != "done" or job.session_phase in {"", "complete"}))


def _install_saved_session(job: JobState, saved: SessionState, *, persist: bool = True) -> None:
    """把一个已保存的 session 接到 job 上，直接进入待复核/完成状态。"""
    global SESSION
    image_count = sum(len(g.images) for g in saved.groups)
    saved.job_id = job.job_id
    job.pipeline_version = saved.pipeline_version
    job.selection_config = copy.deepcopy(saved.selection_config)
    job.operation_check_mode = saved.operation_check_mode
    job.archive_root, job.archive_layout = saved.archive_root, saved.archive_layout
    job.archive_parent, job.archive_owner = saved.archive_parent, saved.archive_owner
    if saved.llm_provider and saved.llm_base_url:
        if job.llm_provider != saved.llm_provider or job.llm_base_url != saved.llm_base_url:
            job.llm_api_key = ""
        job.llm_provider, job.llm_base_url = saved.llm_provider, saved.llm_base_url
        job.llm_model = saved.llm_model or job.llm_model
        job.llm_pool = saved.llm_pool
    SESSIONS[job.job_id] = saved
    SESSION = saved
    job.status = "done"
    _sync_session_phase(job, saved)
    job.done = job.total = image_count
    job.scan_done = job.scan_total = image_count
    job.finished_at = time.time()
    job.error = None
    INFOS_BY_JOB[job.job_id] = _infos_from_state(saved)
    if persist:
        save_state(saved)


def _latest_autosave_job_id(folder: str) -> str:
    """读取最新 AI checkpoint 的 job_id，用来判断 state 是否属于同一轮运行。"""
    try:
        data = json.loads(autosave_path(folder).read_text(encoding="utf-8"))
        return str(data.get("job_id") or "")
    except (OSError, ValueError, TypeError):
        return ""


def _checkpoint_config_for_job(job: JobState) -> dict:
    return {"engine": job.engine, "model": job.llm_model,
            "provider": job.llm_provider, "base_url": job.llm_base_url,
            "group_strictness": job.group_strictness, "score_profile": job.score_profile,
            "raw_relax": job.raw_relax, "genre_hint": job.genre_hint if job.genre_hint not in ("auto", "") else "",
            "score_granularity": job.score_granularity, "score_scope": job.score_scope,
            "score_image_side": job.score_image_side, "file_types": list(grouper.normalize_file_types(job.file_types)),
            "prefer_preview": job.prefer_preview, "recursive": job.recursive,
            **({"pipeline_version": job.pipeline_version, "selection_config": job.selection_config} if job.pipeline_version else {}),
            **({"selection_config": {"file_check_mode": "filename"}} if job.file_check_mode == "filename" and not job.pipeline_version else {})}


def _resume_plan(job: JobState) -> dict:
    """只读检查；不清缓存、不启动线程，也不把失效断点降级为从头运行。"""
    if not job.pairing_complete and job.input_candidates:
        return {"can_resume": True, "can_restart": True, "saved": None,
                "manifest": job.input_manifest,
                "reason": "继续照片准备，复用已保存的配对核验及缓存。",
                "progress": dict(job.preparation_progress)}
    try:
        memory = _load_session_memory(job) if job.job_id not in SESSIONS else None
    except (OSError, ValueError, TypeError, KeyError):
        return {"can_resume": False, "can_restart": False, "saved": None,
                "manifest": job.input_manifest, "reason": "任务记录暂时无法读取，已保留原数据，请检查后重试。"}
    saved = SESSIONS.get(job.job_id) or (memory[0] if memory else load_state(job.folder, job.job_id))
    if saved and saved.groups and not job.pending_sources and (not saved.job_id or saved.job_id == job.job_id):
        return {"can_resume": True, "reason": "已保存人工复核进度，直接接续，无需重新请求 AI。",
                "saved": saved, "manifest": job.input_manifest,
                "infos": memory[1] if memory else None}
    data, cache = {}, {}
    try:
        data = _read_job_checkpoint(job.folder, job.job_id)
    except (OSError, ValueError, TypeError):
        pass
    try:
        cache = json.loads(infos_cache_path(job.folder, job.job_id).read_text(encoding="utf-8")).get("files", {})
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    manifest = job.input_manifest
    if manifest is None:
        manifest = data.get("inputs")
    if manifest is None and cache:
        manifest = [dict(record, path=path, companions=record["info"].get("companions", []))
                    for path, record in cache.items() if isinstance(record, dict) and isinstance(record.get("info"), dict)]
    if manifest is None and job.photo_items:
        manifest = [_input_record(item["path"]) for item in job.photo_items]
    recorded_config = data.get("config") if isinstance(data.get("config"), dict) else _checkpoint_config_for_job(job)
    result = {"can_resume": False, "reason": "断点缺失、损坏或不兼容，需要确认后重新分析。",
              "saved": None, "manifest": manifest, "can_restart": True,
              "source_config": {k: v for k, v in recorded_config.items()
                                if k in _checkpoint_config_for_job(job)},
              "progress": {key: len(value) for key, value in data.get("checkpoint", {}).items()
                           if key in {"groups", "picks", "v42_stages", "score_batches"}
                           and isinstance(value, dict)}}
    stages = data.get("checkpoint", {}).get("v42_stages", {})
    result["progress"].update(
        classified=sum(isinstance(s.get("profile"), dict) and s["profile"].get("classification_status") == "ready"
                       for s in stages.values() if isinstance(s, dict)),
        scored=sum(isinstance(s.get("result"), dict) and s["result"].get("score_status") == "scored"
                   and s["result"].get("status") == "final"
                   and (not _score_requires_review(s["result"]) or
                        type(s["result"].get("total_score")) in {int, float}
                        and math.isfinite(s["result"]["total_score"]) and 0 <= s["result"]["total_score"] <= 100)
                   for s in stages.values() if isinstance(s, dict)))
    if not isinstance(manifest, list) or not manifest:
        result.update(can_restart=False, reason="原任务照片清单缺失，无法保证只处理原来的照片。请从首页新建任务。")
        return result
    for item in manifest:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            result.update(can_restart=False, reason="原任务照片清单损坏，请从首页新建任务。")
            return result
        if (not isinstance(item.get("companions", []), list)
                or any(not isinstance(p, str) for p in item.get("companions", []))
                or not isinstance(item.get("companion_stats", []), list)
                or any(not isinstance(c, dict) or not isinstance(c.get("path"), str)
                       for c in item.get("companion_stats", []))):
            result.update(can_restart=False, reason="原任务照片清单损坏，请从首页新建任务。")
            return result
        cached = photo_cache.lookup(item["path"], item.get("companions", []), file_check_mode=job.file_check_mode)
        current = _input_record(item["path"], item.get("companions", []), file_check_mode=job.file_check_mode)
        if not Path(job.folder).is_dir() and (cached or item["path"] in job.pending_sources):
            continue
        if job.file_check_mode == "filename" and current.get("weak_identity") != item.get("weak_identity"):
            result["reason"] = "照片路径、属性或伴随集合已变化，请新建任务。"
            return result
        if current["size"] is None or any(current[k] != item.get(k) for k in ("size", "mtime_ns")):
            result["reason"] = f"原任务照片已修改或无法访问：{Path(item['path']).name}。请确认后重新分析。"
            return result
        for companion in item.get("companions", []):
            if not Path(companion).is_file():
                result["reason"] = f"原任务伴随文件无法访问：{Path(companion).name}。"
                return result
        for companion in item.get("companion_stats", []):
            current = _input_record(companion["path"])
            if any(current[k] != companion.get(k) for k in ("size", "mtime_ns")):
                result["reason"] = f"原任务伴随文件已变化：{Path(companion['path']).name}。"
                return result
    checkpoint_path = job_checkpoint_path(job.folder, job.job_id)
    checkpoint_exists = (bool(data) or checkpoint_path.exists() or checkpoint_path.with_suffix(".previous.json").exists()
                         or autosave_path(job.folder, job.job_id).exists())
    if job.engine != "tycoon" or (not checkpoint_exists and not job.ai_stage and not job.checkpoint_completed):
        result.update(can_resume=True, reason="该部分尚未开始，将按原照片清单开始处理。" if job.project_id and not job.started_at
                      else "继续原任务的本地分析，新增照片不会加入。")
        return result
    # 新断点自带输入指纹；旧断点使用原来的本地分析缓存交叉验证。
    records = data.get("inputs")
    if records is None:
        records = [dict(record["info"], path=path) for path, record in cache.items()
                   if isinstance(record, dict) and isinstance(record.get("info"), dict)]
    try:
        from types import SimpleNamespace
        infos = [SimpleNamespace(path=item["path"], phash=item.get("phash", ""), companions=item.get("companions", [])) for item in records]
        diagnostics = []
        checkpoint = load_ai_checkpoint(job.folder, _checkpoint_config_for_job(job), infos,
                                        job_id=job.job_id, diagnostics=diagnostics, source_config=job.resume_source_config)
        if checkpoint is not None:
            result.update(can_resume=True, reason=diagnostics[-1] if diagnostics else
                          "复用已保存的成功结果，仅处理未完成部分。")
            result["checkpoint"] = checkpoint
        elif diagnostics:
            result["reason"] = diagnostics[-1]
    except (TypeError, ValueError, KeyError):
        pass
    return result


AUTO_WIN_MARGIN = {
    # 最佳 vs 第二名差距大于此值 → 整组自动定胜负，无需用户在擂台决定
    "standard": 18.0,
    "aggressive": 10.0,
}

AUTO_KICK_MARGIN = {
    # 最佳 vs 某候选差距大于此值 → 直接淘汰该候选（即使不能整组定胜负）
    # 比 AUTO_WIN_MARGIN 略低：更激进地剔除明显次优，减少擂台轮数
    "standard": 14.0,
    "aggressive": 8.0,
}


def _quality_score(info: ImageInfo) -> float:
    """旧版工程师质量分（0-100）。保留作 fallback / 显示。"""
    q = info.quality or {}
    try:
        return float(q.get("quality_score", 50.0))
    except (TypeError, ValueError):
        return 50.0


def _aesthetic_score(info: ImageInfo) -> Optional[float]:
    """融合美学子分（0-10）。三模型可用即一起平均，提升组内区分度。

    单独看 NIMA 分布太窄（实测一组连拍 spread 才 0.24），
    把 MUSIQ（0-100 → /10）和 CLIP-IQA（0-1 → ×10）也归一进来，
    spread 立刻能拉到 ~1（4 倍区分度），组内排序才稳。
    """
    q = info.quality or {}
    nima = getattr(info, "aesthetic_score", None)
    if nima is None:
        nima = q.get("aesthetic_score")
    musiq = getattr(info, "musiq_score", None)
    if musiq is None:
        musiq = q.get("musiq_score")
    clipiqa = getattr(info, "clipiqa_score", None)
    if clipiqa is None:
        clipiqa = q.get("clipiqa_score")

    parts: list[float] = []
    for v, scale in ((nima, 1.0), (musiq, 0.1), (clipiqa, 10.0)):
        try:
            if v is not None:
                parts.append(float(v) * scale)
        except (TypeError, ValueError):
            pass
    return sum(parts) / len(parts) if parts else None


def _face_quality_score(info: ImageInfo) -> float:
    """脸部质量子分（0-1）。无脸时返回 0.5 中性。

    考虑：脸锐度 + 眼睛开合 + 没贴边。
    """
    q = info.quality or {}
    face_count = q.get("face_count") or 0
    if face_count == 0:
        return 0.5
    face_sharp = q.get("face_sharpness")
    eyes = q.get("eyes_open_score")
    clipped = q.get("face_clipped")
    score = 0.5
    if face_sharp is not None:
        # 200+ 锐度算高分，30- 算低
        score += min(0.3, max(-0.3, (float(face_sharp) - 70) / 400))
    if eyes is not None:
        if eyes < 0.15:
            score -= 0.35  # 闭眼重罚
        elif eyes < 0.25:
            score -= 0.1
    if clipped:
        score -= 0.1
    return max(0.0, min(1.0, score))


def _subject_sharpness(info: ImageInfo) -> float:
    """主体锐度（0-1）：人脸优先 > 显著区 > 整图。"""
    q = info.quality or {}
    face_count = q.get("face_count") or 0
    face_sharp = q.get("face_sharpness")
    if face_count > 0 and face_sharp is not None:
        return min(1.0, float(face_sharp) / 300.0)
    sal = q.get("salient_sharpness")
    if sal is not None:
        return min(1.0, float(sal) / 300.0)
    blur = q.get("blur_score") or 0
    return min(1.0, float(blur) / 200.0)


def _composite_score(info: ImageInfo, main_subject_present: bool = False) -> float:
    """组内排名用的合成分。范围 ~0-10，越大越好。

    权重：美学 0.50 · 主体锐度 0.20 · 脸部质量 0.15 · 旧技术分 0.15
    主角出现时给 +0.5 加成。
    """
    local=(info.quality or {}).get("selection_result")
    if local and local.get("recommendation") is not None:
        return local["recommendation"]
    aes = _aesthetic_score(info)
    aes01 = (aes / 10.0) if aes is not None else 0.5
    subj = _subject_sharpness(info)
    facq = _face_quality_score(info)
    techq = _quality_score(info) / 100.0  # 0-1

    score = (0.50 * aes01 + 0.20 * subj + 0.15 * facq + 0.15 * techq) * 10.0
    if main_subject_present:
        score += 0.5
    # 致命旗（闭眼 / 严重糊脸）一刀压低
    flags = _quality_flags(info)
    if "eyes_closed" in flags:
        score -= 1.5
    if "face_very_blurry" in flags or "very_blurry" in flags:
        score -= 1.2
    if "underexposed" in flags or "overexposed" in flags:
        score -= 0.5
    return score


def _quality_flags(info: ImageInfo) -> set[str]:
    q = info.quality or {}
    flags = q.get("flags") or []
    return set(flags if isinstance(flags, list) else [])


def _fatal_flags(info: ImageInfo) -> int:
    """致命问题计数（多信号合议用）：达到 min_fatal 才考虑自动否决。"""
    flags = _quality_flags(info)
    fatal = 0
    if "eyes_closed" in flags:
        fatal += 1
    if "very_blurry" in flags or "face_very_blurry" in flags:
        fatal += 1
    if "underexposed" in flags or "overexposed" in flags:
        fatal += 1
    if "too_small" in flags or "tiny_file" in flags:
        fatal += 1
    if "low_information" in flags:
        fatal += 1
    # 美学 2-of-3 低 = 一个 fatal 信号（之前完全没参与合议）
    if "low_aesthetic" in flags:
        fatal += 1
    return fatal


def _auto_reject_reason(info: ImageInfo) -> Optional[str]:
    """单图绝对判定（仅用于明显废片，比如截图、严重曝光错误）。

    组内相对判定改在 _init_group_with_prescreen_v2 里做。
    """
    q = info.quality or {}
    if (q.get("selection_result") or {}).get("fallback"):
        return None
    if not q.get("auto_reject"):
        return None
    return q.get("reject_reason") or "智能初筛"


_FILENAME_DT_PATTERNS = (
    # 20261014_123456 / 20261014-123456 / 20261014 123456
    re.compile(r"(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[-_.T ]?(\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})"),
    # 20261014（只有日期）
    re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)"),
    # 2026-10-14（只有日期）
    re.compile(r"(20\d{2})-(\d{2})-(\d{2})"),
)


def _extract_datetime_fallback(path: str) -> Optional[str]:
    """没有 EXIF 拍摄时间时，依次尝试文件名时间戳、文件修改时间。

    返回 ISO 8601 字符串（如 2026-10-14T12:34:56），无法确定时返回 None。
    """
    name = Path(path).name

    for pattern in _FILENAME_DT_PATTERNS:
        m = pattern.search(name)
        if not m:
            continue
        groups = list(m.groups()) + ["00", "00", "00"]
        year, month, day = groups[0], groups[1], groups[2]
        hour, minute, second = groups[3], groups[4], groups[5]
        try:
            dt = datetime(
                int(year), int(month), int(day),
                int(hour), int(minute), int(second),
            )
        except ValueError:
            continue
        return dt.strftime("%Y-%m-%dT%H:%M:%S")

    # 文件名里没有可识别的时间戳：退回文件修改时间
    try:
        st = Path(path).stat()
        return datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%dT%H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return None


def _meta_entry(info: ImageInfo) -> dict:
    """合并 EXIF 摘要 + 质量信号给前端用（擂台两图差异提示靠这个）。"""
    out: dict = dict(info.exif_summary or {})
    # 如果没有 EXIF datetime，尝试从文件名或 mtime 回退
    if not out.get("datetime"):
        dt_fallback = _extract_datetime_fallback(info.path)
        if dt_fallback:
            out["datetime"] = dt_fallback
    q = info.quality or {}
    for k in ("quality_score", "blur_score", "brightness_mean",
              "face_count", "face_sharpness", "eyes_open_score",
              "salient_sharpness", "aesthetic_score",
              "musiq_score", "clipiqa_score",
              "llm_verdict", "llm_reason"):
        v = q.get(k)
        if v is not None:
            out[k] = v
    # 也直接从 info 上读（compute_infos 写到了 quality dict 里，但兜底）
    aes = getattr(info, "aesthetic_score", None)
    if aes is not None and "aesthetic_score" not in out:
        out["aesthetic_score"] = aes
    for k in ("musiq_score", "clipiqa_score", "llm_verdict", "llm_reason"):
        v = getattr(info, k, None)
        if v is not None and k not in out:
            out[k] = v
    flags = q.get("flags") or []
    if flags:
        out["flags"] = list(flags) if isinstance(flags, list) else []
    return out


def _prescreen_rejections(infos: list[ImageInfo]) -> tuple[list[str], dict[str, str]]:
    rejected: list[str] = []
    reasons: dict[str, str] = {}
    for info in infos:
        reason = _auto_reject_reason(info)
        if reason:
            rejected.append(info.path)
            reasons[info.path] = reason
    return rejected, reasons


def _infos_from_memory_or_cache(folder: str) -> list[ImageInfo]:
    LAST_INFOS = _task_view("LAST_INFOS", globals()["LAST_INFOS"])
    if LAST_INFOS:
        return LAST_INFOS
    # 缓存已禁用：LAST_INFOS 没有就空列表（用户需要重新 /api/start）
    return []


def build_prescreen_session_from_infos(
    folder: str,
    dry_run: bool,
    mode: str,
    infos: list[ImageInfo],
    threshold_near: int,
    threshold_far: int,
    near_seconds: int,
    prescreen_enabled: bool,
    prescreen_strength: str,
    engine: str = "fast",
    file_types=None,
    prefer_preview: bool = False,
    job_id: str = "",
) -> SessionState:
    rejected, reasons = _prescreen_rejections(infos) if prescreen_enabled else ([], {})
    state = SessionState(
        folder=folder,
        dry_run=dry_run,
        mode=mode,
        engine=engine,
        job_id=job_id,
        groups=[],
        threshold_near=threshold_near,
        threshold_far=threshold_far,
        near_seconds=near_seconds,
        prescreen_enabled=prescreen_enabled,
        prescreen_strength=prescreen_strength,
        prescreen_reviewed=False,
        prescreen_rejected=rejected,
        prescreen_reject_reasons=reasons,
        prescreen_restored=[],
        meta={i.path: _meta_entry(i) for i in infos},
        file_types=list(file_types or ["jpg", "hif", "raw"]),
        prefer_preview=prefer_preview,
    )
    _inherit_archive(state, JOBS.get(job_id))
    save_state(state)
    return state


def _init_group_without_prescreen(group_infos: list[ImageInfo]) -> GroupState:
    paths = [info.path for info in group_infos]
    gs = GroupState(images=list(paths))
    if len(paths) == 1:
        gs.winner = paths[0]
        gs.finished = True
    else:
        gs.left = paths[0]
        gs.right = paths[1]
        gs.pending = paths[2:]
    return gs


def _local_recommendations(state, raw_groups, config, cancel_check=None):
    from pic_selecter import selection, vision, grouping_v23
    state.pipeline_version=selection.VERSION
    state.selection_config=copy.deepcopy(config)
    with vision.model_session():
        recommendations = [grouping_v23.recommend(raw, config, cancel_check) if grouping_v23.active(config)
                           else selection.recommend(raw, config) for raw in raw_groups]
    for group,recommendation in zip(state.groups,recommendations):
        group.ai_suggested_winner=recommendation["best"]
        group.ai_suggested_runner_up=recommendation["runner_up"]
        group.recommendation_status=recommendation["recommendation_status"]
        group.ai_pick_reason=recommendation["pick_reason"]
        if len(group.images)>1 and recommendation["best"]:
            ordered=recommendation["selected"]+[p for p in group.images if p not in recommendation["selected"]]
            group.left,group.right,group.pending=ordered[0],ordered[1],ordered[2:]


# 不同初筛档位的"相对淘汰"参数：bottom_frac 是组内排名垫底比例，
# min_absolute 是绝对分下限（低于此才考虑否决）。多信号合议（fatal ≥ 2）也是必要条件。
# 组内相对淘汰参数：
# - bottom_frac:   组内排名后 X% 才算 "候选拒"
# - min_absolute:  绝对 composite 分低于此才考虑（避免拒掉整体水平就高的组）
# - min_fatal:     合议要求的 fatal 信号数（low_aesthetic 现在也算 fatal）
# - min_relative_gap: composite 比组内最高低 X% → 即使没硬伤也拒。这是新加的
#                  路径——之前组里都是"美学正常但有强弱差距"的图根本拒不到任何一张。
# - max_keep_score: 即使排名垫底，绝对分 ≥ 此就一律 pass（防止误杀整组都不错的情况）
PRESCREEN_PROFILES = {
    "standard": {
        "bottom_frac": 0.30, "min_absolute": 4.5, "min_fatal": 2,
        # 实测一组连拍图美学融合分 spread 在 14% 上下；阈值卡在 12% 能拒掉
        # 明显垫底的那 1-2 张，又不会误杀 spread 小（≤10%）的优质组
        "min_relative_gap": 0.12, "max_keep_score": 6.8,
    },
    "aggressive": {
        "bottom_frac": 0.50, "min_absolute": 5.5, "min_fatal": 1,
        # 进阶档：8% 差距就算"明显落后"，拒得更狠
        "min_relative_gap": 0.08, "max_keep_score": 7.5,
    },
}
# 前端用 "advanced"；alias 防止 .get("advanced") 静默 fallback 到 standard。
PRESCREEN_PROFILES["advanced"] = PRESCREEN_PROFILES["aggressive"]


def _init_group_with_prescreen(
    group_infos: list[ImageInfo],
    strength: str,
    main_subject_ids: Optional[set] = None,
) -> GroupState:
    """新版组内相对排名 + 多信号合议初筛。

    流程：
    1. 算每张的 composite 分（美学 + 主体锐度 + 脸质 + 技术分），主角出现加分。
    2. 单图绝对致命旗（截图 / 严重曝光）→ 直接 reject。
    3. 多图：组内按 composite 降序。AI 候选 = 第一名。
       垫底 bottom_frac 的、且绝对分 < min_absolute、且 fatal_flags >= min_fatal → reject。
    4. 组内全部都低于 min_absolute → AI 撒手（全留进擂台）。
    5. 仅剩 1 张 → 直接当 winner（auto_selected）。
    """
    paths = [info.path for info in group_infos]
    gs = GroupState(images=list(paths))

    profile = PRESCREEN_PROFILES.get(strength, PRESCREEN_PROFILES["standard"])

    # ---- 步骤 1：单图绝对致命否决（仅当问题特别明显） ----
    candidates: list[ImageInfo] = []
    for info in group_infos:
        flags = _quality_flags(info)
        # 截图 / 文件异常小 / 严重过曝/欠曝 → 直接 reject（这是工程师都同意的明显问题）
        absolute_fatal = bool(flags & {"too_small", "tiny_file"})
        if absolute_fatal:
            reason = _auto_reject_reason(info) or "明显非拍摄文件"
            gs.losers.append(info.path)
            gs.auto_rejected.append(info.path)
            gs.auto_reject_reasons[info.path] = reason
        else:
            candidates.append(info)

    if not candidates:
        gs.finished = True
        gs.auto_selected = bool(paths)
        return gs

    if len(candidates) == 1:
        gs.winner = candidates[0].path
        gs.finished = True
        gs.auto_selected = len(paths) > 1 or bool(gs.auto_rejected)
        return gs

    # ---- 步骤 2：主角识别 → composite 分 ----
    def _has_main_subject(info: ImageInfo) -> bool:
        if not main_subject_ids:
            return False
        ids = getattr(info, "_main_subject_ids", None)
        if ids is None:
            return False
        return bool(ids & main_subject_ids)

    scored = [
        (info, _composite_score(info, main_subject_present=_has_main_subject(info)))
        for info in candidates
    ]
    scored.sort(key=lambda x: x[1], reverse=True)

    # ---- 步骤 3：相对淘汰（多信号合议） ----
    n = len(scored)
    top_score = scored[0][1]

    # 极端情况：组内全部都低于 min_absolute → 全留，AI 撒手
    if top_score < profile["min_absolute"]:
        survivors = [info for info, _ in scored]
    else:
        # 至少 1 张可候选（n=2 时也能拒最差那张）；上限 n//2 保证至少留一半进擂台。
        # 之前 max(0, int(n*0.3)) → n=2/3 时 bottom_count=0，小组永远拒不到。
        if n >= 2:
            bottom_count = max(1, int(round(n * profile["bottom_frac"])))
            bottom_count = min(bottom_count, n // 2 if n >= 4 else 1)
        else:
            bottom_count = 0
        min_relative_gap = profile.get("min_relative_gap", 1.0)
        max_keep_score = profile.get("max_keep_score", 999.0)
        survivors: list[ImageInfo] = []
        for rank, (info, score) in enumerate(scored):
            is_bottom = rank >= n - bottom_count
            fatal = _fatal_flags(info)
            # 两条拒片路径，垫底排名是共同前提：
            # A) 经典路径：绝对分低 + fatal 信号合议达标（适合"真有硬伤"）
            # B) 相对路径：比组内 top 落后 ≥ min_relative_gap 且自身没好到能锁定（
            #    适合"组里都没硬伤但有明显强弱"——这是实测中的常态，
            #    之前 expert 模式完全拒不到任何这类图）
            path_absolute = (score < profile["min_absolute"]
                             and fatal >= profile["min_fatal"])
            score_gap_pct = ((top_score - score) / top_score) if top_score > 0 else 0
            path_relative = (score_gap_pct >= min_relative_gap
                             and score < max_keep_score)
            should_reject = is_bottom and (path_absolute or path_relative)
            if should_reject:
                if path_relative and not path_absolute:
                    reason = "同组美学/质量评分明显落后"
                else:
                    reason = _auto_reject_reason(info) or "同组中评分明显较低"
                gs.losers.append(info.path)
                gs.auto_rejected.append(info.path)
                gs.auto_reject_reasons[info.path] = reason
            else:
                survivors.append(info)

    if not survivors:
        gs.finished = True
        gs.auto_selected = True
        return gs

    if len(survivors) == 1:
        gs.winner = survivors[0].path
        gs.finished = True
        gs.auto_selected = True
        return gs

    # 把 AI 候选放在第一位，让擂台一开始就是它
    survivor_scores = {info.path: _composite_score(info, _has_main_subject(info))
                       for info in survivors}
    survivors.sort(key=lambda i: survivor_scores[i.path], reverse=True)

    remaining = [info.path for info in survivors]
    gs.left = remaining[0]
    gs.right = remaining[1] if len(remaining) > 1 else None
    gs.pending = remaining[2:]
    return gs


def _identify_main_subjects(infos: list[ImageInfo]) -> set:
    """全相册人脸聚类 → 找出"主角"人脸 ID 集合。

    返回 set[int] —— 主角的脸簇 id。同时把 `_main_subject_ids` 字段直接挂到
    每张 info 上（per-image 主角集合），后续 _init_group_with_prescreen 直接读。

    定义：出现次数 ≥ max(3, 总人脸数 × 0.2) 的脸簇就算主角。
    人脸 ID 匹配阈值：cosine 余弦 > 0.65。
    """
    import numpy as np

    # 收集 (info_idx, face_idx, embedding)
    all_embs = []
    for i, info in enumerate(infos):
        embs = info.face_embeddings or []
        for j, e in enumerate(embs):
            all_embs.append((i, j, e))

    if not all_embs:
        for info in infos:
            info._main_subject_ids = set()
        return set()

    # 简易贪心聚类：按顺序遍历，跟所有现有簇心比；最相似且 > 0.65 则归入，否则新建簇
    cluster_centers = []  # 簇心向量
    cluster_counts = []   # 每簇人脸数
    cluster_members = []  # 每个 face 属于哪个簇
    SIM_TH = 0.65

    for (i, j, e) in all_embs:
        if not cluster_centers:
            cluster_centers.append(e.copy())
            cluster_counts.append(1)
            cluster_members.append(0)
            continue
        # 计算和各簇心的余弦
        sims = [float(np.dot(e, c)) for c in cluster_centers]
        best = int(np.argmax(sims))
        if sims[best] > SIM_TH:
            # 增量更新簇心
            n_old = cluster_counts[best]
            new_center = (cluster_centers[best] * n_old + e) / (n_old + 1)
            # L2 归一保持
            norm = float(np.linalg.norm(new_center)) + 1e-8
            cluster_centers[best] = (new_center / norm).astype(np.float32)
            cluster_counts[best] += 1
            cluster_members.append(best)
        else:
            cluster_centers.append(e.copy())
            cluster_counts.append(1)
            cluster_members.append(len(cluster_centers) - 1)

    # 主角阈值
    n_faces = len(all_embs)
    main_threshold = max(3, int(n_faces * 0.20))
    main_ids = {cid for cid, cnt in enumerate(cluster_counts) if cnt >= main_threshold}

    # 把每张照片含哪些 cluster id 写到 info 上
    per_image: dict[int, set] = {}
    for (i, j, _), cid in zip(all_embs, cluster_members):
        per_image.setdefault(i, set()).add(cid)
    for i, info in enumerate(infos):
        info._main_subject_ids = per_image.get(i, set())

    if main_ids:
        logger.info(f"主角识别：发现 {len(main_ids)} 个主角脸簇（总簇数 {len(cluster_centers)}，"
                    f"总人脸 {n_faces}）。出现次数 {[cluster_counts[i] for i in main_ids]}")
    return main_ids


def build_session_from_groups(folder: str, dry_run: bool, mode: str,
                              raw_groups, infos: list[ImageInfo],
                              threshold_near: int, threshold_far: int,
                              near_seconds: int,
                              prescreen_enabled: bool = True,
                              prescreen_strength: str = "standard",
                              engine: str = "fast",
                              file_types=None,
                              prefer_preview: bool = False,
                              job_id: str = "", archive_source=None) -> SessionState:
    # 全局主角识别（pre-pass：所有照片做一次脸簇）—— expert 模式才有 face embedding
    main_subjects = (
        _identify_main_subjects(infos)
        if (prescreen_enabled and engine == "expert") else set()
    )

    groups: list[GroupState] = []
    for g in raw_groups:
        if prescreen_enabled:
            gs = _init_group_with_prescreen(list(g), prescreen_strength,
                                            main_subject_ids=main_subjects)
        else:
            gs = _init_group_without_prescreen(list(g))
        groups.append(gs)
    meta = {i.path: _meta_entry(i) for i in infos}
    companions = {
        i.path: list(getattr(i, "companions", None) or [])
        for i in infos
        if getattr(i, "companions", None)
    }
    state = SessionState(
        folder=folder, dry_run=dry_run, mode=mode, engine=engine, job_id=job_id,
        groups=groups,
        threshold_near=threshold_near, threshold_far=threshold_far,
        near_seconds=near_seconds, prescreen_enabled=prescreen_enabled,
        prescreen_strength=prescreen_strength, prescreen_reviewed=False, meta=meta,
        companions=companions,
        file_types=list(file_types or ["jpg", "hif", "raw"]),
        prefer_preview=prefer_preview,
    )
    _inherit_archive(state, archive_source or JOBS.get(job_id))
    save_state(state)
    apply_pending_groups(state)
    save_state(state)
    return state


def apply_pending_groups(state: SessionState) -> list[dict]:
    """对所有 finished 且已人工确认、未 applied 的组补做物理处理。

    A1.1：只有 review_status == "confirmed" 的组才允许归档，避免 AI 阶段
    的 pending 组或旧迁移组未经确认就被 apply。
    """
    results = []
    for g in state.groups:
        if g.finished and not g.applied and (not state.tycoon_ai or getattr(g, "review_status", "") == "confirmed"):
            results.append(apply_group(g, state.folder, state.dry_run, state.mode, state))
    return results


# ---------------- 土豪模式 v2：AI 分组/评分 session 构建 ----------------
def _score_requires_review(score: Optional[dict]) -> bool:
    """评分缺失、非法或服务失败时必须人工复核。"""
    from pic_selecter.scoring_ordinal import valid_record
    if valid_record(score):
        return False
    if not isinstance(score, dict):
        return True
    if star_rules.valid_original(score):
        return False
    if bool(score.get("review_required")) or score.get("score_status") == "needs_review":
        return True
    if score.get("verdict") == "review":
        return True
    total = score.get("total_score")
    stars = score.get("stars")
    if (isinstance(total, bool) or not isinstance(total, (int, float))
            or not math.isfinite(float(total)) or not 0 <= float(total) <= 100):
        return True
    if (isinstance(stars, bool) or not isinstance(stars, (int, float))
            or not math.isfinite(float(stars)) or not float(stars).is_integer()
            or not 0 <= int(stars) <= 4):
        return True
    return False


_RERATE_PROGRESS_KEYS = ("dimension_active", "dimension_progress", "partial_observations")


def _is_rerate_progress(score) -> bool:
    """补评运行中写入的逐维进度记录；任务停止后不能再显示为「评分中」。"""
    return isinstance(score, dict) and (bool(score.get("dimension_active")) or score.get("score_status") == "analyzing")


def _settle_interrupted_score(score: dict) -> dict:
    """CP21 R25：没有运行中任务时，把残留的进度记录收为「未得到评分」。
    逐维进度仍在断点 v42_stages 中，再次补评会复用；记录本身仍需复核，因此保留补评资格。"""
    settled = {k: v for k, v in score.items() if k not in _RERATE_PROGRESS_KEYS}
    if settled.get("score_status") == "analyzing" or "score_status" not in settled:
        settled["score_status"] = "failed"
        settled["request_failed"] = True
    return settled


def _settle_rerate_leftovers(groups, owners, paths, completed, written, originals) -> list:
    """CP21 R25：补评结束（完成、取消、出错、中断）后收尾未完成照片。
    只处理本任务最后写入、且之后没有被其他写入替换的记录（按对象身份核对），恢复为补评前的原记录；
    原记录本身就是残留进度时按中断收尾。已完成照片和后续写入一律不动。返回被收尾的路径。"""
    settled = []
    for path in paths:
        if path in completed or path not in written:
            continue
        index = owners.get(path)
        if index is None or index >= len(groups):
            continue
        group = groups[index]
        current = (group.ai_scores or {}).get(path)
        if path not in group.images or current is not written[path] or not _is_rerate_progress(current):
            continue
        original = originals.get(path)
        if original is None:
            group.ai_scores.pop(path, None)
        else:
            original = copy.deepcopy(original)
            group.ai_scores[path] = _settle_interrupted_score(original) if _is_rerate_progress(original) else original
        restored = group.ai_scores.get(path)
        stars = _clamp_rating((restored or {}).get("stars"), None)
        if restored is not None and stars is not None and not _score_requires_review(restored):
            group.ai_ratings[path] = stars
        else:
            group.ai_ratings.pop(path, None)
        settled.append(path)
    return settled


def _can_supplement(group, path, *, in_progress=False):
    """补评只填缺口；人工决定、正式分数和用尽复核预算的争议不覆盖。"""
    if group.recommendation_status == "grouping_pending":
        return False
    if (group.applied or group.move_log or group.finished or group.review_status == "confirmed"
            or group.ai_picked is False or path in group.ai_unscored_paths):
        return False
    score = (group.ai_scores or {}).get(path) or {}
    decision = group.rating_decisions.get(path) or {}
    if (decision.get("manual_stars") is not None or decision.get("accepted_evaluation_id")
            or (group.rating_writes.get(path) or {}).get("status") in {"written", "writing"}):
        return False
    from pic_selecter.scoring_ordinal import valid_record
    if valid_record(score) or star_rules.valid_original(score):
        return False  # 整体评级不需要补充题材；不能因缺少题材再次上传已评照片。
    if in_progress:
        return True
    if score.get("classification_status") == "unresolved":
        return False
    if not _score_requires_review(score):
        return not (score.get("primary") or score.get("genre") not in
                    {None, "", "未分类", "未知", "unknown", "uncertain", "题材待确认"})
    if len(score.get("rounds") or []) >= 3 and not score.get("request_failed"):
        return False
    return True


def _ai_candidate_needs_review(group: GroupState, path: Optional[str],
                               score: Optional[dict]) -> bool:
    """判断 AI 当前候选是否能安全显示为"保留"。
    
    评分失败的照片无论 winner/loser 都应标记为需复核，不能静默判负。
    """
    if (group and path in group.ai_unscored_paths
            and path not in {group.winner, group.ai_suggested_winner}):
        return False
    # 评分缺失/失败/非法 → 无论 winner/loser 都必须人工复核
    if _score_requires_review(score):
        return True
    # 不是 winner 或没有路径，其他分支已单独处理，此处只针对 winner
    if not getattr(group, "ai_picked", False) or not path or path != group.winner:
        return False
    # 多图组的 AI 候选如果没过及格线，不能静默把它落为 winner；
    # 用户需要看到待复核并可进入擂台，而不是误以为已保留。
    return len(group.images) > 1 and score.get("verdict") == "reject"


def _ai_group_accept_problem(group: GroupState) -> Optional[str]:
    """返回 AI 建议不能安全批量确认的原因；selected_only 未评分成员除外。"""
    if not getattr(group, "ai_picked", False):
        return "已转人工擂台，需完成擂台裁决"
    if group.recommendation_status == "grouping_pending":
        return "所在批次审核拒绝，分组待处理；请人工确认，不能按独照自动接受"
    if len(group.images) == 1:
        path = group.images[0]
        if _score_requires_review((group.ai_scores or {}).get(path)):
            return "独照评分失败，需人工逐张处理"
        return None
    if len(group.images) < 2 or group.recommendation_status != "recommended":
        return "AI 推荐不明确，需人工重选"
    winner = group.ai_suggested_winner
    if not winner or winner not in group.images:
        return "AI 未给出有效建议，需人工重选"
    score = (group.ai_scores or {}).get(winner)
    if _score_requires_review(score):
        return "AI 建议照片评分失败，需人工复核"
    if score.get("verdict") == "reject":
        return "AI 建议照片未通过评分，需人工重选"
    unscored = set(group.ai_unscored_paths or [])
    for path in group.images:
        if path == winner or path in unscored:
            continue
        if _score_requires_review((group.ai_scores or {}).get(path)):
            return "组内存在评分失败照片，需人工复核"
    return None


def _group_score_review_items(state: SessionState,
                              group_indexes: Optional[set[int]] = None,
                              include_finished: bool = False,
                              check_accept_problem: bool = True) -> list[dict]:
    """返回无法安全自动落定的 AI 选中项，可限定组并检查已确认组。"""
    pending = []
    for index, group in enumerate(state.groups):
        if group_indexes is not None and index not in group_indexes:
            continue
        if not getattr(group, "ai_picked", False) or (
                getattr(group, "finished", False) and not include_finished):
            continue
        path = group.winner or group.ai_suggested_winner
        if not path and len(group.images) == 1:
            # 独照评分失败时 AI 不一定会产出 suggested_winner；仍需将其
            # 本身列为人工处理项，保证复核卡片能显示明确操作入口。
            path = group.images[0]
        if not path:
            continue
        reason = _ai_group_accept_problem(group) if check_accept_problem else None
        if not reason:
            score = (group.ai_scores or {}).get(path)
            if _score_requires_review(score):
                reason = "照片评分失败，需人工复核"
        if reason:
            pending.append({
                "group_index": index,
                "path": path,
                "name": Path(path).name,
                "reason": reason,
                "is_multi": len(group.images) > 1,
            })
    return pending


class AiScoreReviewRequired(RuntimeError):
    def __init__(self, items: list[dict]):
        self.items = items
        super().__init__("存在评分失败或缺失项，需要人工复核")


def build_tycoon_ai_session(folder: str, dry_run: bool, mode: str,
                            infos: list[ImageInfo], ai_groups: list[dict],
                            threshold_near: int, threshold_far: int,
                            near_seconds: int, prescreen_strength: str,
                            llm_model: Optional[str],
                            file_types=None, prefer_preview: bool = False,
                            job_id: str = "", score_scope: str = "selected_only",
                            photo_items: Optional[list[dict]] = None) -> SessionState:
    """把 tycoon_pipeline 的 AI 分组+评分结果构建成"AI 已建议、待人工确认"的 session。

    A1.1：AI 只给出建议，不直接设 winner/losers 或 finished。多图组照片
    全部独立评分；评分失败不伪造 0 分。人工通过 /api/ai_review/confirm 或
    擂台裁决后，才由 apply_group 真正写盘。
    """
    groups: list[GroupState] = []
    for g in ai_groups:
        images = list(g.get("images", []))
        if not images:
            continue
        gs = GroupState(images=images)
        gs.ai_picked = True
        gs.ai_pick_reason = str(g.get("pick_reason") or "")
        gs.ai_suggested_winner = g.get("best")
        gs.ai_suggested_runner_up = g.get("runner_up")
        gs.recommendation_status = g.get("recommendation_status") or ""
        gs.review_status = "pending"
        gs.decision_source = ""
        gs.version = 1
        gs.ai_review_reasons = list(g.get("review_reasons") or [])
        lr = g.get("losers") or {}
        if isinstance(lr, dict):
            gs.loser_reasons = {str(p): str(w) for p, w in lr.items()}
        all_scores = g.get("scores") or {}
        gs.ai_scores = {p: sc2 for p, sc2 in all_scores.items() if p in images}
        if score_scope == "selected_only" and gs.recommendation_status not in {"unknown", "grouping_pending"}:
            targets = set(g.get("selected") or (gs.ai_suggested_winner, gs.ai_suggested_runner_up))
            gs.ai_unscored_paths = [p for p in images if p not in targets and p not in gs.ai_scores]
        gs.ai_ratings = {
            p: int(sc2["stars"])
            for p, sc2 in gs.ai_scores.items()
            if isinstance(sc2, dict)
            and isinstance(sc2.get("stars"), (int, float))
            and not isinstance(sc2.get("stars"), bool)
            and 0 <= int(sc2["stars"]) <= 5
            and not _score_requires_review(sc2)
        }
        groups.append(gs)

    meta = {i.path: _meta_entry(i) for i in infos}
    companions = {
        i.path: list(getattr(i, "companions", None) or [])
        for i in infos
        if getattr(i, "companions", None)
    }
    state = SessionState(
        folder=folder, dry_run=dry_run, mode=mode, engine="tycoon",
        job_id=job_id,
        groups=groups,
        threshold_near=threshold_near, threshold_far=threshold_far,
        near_seconds=near_seconds,
        prescreen_enabled=False, prescreen_strength=prescreen_strength,
        prescreen_reviewed=True, meta=meta, companions=companions,
        file_types=list(file_types or ["jpg", "hif", "raw"]),
        prefer_preview=prefer_preview,
        llm_model=llm_model,
        llm_provider=getattr(JOBS.get(job_id), "llm_provider", ""),
        llm_base_url=getattr(JOBS.get(job_id), "llm_base_url", ""),
        llm_pool=getattr(JOBS.get(job_id), "llm_pool", False),
        tycoon_ai=True, ai_reviewed=False,
        photo_items=list(photo_items or []),
        score_profile=getattr(JOBS.get(job_id), "score_profile", "standard"),
        raw_relax=getattr(JOBS.get(job_id), "raw_relax", True),
        genre_hint=getattr(JOBS.get(job_id), "genre_hint", ""),
        score_granularity=getattr(JOBS.get(job_id), "score_granularity", "single"),
        score_scope=score_scope,
        score_image_side=getattr(JOBS.get(job_id), "score_image_side", 512),
        pipeline_version=getattr(JOBS.get(job_id), "pipeline_version", ""),
        selection_config=copy.deepcopy(getattr(JOBS.get(job_id), "selection_config", {})),
    )
    _inherit_archive(state, JOBS.get(job_id))
    save_state(state)
    return state


def reset_group_for_manual(group: GroupState) -> None:
    """复核页点"重选/推翻"：把一个 AI 已决组重置为擂台初始态，交回人工 PK。
    A1.1：保留原始 AI 评分和建议，不清除 ai_scores / ai_ratings，以便复盘。
    """
    group.ai_picked = False
    group.winner = None
    group.left = None
    group.right = None
    group.losers = []
    group.extra_winners = []
    group.finished = False
    group.applied = False
    group.auto_rejected = []
    group.auto_reject_reasons = {}
    group.ai_pick_reason = ""
    group.loser_reasons = {}
    group.ai_suggested_winner = None
    group.ai_suggested_runner_up = None
    group.recommendation_status = ""
    group.ai_review_reasons = []
    group.review_status = "pending"
    group.decision_source = ""
    group.decided_at = ""
    group.version = 1
    group.review_resolutions = {}
    paths = list(group.images)
    if len(paths) <= 1:
        group.winner = paths[0] if paths else None
        group.left = None
        group.right = None
        group.pending = []
        group.finished = True
        group.review_status = "confirmed"
        group.decision_source = "manual_arena"
        group.decided_at = datetime.now().isoformat()
        group.version = (group.version or 0) + 1
    else:
        group.winner = None
        group.left = paths[0]
        group.right = paths[1]
        group.pending = paths[2:]


def finalize_ai_session(state: SessionState) -> list[dict]:
    """用户确认 AI 结果；A1.1 下不再自动落盘，仅同步状态标记。

    所有 AI 组必须先通过 /api/ai_review/confirm 或进入擂台，才能触发 apply。
    此函数主要用于旧流程兼容和状态同步。
    """
    for g in state.groups:
        if getattr(g, "ai_picked", False):
            # 旧 session 升级后 finished 会是 False；不再在此处批量设为 True。
            pass
    state.ai_reviewed = True
    save_state(state)
    results = apply_pending_groups(state)
    save_state(state)
    _sync_terminal_status_locked()
    return results


def _sync_terminal_status_locked() -> None:
    """人工决定和写入后同步阶段；调用方必须已持有 LOCK。"""
    job = globals().get("JOB")
    state = globals().get("SESSION")
    if job is None or state is None:
        return
    _sync_session_phase(job, state)
    save_jobs_registry(force=True)


# ---------------- 选片逻辑 ----------------

def advance(group: GroupState, loser_side: str, *, arena=False) -> None:
    if group.finished:
        return

    # 全要 / 全不要会清空两侧。如果 pending 里只剩奇数张漏到一侧，那张
    # 用户其实"还没看见"，不能像 pick-* 那样把当前 left/right 当成 user 已选
    # 直接钦定为 winner。drained_both 用来跳过这种情况下的 auto-finalize。
    drained_both = loser_side in ("both", "neither")

    if loser_side == "both":
        if group.left:
            group.losers.append(group.left)
        if group.right:
            group.losers.append(group.right)
        group.left = None
        group.right = None
    elif loser_side == "neither":
        # 全要：左右都进 extra_winners
        if group.left:
            group.extra_winners.append(group.left)
        if group.right:
            group.extra_winners.append(group.right)
        group.left = None
        group.right = None
    elif loser_side == "left":
        if group.left:
            group.losers.append(group.left)
        group.left = None
    elif loser_side == "right":
        if group.right:
            group.losers.append(group.right)
        group.right = None
    else:
        return

    if arena and loser_side == "left" and group.right:
        group.left, group.right = group.right, None
    if group.pending and group.left is None:
        group.left = group.pending.pop(0)
    if group.pending and group.right is None:
        group.right = group.pending.pop(0)

    if not group.pending:
        if group.left and not group.right:
            if drained_both:
                # 漏检：用户没看过这张，停在单张待决态等用户决定
                return
            group.winner = group.left
            group.finished = True
        elif group.right and not group.left:
            if drained_both:
                return
            group.winner = group.right
            group.finished = True
        elif not group.left and not group.right:
            group.winner = None
            group.finished = True


def kick_side(group: GroupState, side: str, *, arena=False) -> bool:
    """单独把某一侧丢入 losers。返回是否动作成功。"""
    if group.finished:
        return False
    if side == "left" and group.left:
        group.losers.append(group.left)
        group.left = None
    elif side == "right" and group.right:
        group.losers.append(group.right)
        group.right = None
    else:
        return False

    if group.pending and group.left is None:
        group.left = group.pending.pop(0)
    if group.pending and group.right is None:
        group.right = group.pending.pop(0)

    if not group.pending:
        if arena and (group.left or group.right):
            group.left, group.right = group.left or group.right, None
            return True
        if group.left and not group.right:
            group.winner = group.left
            group.finished = True
        elif group.right and not group.left:
            group.winner = group.right
            group.finished = True
        elif not group.left and not group.right:
            group.winner = None
            group.finished = True
    return True


# ---------------- apply_group ----------------

# ---------------- 打星（rate）模式 ----------------
# 星级映射（0-4 星，5 星已废除）：
#   · 土豪模式 AI 胜者/独照：按量化评分 0-100 → 0-4 星（4★≥92 / 3★≥82 / 2★≥68 / 1★≥50）
#   · 人工擂台胜者（fast/expert，或无 AI 评分兜底）：默认 4★
#   · 组内被淘汰（擂台淘汰 / AI 选最佳落选 / 初筛骨架废片）：统一 0 星
# RAW 可后期照片在评分阶段放宽曝光/白平衡/色彩，前端打「修」角标。
# 文件不移动；星级写入 XMP 元数据（JPEG/PNG 内嵌，RAW/HEIF 写 .xmp 边车），
# 伴随文件（RAW+JPG 双拍）一起打同样的星级。rating=0 写显式 0（Lightroom 视为未评）。
RATING_WINNER = 4
RATING_LOSER = 0


def _clamp_rating(r, default: Optional[int] = None) -> Optional[int]:
    """解析严格的 0-4 整数星级；AI 评分缺失时返回 None。"""
    if isinstance(r, bool):
        return default
    try:
        value = float(r)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(value) or not value.is_integer() or value < 0 or value > 4:
        return default
    return int(value)


def _apply_group_rating(group: GroupState, dry_run: bool,
                        session: Optional[SessionState] = None) -> dict:
    from pic_selecter.rater import write_rating

    moved: dict = {"winner": None, "extra_winners": [], "losers": [],
                   "failed": [], "dry_run": dry_run, "mode": "rate"}
    # AI 胜者必须有合法评分；人工独照保留不依赖 AI 评分。
    if session is not None and getattr(session, "tycoon_ai", False):
        score = (group.ai_scores or {}).get(group.winner) if group.winner else None
        if group.ai_picked and group.winner and (_score_requires_review(score)
                                or (len(group.images) > 1 and score.get("verdict") == "reject")):
            moved["failed"].append({
                "path": group.winner,
                "reason": "评分未通过安全校验，需要人工复核",
            })
            return moved
    auto_rejected = set(group.auto_rejected or [])

    def _rate_one(path: str, rating: int) -> tuple[bool, Optional[str]]:
        if dry_run:
            return True, None
        # A1.1 幂等重试：move_log 中已记录成功 → 跳过
        if any(entry.get("src") == path and entry.get("rating") == rating
               for entry in group.move_log):
            return True, None
        err, _prev = write_rating(path, rating)
        if err:
            return False, err
        group.move_log.append({
            "src": path, "dst": path, "kind": "rating",
            "rating": rating, "prev_rating": _prev,
        })
        return True, None

    def _rate_target(path: str, rating: int, key: Optional[str] = None) -> bool:
        """按指定星级打单张及伴随文件；部分成功只记文件日志，不记整项成功。"""
        rating = _clamp_rating(rating)
        if rating is None:
            moved["failed"].append({"path": path, "reason": "星级缺失，需要人工复核"})
            return False
        targets = [path] + (list(session.companions.get(path, [])) if session else [])
        success = True
        for target in targets:
            ok, error = _rate_one(target, rating)
            if not ok:
                success = False
                moved["failed"].append({"path": target, "reason": error})
        if success and key:
            moved[key].append({"from": path, "to": path, "rating": rating})
        return success

    # 胜者：AI 评分必须已有合法星级；人工擂台胜者才默认 4★。
    if group.winner:
        ai_rating = group.ai_ratings.get(group.winner)
        wr = _clamp_rating(ai_rating, None if getattr(group, "ai_picked", False) else RATING_WINNER)
        if wr is not None:
            if _rate_target(group.winner, wr):
                moved["winner"] = {"from": group.winner, "to": group.winner, "rating": wr}
        else:
            moved["failed"].append({"path": group.winner, "reason": "AI 评分星级缺失，需要人工复核"})
    for ew in (group.extra_winners or []):
        er = _clamp_rating(group.ai_ratings.get(ew), RATING_WINNER)
        if er is not None:
            _rate_target(ew, er, "extra_winners")

    # 人工确认淘汰的照片无论是否参与 AI 评分，都统一写入 0 星。
    # 未评分只影响 AI 自动接受资格，不影响人工确认后的落盘结果。
    for p in group.losers:
        _rate_target(p, RATING_LOSER, "losers")

    if not dry_run:
        # 只有所有主文件及伴随文件都成功，才把整组标记为已写入。
        group.applied = not moved["failed"]
    return moved


def _do_transfer(src: str, dst: Path, mode: str) -> tuple[bool, Optional[str]]:
    try:
        from pic_selecter.file_transfers import transfer
        transfer(src, dst, mode)
        return True, None
    except (OSError, ValueError) as e:
        return False, str(e)


@file_checks.for_state
def apply_group(group: GroupState, folder: str, dry_run: bool, mode: str,
                session: Optional[SessionState] = None) -> dict:
    owner = _group_owner(session, group)
    if owner is not session:
        previous = getattr(_THREAD_JOB, "job", None)
        _bind_thread_job(JOBS[owner.job_id])
        try:
            return apply_group(group, folder, dry_run, mode, owner)
        finally:
            session.companions = {p: cs for child in session._part_sessions.values() for p, cs in child.companions.items()}
            _bind_thread_job(previous)
    if not dry_run:
        from pic_selecter.edition import assert_no_legacy_conflict
        try:
            assert_no_legacy_conflict(folder)
        except ValueError as exc:
            return {"skipped": True, "failed": [{"path": folder, "error": str(exc)}]}
    if session is not None and session.tycoon_ai and session.pipeline_version:
        return _apply_scored_group(group, session)
    # A1.1：只有确认过的组才能真正归档。
    if group.applied:
        return {"skipped": True}
    if not group.finished:
        return {"skipped": True}
    # fast/expert 旧流程无 review_status → 已完成判定视为人工确认。
    if not getattr(session, "tycoon_ai", False) and getattr(group, "review_status", "") != "confirmed":
        if group.finished:
            group.review_status = "confirmed"
            group.decision_source = group.decision_source or "manual_arena"
            group.decided_at = group.decided_at or datetime.now().isoformat()
    if getattr(group, "review_status", "") != "confirmed":
        return {"skipped": True, "needs_confirm": True}

    if session is not None and getattr(session, "tycoon_ai", False) and group.ai_picked:
        score = (group.ai_scores or {}).get(group.winner) if group.winner else None
        if group.winner and (_score_requires_review(score)
                             or (len(group.images) > 1 and score.get("verdict") == "reject")):
            return {
                "skipped": True,
                "needs_review": True,
                "failed": [{"path": group.winner,
                            "reason": "评分未通过安全校验，需要人工复核"}],
            }

    if session is not None and file_checks.operation(session) == "filename" and not dry_run:
        from pic_selecter import rating_decisions_v2 as ratings
        try:
            for path in dict.fromkeys(p for p in [group.winner, *group.extra_winners, *group.losers] if p):
                cached = photo_cache.lookup(path, session.companions.get(path, []), file_check_mode="filename")
                decision = dict(file_check_mode="filename", weak_identity=(cached or {}).get("weak_identity"))
                ratings.verified_identities(session, path, decision)
        except (OSError, ValueError) as exc:
            return {"failed": [{"path": path, "reason": str(exc)}], "mode": mode}
    if mode == "rate":
        return _apply_group_rating(group, dry_run, session)

    # 没东西要搬（异常状态：finished 但没 winner 也没 losers），仅标 applied，
    # 不创建空 winners/ losers/。正常单图组在 build_session 时已被赋 winner=images[0]。
    has_winner = bool(group.winner) or bool(group.extra_winners)
    has_losers = bool(group.losers)
    if not has_winner and not has_losers:
        if not dry_run:
            group.applied = True
        return {"winner": None, "extra_winners": [], "losers": [], "failed": [],
                "dry_run": dry_run, "mode": mode, "noop": True}

    try:
        if session and session.archive_layout:
            _validate_session_archive(session)
        win_d = winners_dir(folder, session)
        lose_d = losers_dir(folder, session)
        if session and session.archive_layout:
            for path in [group.winner, *group.extra_winners, *group.losers]:
                if path:
                    _archive_target_dir(folder, path, lose_d if path in group.losers else win_d)
    except (OSError, ValueError, RuntimeError) as exc:
        return {"failed": [{"path": folder, "reason": str(exc)}], "mode": mode}
    moved = {"winner": None, "extra_winners": [], "losers": [], "failed": [],
             "dry_run": dry_run, "mode": mode}

    def _original_source(path):
        if session and session.archive_layout in {"selected_root_v1", "task_root_v2"}:
            entry = next((e for e in group.move_log if e.get("kind") in {"winner", "loser"} and path in {e.get("src"), e.get("dst")}), None)
            if entry:
                session.companions[entry["src"]] = list(entry.get("archive_companions", []))
                return entry["src"]
        return path

    def _record_main(src, dst, kind, companions):
        entry = next((e for e in group.move_log if e.get("src") == src and e.get("dst") == dst and e.get("kind") == kind), None)
        if entry is None:
            entry = dict(src=src, dst=dst, kind=kind)
            if file_checks.current() == "filename":
                entry["after_hash"] = file_checks.operation_identity(dst)
            group.move_log.append(entry)
        if session and session.archive_layout in {"selected_root_v1", "task_root_v2"}:
            entry["archive_companions"] = list(companions)

    def _get_comps(p: str) -> list[str]:
        comps = list(session.companions.get(p, [])) if session else []
        if session and session.archive_layout in {"selected_root_v1", "task_root_v2"}:
            comps = list(dict.fromkeys(comps + [str(sidecar_path(f)) for f in [p, *comps] if sidecar_path(f).is_file()]))
        return comps

    if group.winner:
        old = _original_source(group.winner)
        comps = _get_comps(old)
        target_dir = _archive_target_dir(folder, old, win_d)
        target_preview = _unique_target(target_dir, Path(old).name, comps)
        moved["winner"] = {"from": old, "to": str(target_preview)}
        if not dry_run:
            result = _transfer_main_with_companions(old, target_dir, mode, comps)
            if result["ok"]:
                new_main = result["main_target"]
                moved["winner"]["to"] = new_main
                _record_main(old, new_main, "winner", comps)
                _record_companion_log(group, result["companion_pairs"], "winner_companion")
                for cf in result["companion_failed"]:
                    moved["failed"].append(cf)
                if mode == "move":
                    if session is not None and old in session.meta:
                        session.meta[new_main] = session.meta[old]
                    _update_session_companions_after_move(
                        session, old, new_main, result["companion_pairs"]
                    )
                    group.winner = new_main
            else:
                moved["failed"].append({"path": old, "reason": result["main_error"]})

    new_extras = []
    for extra in group.extra_winners:
        extra = _original_source(extra)
        comps = _get_comps(extra)
        target_dir = _archive_target_dir(folder, extra, win_d)
        target_preview = _unique_target(target_dir, Path(extra).name, comps)
        moved["extra_winners"].append({"from": extra, "to": str(target_preview)})
        if not dry_run:
            result = _transfer_main_with_companions(extra, target_dir, mode, comps)
            if result["ok"]:
                new_main = result["main_target"]
                moved["extra_winners"][-1]["to"] = new_main
                _record_main(extra, new_main, "winner", comps)
                _record_companion_log(group, result["companion_pairs"], "winner_companion")
                for cf in result["companion_failed"]:
                    moved["failed"].append(cf)
                if mode == "move":
                    if session is not None and extra in session.meta:
                        session.meta[new_main] = session.meta[extra]
                    _update_session_companions_after_move(
                        session, extra, new_main, result["companion_pairs"]
                    )
                    new_extras.append(new_main)
                else:
                    new_extras.append(extra)
            else:
                moved["failed"].append({"path": extra, "reason": result["main_error"]})
                new_extras.append(extra)
        else:
            new_extras.append(extra)
    group.extra_winners = new_extras

    new_losers = []
    for loser in group.losers:
        loser = _original_source(loser)
        comps = _get_comps(loser)
        target_dir = _archive_target_dir(folder, loser, lose_d)
        target_preview = _unique_target(target_dir, Path(loser).name, comps)
        moved["losers"].append({"from": loser, "to": str(target_preview)})
        if not dry_run:
            result = _transfer_main_with_companions(loser, target_dir, mode, comps)
            if result["ok"]:
                new_main = result["main_target"]
                moved["losers"][-1]["to"] = new_main
                _record_main(loser, new_main, "loser", comps)
                _record_companion_log(group, result["companion_pairs"], "loser_companion")
                for cf in result["companion_failed"]:
                    moved["failed"].append(cf)
                if mode == "move":
                    if session is not None and loser in session.meta:
                        session.meta[new_main] = session.meta[loser]
                    _update_session_companions_after_move(
                        session, loser, new_main, result["companion_pairs"]
                    )
                    new_losers.append(new_main)
                else:
                    new_losers.append(loser)
            else:
                moved["failed"].append({"path": loser, "reason": result["main_error"]})
                new_losers.append(loser)
        else:
            new_losers.append(loser)
    group.losers = new_losers

    # A1.1：只有全部成功才 applied；任何失败都不标记 applied，支持重试。
    if not dry_run and not moved["failed"]:
        group.applied = True
    return moved


@file_checks.for_state
def _finish_copied_rating(group, session, path, decision, main_entry):
    """复制后的写星可重试；只更新本张副本的撤销校验，保留其他文件的保护。"""
    from pic_selecter import rating_decisions_v2 as ratings
    if main_entry.get("rating_status") == "writing":
        return [{"path":path, "reason":"副本写星曾被中断，请先撤销本次归档后重试"}]
    sources = {path, *session.companions.get(path, [])}
    sources.update(str(sidecar_path(source)) for source in list(sources))
    entries = [e for e in group.move_log if e.get("src") in sources and e.get("kind") in {"score", "score_companion"}]
    for entry in entries:
        if not ratings.archive_identity_matches(entry, session.mode):
            return [{"path":entry["dst"], "reason":"归档副本已被修改，已保留文件和撤销记录"}]
    if main_entry.get("rating_status") == "written":
        return []
    main_entry["rating_status"] = "writing"
    save_state(session)
    errors = []
    for entry in list(entries):
        source, dest = entry["src"], entry["dst"]
        if companion_suffix(source).lower() == ".xmp":
            continue
        original = decision.get("original_ratings", {}).get(source, decision.get("original_stars") if source == path else None)
        if decision.get("preserve_original"):
            continue
        try:
            def prepared(target, temporary, data):
                receipt = next((e for e in group.move_log if e.get("dst") == str(target)), None)
                if receipt is None:
                    receipt = dict(src=str(sidecar_path(source)), dst=str(target), kind="score_companion",
                                   generated=not sidecar_path(source).exists(),
                                   operation_id=main_entry.get("operation_id"), operation_at=main_entry.get("operation_at", ""))
                    group.move_log.append(receipt)
                receipt["pending_after_hash"] = (file_checks.operation_stat_identity(target, temporary.stat())
                    if file_checks.current() == "filename" else hashlib.sha256(data).hexdigest())
                receipt["pending_target_identity"] = [temporary.stat().st_dev, temporary.stat().st_ino]
                save_state(session)
            with ratings.metadata_receipt(prepared):
                error, _ = ratings.write_rating(dest, decision["effective_stars"])
            if error:
                raise OSError(error)
            if ratings.read_rating(dest) != decision["effective_stars"]:
                raise OSError("副本写入后读回星级不一致")
        except (OSError, ValueError) as exc:
            errors.append({"path":dest, "reason":str(exc)})
        finally:
            entry["after_hash"] = ratings.operation_identity(dest)
            if Path(dest).is_file():
                entry["target_identity"] = [Path(dest).stat().st_dev, Path(dest).stat().st_ino]
            entry.pop("pending_target_identity", None)
            entry.pop("pending_after_hash", None)
            sidecar = str(sidecar_path(dest))
            if Path(sidecar).is_file():
                companion = next((e for e in group.move_log if e.get("dst") == sidecar), None)
                if companion is None:
                    _record_companion_log(group, [(str(sidecar_path(source)), sidecar)], "score_companion")
                    group.move_log[-1]["generated"] = not sidecar_path(source).exists()
                else:
                    companion["after_hash"] = ratings.operation_identity(sidecar)
                    companion["target_identity"] = [Path(sidecar).stat().st_dev, Path(sidecar).stat().st_ino]
                    companion.pop("pending_target_identity", None)
                    companion.pop("pending_after_hash", None)
    main_entry["rating_status"] = "failed" if errors else "written"
    save_state(session)
    return errors


@acceptance_resolution(validate_on_exit=False)
@file_checks.for_state
@file_transfers.for_state
def _apply_scored_group(group, session, progress=None):
    owner = _group_owner(session, group)
    if owner is not session:
        try:
            owned_group = next((item for item in owner.groups if item.id == group.id), group)
            return _apply_scored_group(owned_group, owner, progress)
        finally:
            for name in ("companions", "meta", "operation_identities"):
                setattr(session, name, {p: value for child in session._part_sessions.values()
                                        for p, value in getattr(child, name).items()})
    from pic_selecter import rating_decisions_v2 as ratings
    action = (request.get_json(silent=True) or {}) if has_request_context() else {}
    action_id = action.get("operation_id") or getattr(session, "_archive_operation_id", None) or uuid.uuid4().hex
    session._rating_operation_id = action_id
    action_at = ratings.stamp()
    if session.mode == "rate":
        versions = {ratings.photo_id(p):d["version"] for p,d in group.rating_decisions.items() if "version" in d}
        result = ratings.write(session, save_state, versions)
        return {**result, "failed":result["failed"], "mode":"rate"}
    result = dict(winner=None, extra_winners=[], losers=[], archived=[], skipped_paths=[], failed=[], mode=session.mode, dry_run=session.dry_run)
    levels = session.selection_config.get("archive_layout") == "levels_0123"
    try:
        if session.archive_layout:
            _validate_session_archive(session)
        if levels and not session.dry_run:
            for level in (range(6) if session.selection_config.get("star_mapping") == star_rules.MAIN_ALT
                          else (0, 1, 2, 3, 5) if session.selection_config.get("rating_policy") == star_rules.ORIGINAL_5 else range(4)):
                _score_archive_dir(session, level).mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError, RuntimeError) as exc:
        result["failed"].append({"path": session.archive_root, "reason": str(exc)})
        return result
    uncommitted = getattr(session, "_archive_uncommitted", set())
    if progress:
        session._archive_uncommitted = uncommitted
    for path in group.images:
        if progress and progress(path, "processing") is False:
            result["cancelled"] = True
            break
        committed = False
        failures_before = len(result["failed"])
        already_complete = False
        try:
            if any(e.get("undo_status") for e in group.move_log):
                result["failed"].append({"path": path, "reason": "存在尚未完成的撤销，请先继续撤销"})
                continue
            score = group.ai_scores.get(path)
            decision = group.rating_decisions.get(path, {})
            if not ratings.valid_decision(decision, score):
                result["skipped_paths"].append(path)
                continue
            # Cached pairing proofs are reused only while their file identities still match.
            photo_cache.lookup(path, session.companions.get(path, []), file_check_mode=session.file_check_mode)
            try:
                ratings.verified_photo_id(group, path)
            except ValueError as exc:
                result["failed"].append({"path": path, "reason": str(exc)})
                continue
            level = ratings.archive_level(group, path) if levels else None
            if levels and level is None:
                result["skipped_paths"].append(path)
                continue
            try:
                target = _archive_target_dir(session.folder, path, _score_archive_dir(session, level, decision["effective_stars"]))
            except (OSError, ValueError, RuntimeError) as exc:
                result["failed"].append({"path": path, "reason": str(exc)})
                continue
            previous = next((e for e in group.move_log if e.get("src") == path and e.get("kind") == "score"), None)
            already_complete = bool(previous is not None and not previous.get("companion_failed")
                                    and not previous.get("verification_error")
                                    and path not in uncommitted
                                    and (not levels or session.mode != "copy" or previous.get("rating_status") == "written"))
            if previous is None and not session.dry_run:
                from pic_selecter import file_transfers
                parent = target
                recovered = file_transfers.committed_target(path, parent, session.mode)
                if recovered:
                    ok, error = _do_transfer(path, recovered, session.mode)
                    if not ok:
                        result["failed"].append({"path": path, "reason": error})
                        continue
                    companions = list(session.companions.get(path, []))
                    for original in [path, *companions]:
                        sidecar = str(sidecar_path(original))
                        if Path(sidecar).is_file() or file_transfers.committed_target(sidecar, recovered.parent, session.mode):
                            companions.append(sidecar)
                    previous = dict(src=path, dst=str(recovered), kind="score", after_hash=ratings.operation_identity(recovered),
                                    target_identity=[recovered.stat().st_dev, recovered.stat().st_ino],
                                    operation_id=action_id, operation_at=action_at,
                                    companion_failed=[dict(path=p) for p in dict.fromkeys(companions)])
                    group.move_log.append(previous)
                    save_state(session)
            if previous:
                if not Path(previous["dst"]).is_file():
                    result["failed"].append({"path":path,"reason":"已归档文件无法访问，请连接磁盘或检查目标目录"})
                    continue
                if not ratings.archive_identity_matches(previous, session.mode):
                    result["failed"].append({"path":previous["dst"],"reason":"归档文件已被修改，已保留文件和撤销记录"})
                    continue
                failed=[]
                resume_changed = False
                for failure in previous.get("companion_failed", []):
                    source=failure["path"]
                    target=Path(previous["dst"]).with_suffix(companion_suffix(source))
                    before_source, before_target = Path(source).is_file(), target.is_file()
                    ok,error=_do_transfer(source,target,session.mode)
                    if ok:
                        resume_changed = resume_changed or not before_target or session.mode == "move" and before_source
                        _record_companion_log(group,[(source,str(target))],"score_companion")
                        if session.mode == "move":
                            session.companions.setdefault(previous["dst"], []).append(str(target))
                    else:
                        failed.append({"path":source,"reason":error})
                previous["companion_failed"]=failed
                if session.mode == "move":
                    session.meta[previous["dst"]] = session.meta.get(path, session.meta.get(previous["dst"], {}))
                    pairs = [(e["src"], e["dst"]) for e in group.move_log
                             if e.get("kind") == "score_companion" and
                             Path(e["dst"]).name == Path(previous["dst"]).stem + companion_suffix(e["dst"])]
                    _update_session_companions_after_move(session, path, previous["dst"], pairs)
                if levels and session.mode == "copy" and not failed:
                    before_hashes = [(e["dst"], e.get("after_hash")) for e in group.move_log]
                    failed.extend(_finish_copied_rating(group, session, path, decision, previous))
                    resume_changed = resume_changed or before_hashes != [(e["dst"], e.get("after_hash")) for e in group.move_log]
                if resume_changed:
                    previous.update(operation_id=action_id, operation_at=ratings.stamp())
                    for entry in group.move_log:
                        if (entry.get("kind") == "score_companion" and Path(entry["dst"]).parent == Path(previous["dst"]).parent
                                and Path(entry["dst"]).name.startswith(Path(previous["dst"]).stem + ".")):
                            entry.update(operation_id=action_id, operation_at=previous["operation_at"])
                if not failed:
                    previous.pop("verification_error", None)
                    result["archived"].append({"from":path,"to":previous["dst"],"already_applied":True})
                result["failed"].extend(failed)
                save_state(session)
                committed = not failed
                continue
            if levels and session.mode == "move" and not session.dry_run:
                pid = ratings.photo_id(path)
                writing = ratings.write(session, save_state, {pid: decision["version"]})
                errors = [f for f in writing["blocked"] if f["photo_id"] == pid]
                errors.extend(f for f in writing["failed"] if f["photo_id"] == pid and f["code"] == "write_failed")
                if errors:
                    result["failed"].extend(errors)
                    continue
            companions = list(session.companions.get(path, []))
            # 写星后新生成的边车不在扫描清单里，归档时一并带走。
            companions = list(dict.fromkeys(companions + [
                str(sidecar_path(p)) for p in [path, *companions]
                if sidecar_path(p).is_file()
            ]))
            if session.dry_run:
                result["archived"].append({"from":path,"to":str(_unique_target(target,Path(path).name,companions))})
                continue
            if not Path(session.folder).is_dir():
                result["failed"].append({"path":path,"reason":"原照片磁盘离线，请连接磁盘后归档"})
                continue
            overrides = {}
            written = group.rating_writes.get(path, {})
            if written.get("status") == "written" and written.get("version") == decision.get("version"):
                changed = written.get("rating_fields", []) if written.get("undo_kind") == "rating_fields_v1" else written.get("backups", [])
                overrides.update({b["path"]: b["after_hash"] for b in changed if "after_hash" in b})
            try:
                ratings.verified_identities(session, path, decision, overrides)
            except (OSError, ValueError) as exc:
                result["failed"].append({"path":path,"reason":str(exc)})
                continue
            moved = _transfer_main_with_companions(path,target,session.mode,companions)
            if not moved["ok"]:
                result["failed"].append({"path":path,"reason":moved["main_error"]})
                continue
            group.move_log.append(dict(src=path,dst=moved["main_target"],kind="score",evaluation_id=(score or {}).get("evaluation_id"),
                                       target_identity=[Path(moved["main_target"]).stat().st_dev, Path(moved["main_target"]).stat().st_ino],
                                       operation_id=action_id, operation_at=action_at,
                                       companion_failed=moved["companion_failed"], after_hash=ratings.operation_identity(moved["main_target"])))
            _record_companion_log(group,moved["companion_pairs"],"score_companion")
            copy_errors = []
            if levels and session.mode == "copy":
                main_entry = next(e for e in group.move_log if e.get("src") == path and e.get("kind") == "score")
                main_entry["rating_status"] = "pending"
                save_state(session)
                if not moved["companion_failed"]:
                    copy_errors = _finish_copied_rating(group, session, path, decision, main_entry)
                    result["failed"].extend(copy_errors)
            if session.mode == "move":
                session.meta[moved["main_target"]] = session.meta.get(path,{})
                _update_session_companions_after_move(session,path,moved["main_target"],moved["companion_pairs"])
            if not copy_errors and not moved["companion_failed"]:
                result["archived"].append({"from":path,"to":moved["main_target"]})
            result["failed"].extend(moved["companion_failed"])
            save_state(session)
            committed = not copy_errors and not moved["companion_failed"]
        except (OSError, ValueError) as exc:
            if (file_checks.operation(session) != "filename"
                    or isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, errno.EDQUOT, errno.ENODEV}
                    or not Path(session.folder).is_dir() or not Path(session.archive_root).is_dir()):
                raise
            result["failed"].append({"path": path, "reason": str(exc)})
        finally:
            if progress:
                if committed:
                    uncommitted.discard(path)
                    outcome = "skipped" if already_complete else "completed"
                elif len(result["failed"]) > failures_before or sys.exc_info()[0] is not None:
                    # A live receipt may exist in memory even though its last save failed.
                    uncommitted.add(path)
                    outcome = "failed"
                else:
                    outcome = "skipped"
                progress(path, outcome)
    if not session.dry_run:
        eligible = [p for p in group.images if ratings.valid_decision(group.rating_decisions.get(p, {}), group.ai_scores.get(p))
                    and (not levels or ratings.archive_level(group, p) is not None)]
        group.applied = bool(eligible) and not result["failed"] and all(
            ratings.archive_status(session, group, p) == "completed" for p in eligible)
    return result


def _archive_target_dir(folder: str, src: str, archive_root: Path) -> Path:
    """保留输入根目录下的相对父目录；根目录外的旧路径沿用平铺行为。"""
    try:
        relative = Path(os.path.abspath(src)).relative_to(os.path.abspath(folder))
    except ValueError:
        return archive_root
    target = archive_root / relative.parent
    if not target.resolve().is_relative_to(archive_root.resolve()):
        raise ValueError("归档子目录链接指向目标目录以外，请检查目标目录")
    return target


def _unique_target(folder: Path, name: str, companions: Optional[list[str]] = None) -> Path:
    target = folder / name
    stem, suffix = target.stem, target.suffix
    i = 0
    while True:
        candidate = target if i == 0 else folder / f"{stem}_{i}{suffix}"
        targets = [candidate] + [
            folder / (candidate.stem + companion_suffix(comp)) for comp in (companions or [])
        ]
        if all(not p.exists() and not p.is_symlink() for p in targets):
            return candidate
        i += 1


def _transfer_main_with_companions(
    src_main: str,
    target_dir: Path,
    mode: str,
    companions: list[str],
) -> dict:
    """搬主文件 + 同 stem 搬伴随文件到 target_dir。

    伴随文件统一沿用主文件最终 stem（_unique_target 之后的）来命名，
    保证 winner.CR2 和 winner.JPG 始终成对、且后缀不变。

    返回 dict 包含：
      ok: bool                 主文件是否搬成功
      main_target: str|None    主文件最终位置
      main_error: str|None     主文件失败原因
      companion_pairs: list    [(src, dst), ...]，成功搬的 companions
      companion_failed: list   [{"path", "reason"}, ...]
    """
    from pic_selecter.file_transfers import resume_target
    target = resume_target(src_main, target_dir, mode) or _unique_target(target_dir, Path(src_main).name, companions)
    ok, err = _do_transfer(src_main, target, mode)
    if not ok:
        return {
            "ok": False, "main_target": None, "main_error": err,
            "companion_pairs": [], "companion_failed": [],
        }
    final_stem = Path(target).stem
    pairs: list[tuple[str, str]] = []
    failed: list[dict] = []
    tasks = [(comp, target_dir / (final_stem + companion_suffix(comp))) for comp in companions]
    keys = [file_checks.normalized(path).casefold() for task in tasks for path in task]
    main_keys = {file_checks.normalized(path).casefold() for path in (src_main, target)}
    independent = len(keys) == len(set(keys)) and not main_keys.intersection(keys)

    def record(task, result):
        comp, comp_target = task
        ok_c, err_c = result
        if ok_c:
            pairs.append((comp, str(comp_target)))
        else:
            failed.append({"path": comp, "reason": err_c})

    if len(tasks) < 2 or not independent or file_transfers.MAX_TRANSFERS < 2:
        for task in tasks:
            record(task, _do_transfer(*task, mode))
    else:
        from concurrent.futures import ThreadPoolExecutor
        from contextvars import copy_context
        # A photo remains the cancellation boundary; each submitted file finishes
        # its durable receipt before results/state are collected on this thread.
        with ThreadPoolExecutor(max_workers=file_transfers.MAX_TRANSFERS) as pool:
            for offset in range(0, len(tasks), file_transfers.MAX_TRANSFERS):
                batch = tasks[offset:offset + file_transfers.MAX_TRANSFERS]
                futures = [pool.submit(copy_context().run, _do_transfer, *task, mode) for task in batch]
                try:
                    for task, future in zip(batch, futures):
                        record(task, future.result())
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise
    return {
        "ok": True, "main_target": str(target), "main_error": None,
        "companion_pairs": pairs, "companion_failed": failed,
    }


def _record_companion_log(group: "GroupState", pairs: list[tuple[str, str]], kind: str) -> None:
    for src, dst in pairs:
        entry = {"src": src, "dst": dst, "kind": kind}
        primary = next((e for e in group.move_log if e.get("kind") == "score"
                        and Path(e["dst"]).parent == Path(dst).parent
                        and Path(dst).name.startswith(Path(e["dst"]).stem + ".")), None)
        if primary and primary.get("operation_id"):
            entry.update(operation_id=primary["operation_id"], operation_at=primary.get("operation_at", ""))
        if kind == "score_companion" or file_checks.current() == "filename":
            from pic_selecter.rating_decisions_v2 import operation_identity
            entry["after_hash"] = operation_identity(dst)
            entry["target_identity"] = [Path(dst).stat().st_dev, Path(dst).stat().st_ino]
        if entry not in group.move_log:
            group.move_log.append(entry)


def _update_session_companions_after_move(
    session: Optional["SessionState"], old_primary: str,
    new_primary: str, new_comp_pairs: list[tuple[str, str]],
) -> None:
    """move 模式下 primary 路径变了，把 session.companions 的映射同步过来。"""
    if session is None:
        return
    if old_primary in session.companions:
        session.companions.pop(old_primary)
    if new_comp_pairs:
        session.companions[new_primary] = [dst for _, dst in new_comp_pairs]


@file_checks.for_state
def reopen_group(group: GroupState, folder: str, mode: str,
                 session: SessionState) -> dict:
    """物理倒带 + 状态重置：按 move_log 把归档文件还原回原目录，
    然后清空决策状态让用户重新挑这组。

    - copy 模式：winners/losers 是副本 → 删掉副本即可，原图本来就在原目录。
    - move 模式：搬回记录的 src，名字冲突时在原父目录加 _1 _2 后缀。
    - move_log 缺失或文件已不在目标位置：跳过该项，记入 failed 但不阻断整个流程。
    """
    if group.move_log and not session.dry_run:
        from pic_selecter.edition import assert_no_legacy_conflict
        try:
            assert_no_legacy_conflict(folder)
        except ValueError as exc:
            return {"failed": [{"path": folder, "error": str(exc)}]}
    failed: list[dict] = []
    root = Path(folder)
    # 记录：本次反悔涉及的 (old_dst_primary -> restored_src_primary) 映射，
    # 用于把 session.companions 的 key 从 winners/ 路径换回原 src 路径。
    primary_restorations: dict[str, str] = {}
    # companion 也类似：(old_dst -> restored_src)，最后统一回写 session.companions
    companion_restorations: dict[str, str] = {}
    image_restorations: dict[str, str] = {}
    companion_targets: dict[str, Path] = {}
    restored_entries = set()

    if mode == "rate" and session.pipeline_version and session.tycoon_ai:
        from pic_selecter import rating_decisions_v2 as ratings
        result=ratings.undo(session,save_state,[ratings.photo_id(p) for p in group.images])
        failed.extend(result["failed"])
        if failed:
            return {"failed":failed}
    elif mode == "rate":
        # 打星模式撤销：把每张图的星级恢复到打星前（prev_rating），
        # 文件本来就没动过，不需要搬运还原。
        from pic_selecter.rater import restore_rating
        if group.applied and group.move_log:
            for entry in group.move_log:
                f = entry.get("src") or entry.get("dst") or ""
                if not f:
                    continue
                err = restore_rating(f, entry.get("prev_rating"))
                if err:
                    failed.append({"path": f, "reason": err})
    elif (group.applied or session.pipeline_version and session.tycoon_ai) and group.move_log:
        for index, entry in enumerate(group.move_log):
            src = entry.get("src", "")
            dst = entry.get("dst", "")
            kind = entry.get("kind", "")
            is_companion = kind.endswith("_companion")
            dst_p = Path(dst)
            src_p = Path(src) if src else root / dst_p.name
            following_companions = []
            if mode == "move":
                if not is_companion:
                    following_companions = [following for following in group.move_log
                        if following.get("kind", "").endswith("_companion")
                        and Path(following["src"]).parent == Path(src).parent
                        and Path(following["src"]).name == Path(src).stem + companion_suffix(following["src"])
                        and Path(following["dst"]) == dst_p.with_name(dst_p.stem + companion_suffix(following["dst"]))]
                if dst in companion_targets:
                    src_p = companion_targets[dst]
                else:
                    src_p = _unique_target(
                        src_p.parent, src_p.name,
                        [item["src"] for item in following_companions if item.get("src")],
                    )
            # A late conflict at the chosen restore path is still rejected by
            # exclusive publication; hold identity checks through the mutation.
            with file_transfers.operation_lock(dst_p, Path(src) if src else src_p, src_p):
                if not dst_p.exists():
                    entry["verification_error"] = "归档目标不存在，请核对文件位置"
                    failed.append({"path": dst, "reason": "目标不存在（可能已被手动删除/移动）"})
                    continue
                if (kind in {"score", "score_companion"} and entry.get("after_hash")) or file_checks.current() == "filename":
                    from pic_selecter.rating_decisions_v2 import archive_identity_matches
                    if not archive_identity_matches(entry, mode):
                        entry["verification_error"] = "归档文件已修改，已保留文件"
                        failed.append({"path":dst,"reason":"归档后文件已修改，保留文件和撤销记录"})
                        continue
                if mode == "copy":
                    try:
                        dst_p.unlink()
                    except OSError as e:
                        failed.append({"path": dst, "reason": str(e)})
                    else:
                        restored_entries.add(index)
                else:
                    for item in following_companions:
                        companion_src = Path(item.get("src") or item["dst"])
                        companion_targets[item["dst"]] = src_p.with_suffix(companion_suffix(companion_src))
                    ok, error = _do_transfer(dst, src_p, "move")
                    if ok:
                        restored_entries.add(index)
                        if dst in session.meta:
                            session.meta[str(src_p)] = session.meta.pop(dst)
                        if is_companion:
                            companion_restorations[dst] = str(src_p)
                        else:
                            primary_restorations[dst] = str(src_p)
                            if src:
                                image_restorations[src] = str(src_p)
                    else:
                        failed.append({"path": dst, "reason": error})

    # move 模式下：把 session.companions 的 key 从 winners/losers 路径换回原 primary 路径，
    # 同时把 value 里的 companion 路径也换回 restored 位置。
    if mode == "move" and primary_restorations:
        for old_primary, new_primary in primary_restorations.items():
            if old_primary in session.companions:
                old_comps = session.companions.pop(old_primary)
                # 用 companion_restorations 反查每个 companion 的还原后位置
                new_comps = [companion_restorations.get(c, c) for c in old_comps]
                session.companions[new_primary] = new_comps

    if failed and session.pipeline_version and session.tycoon_ai and mode != "rate":
        group.applied = False
        group.move_log = [entry for index, entry in enumerate(group.move_log) if index not in restored_entries]
        group.images = [image_restorations.get(path, path) for path in group.images]
        save_state(session)
        return {"failed":failed}

    # 状态重置：回到"刚分组完，还没动手挑"的样子
    group.images = [image_restorations.get(path, path) for path in group.images]
    group.move_log = []
    group.winner = None
    group.extra_winners = []
    group.losers = []
    if len(group.images) == 1:
        # 单图组反悔：放进擂台单边，让用户决定保留还是丢
        group.left = group.images[0]
        group.right = None
        group.pending = []
    else:
        group.left = group.images[0] if group.images else None
        group.right = group.images[1] if len(group.images) > 1 else None
        group.pending = list(group.images[2:])
    group.finished = False
    group.applied = False
    if session.pipeline_version and session.tycoon_ai:
        # 重选使旧的接受决定失效；原星级快照与保护选项仍保留。
        for decision in group.rating_decisions.values():
            for key in ("accepted_evaluation_id", "manual_stars", "effective_stars"):
                decision.pop(key, None)
        group.review_status = "pending"
        group.ai_picked = False
        session.ai_reviewed = False
    return {"failed": failed}


# ---------------- 图片读取 / 缩略图缓存 ----------------

def _safe_open_image(path: Path) -> Optional[Image.Image]:
    """统一预览、RAW和扩展格式读取。"""
    try:
        from pic_selecter.image_io import open_image
        return open_image(path)
    except Exception:
        return None


def _thumb_cache_key(rel: str, mtime: float, size: int, max_side: int) -> str:
    s = f"{rel}|{int(mtime * 1000)}|{size}|{max_side}".encode("utf-8")
    return hashlib.sha1(s).hexdigest()


def _thumb_file_for(folder: str, path: str, max_side: int = 512) -> Path:
    p = Path(path)
    try:
        st = photo_cache.stat(str(p))
        key = _thumb_cache_key(str(p), st.st_mtime, st.st_size, max_side)
    except OSError:
        key = hashlib.sha1(str(p).encode("utf-8")).hexdigest()
    prefix = "filename_" if file_checks.mode() == "filename" else ""
    return thumbs_dir(folder) / f"{prefix}{key}_{max_side}.jpg"


def _prepare_photo_items(folder: str, infos: list[ImageInfo], job: JobState,
                         max_side: int = 512) -> list[dict]:
    job.cache_active = True
    try:
        return _prepare_photo_items_impl(folder, infos, job, max_side)
    finally:
        job.cache_active = False
        job.cache_current = ""


def _prepare_photo_items_impl(folder: str, infos: list[ImageInfo], job: JobState,
                         max_side: int = 512) -> list[dict]:
    """预热缩略图；大批量任务自动降尺寸，并在每张之间响应取消。"""
    if len(infos) >= 2000:
        max_side = min(max_side, 256)
    elif len(infos) >= 800:
        max_side = min(max_side, 384)
    items = [{"index": i, "path": str(info.path), "name": Path(info.path).name,
              "thumb": None, "thumb_ready": False, "thumb_error": "",
              "metadata": dict(getattr(info, "exif_summary", None) or {})}
             for i, info in enumerate(infos)]
    # 发布固定顺序的清单；后续只更新对应照片，不让界面随结果到达重排。
    job.photo_items = items
    thumb_root = thumbs_dir(folder)
    thumb_root.mkdir(parents=True, exist_ok=True)
    job.thumb_total = len(infos)
    job.thumb_done = 0
    job.thumb_failed = 0
    job.pending_sources = []
    for index, info in enumerate(infos):
        if _cancel_check():
            break
        path = str(info.path)
        item = items[index]
        job.cache_current = path
        target = _thumb_file_for(folder, path, max_side)
        try:
            if job.engine == "tycoon" or job.pipeline_version:
                if job.file_check_mode == "filename":
                    baseline = next((r for r in job.input_manifest or [] if r["path"] == path), {})
                    if baseline.get("weak_identity") != file_checks.weak_identity(path, info.companions):
                        raise ValueError("照片在准备后发生变化，请新建任务")
                image_io.with_cancellation(_cancel_check, lambda: photo_cache.ensure(path, getattr(info, "companions", []), folder=folder, info=asdict(info), file_check_mode=job.file_check_mode))
            if not target.exists():
                img = photo_cache.image(path) or _safe_open_image(Path(path))
                if img is None:
                    raise ValueError("无法读取照片")
                try:
                    img = ImageOps.exif_transpose(img)
                    if img.mode in ("RGBA", "P", "LA"):
                        img = img.convert("RGB")
                    img.thumbnail((max_side, max_side), Image.LANCZOS)
                    img.save(target, "JPEG", quality=84, optimize=True)
                finally:
                    img.close()
            item["thumb"] = str(target)
            item["thumb_url"] = _img_url(path, max_side)
            item["thumb_ready"] = True
            job.thumb_done += 1
        except Exception as exc:
            item["thumb_error"] = str(exc)
            job.thumb_failed += 1
            logger.warning("缩略图预生成失败 %s: %s", path, exc)
            if (job.engine == "tycoon" or job.pipeline_version) and not photo_cache.lookup(path):
                if Path(folder).is_dir():
                    raise OSError(f"无法保存分析缓存：{Path(path).name}。请检查空间和原照片：{exc}") from exc
                job.pending_sources.append(path)
        job.label = f"{'缓存分析照片' if job.engine == 'tycoon' else '生成缩略图'} {job.thumb_done + job.thumb_failed}/{job.thumb_total}"
    job.photo_items = items
    return items


# ---------------- Flask ----------------

app = Flask(__name__, static_folder="static", static_url_path="/static")
_CACHE_LOCK = threading.RLock()
_CACHE_CLEANING = False
_CACHE_MUTATIONS = 0
_CACHE_PROJECT_ROOT = Path(__file__).parent
_DATA_SWITCH_TOKEN = ""
_DATA_SWITCH_UNTIL = 0.0


@app.before_request
def _cache_mutation_guard():
    global _CACHE_MUTATIONS
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        with _CACHE_LOCK:
            if _DATA_SWITCH_TOKEN and time.monotonic() < _DATA_SWITCH_UNTIL and request.path not in {
                    "/api/data_directory/prepare", "/api/data_directory/release"}:
                return jsonify(error="正在切换数据目录，请稍后操作"), 409
            if _CACHE_CLEANING:
                return jsonify({"error": "正在清理缓存，请稍后操作"}), 409
            _CACHE_MUTATIONS += 1
            g.cache_mutation = True


@app.before_request
def _task_mutation_guard():
    result = _bind_request_task()
    state = _task_view("SESSION", globals().get("SESSION"))
    job = _task_view("JOB", globals().get("JOB"))
    operations = request.path.startswith(("/api/ai_review/ratings/", "/api/ai_review/archive/", "/api/ai_review/operation/", "/api/ai_review/apply")) or request.path in {"/api/reopen_group", "/api/choose", "/api/undo"}
    policy = file_checks.operation(state or job) if operations and (state or job) else file_checks.saved(state or job) if state or job else "content"
    g.file_check_token = file_checks.bind(policy)
    return result


@app.teardown_request
def _cache_mutation_finished(error):
    global _CACHE_MUTATIONS
    token = g.pop("file_check_token", None)
    if token is not None:
        file_checks._MODE.reset(token)
    if g.pop("cache_mutation", False):
        with _CACHE_LOCK:
            _CACHE_MUTATIONS -= 1

@app.route("/api/version")
def api_version():
    return jsonify({"product": "拾光2.3", "version": VERSION, "build": BUILD_NUMBER, "data_root": str(DATA), "scheduler_version": 4})
SESSION: Optional[SessionState] = None
JOB: Optional[JobState] = None
# ---- 多任务：JOBS 全量字典 + 当前激活任务 ----
# 每个任务一个 JobState（后台线程跑）与 SessionState（跑完后的擂台状态）。
# 全局 SESSION / JOB 始终指向「当前激活任务」（ACTIVE_JOB），
# 现有 API 读全局变量即作用于激活任务；切换任务由 /api/activate 完成。
JOBS: dict[str, JobState] = {}
SESSIONS: dict[str, SessionState] = {}
ACTIVE_JOB: Optional[str] = None
_THREAD_JOB = threading.local()
LOCK = threading.Lock()
# Phase 4 预览阶段保留的 infos（任务完成后可重新分组而不重哈希）
LAST_INFOS: Optional[list[ImageInfo]] = None
# AI 复核页按任务取回原扫描对象，避免切换任务后误用全局 LAST_INFOS。
INFOS_BY_JOB: dict[str, list[ImageInfo]] = {}
_MERGE_CHECKS = {}
task_statistics.install(app, JOBS, SESSIONS, "2.3")
from pic_selecter import ui_preferences
ui_preferences.install(app, lambda: DATA, lambda path, value: _atomic_json_write(path, value))


@app.get("/api/performance")
def api_performance():
    """Read-only process counters; never scan photos or saved task histories."""
    from pic_selecter import image_work
    response = jsonify(scope="process", images=image_work.snapshot(),
                       transfers=file_transfers.metrics_snapshot())
    response.headers["Cache-Control"] = "no-store"
    return response


def _session_memory_path(folder, job_id):
    name = hashlib.sha256(job_id.encode()).hexdigest()
    return _work_dir_for(source_relocation.logical(folder)) / "sessions" / (name + ".json")


def _memory_json(value):
    import numpy as np
    if isinstance(value, np.ndarray):
        return {"__array__": value.tolist(), "dtype": str(value.dtype)}
    if isinstance(value, np.generic):
        return value.item()
    if hasattr(value, "__dataclass_fields__"):
        return {name: getattr(value, name) for name in value.__dataclass_fields__}
    raise TypeError(f"无法保存任务数据：{type(value).__name__}")


def _memory_object(value):
    if set(value) == {"__array__", "dtype"}:
        import numpy as np
        return np.asarray(value["__array__"], dtype=value["dtype"])
    return value


def _save_session_memory(state):
    LAST_INFOS = _task_view("LAST_INFOS", globals()["LAST_INFOS"])
    infos = INFOS_BY_JOB.get(state.job_id)
    if infos is None and state.job_id == ACTIVE_JOB:
        infos = LAST_INFOS
    saved = _project_source(state, source_relocation.home(state))
    if saved is not state:
        infos = [source_relocation.project(vars(info), state.folder, saved.folder) for info in infos or []]
    _atomic_json_write(_session_memory_path(saved.folder, saved.job_id),
                       {"schema": 1, "session": saved, "infos": infos or []}, default=_memory_json)


def _load_session_memory(job):
    path = _session_memory_path(job.folder, job.job_id)
    if not path.exists():
        return None
    snapshot_mtime = path.stat().st_mtime_ns
    data = json.loads(path.read_text(encoding="utf-8"), object_hook=_memory_object)
    if (not isinstance(data, dict) or not isinstance(data.get("session"), dict)
            or not isinstance(data.get("infos", []), list)):
        raise ValueError("任务保存记录格式不完整")
    state = data["session"]
    if (data.get("schema") != 1 or state.get("job_id") != job.job_id
            or state.get("folder") != job.folder):
        raise ValueError("任务保存记录不匹配，请保留文件并检查")
    primary = state_path(job.folder, job.job_id)
    if primary.is_file() and primary.stat().st_mtime_ns > snapshot_mtime:
        latest = json.loads(primary.read_text(encoding="utf-8"))
        if not isinstance(latest, dict):
            raise ValueError("任务保存记录格式不完整")
        if latest.get("job_id") == job.job_id and latest.get("folder") == job.folder:
            # 主状态先落盘；快照保存中断时，保留快照中的缓存并采用较新的决定和回执。
            state.update({name: value for name, value in _migrate_state(latest).items()
                          if name in SessionState.__dataclass_fields__})
    if not isinstance(state.get("groups", []), list) or any(not isinstance(group, dict) for group in state.get("groups", [])):
        raise ValueError("任务照片组记录不完整")
    state["selection_config"] = _saved_selection_config(state)
    if file_checks.saved(state["selection_config"]) != job.file_check_mode:
        raise ValueError("内存快照与任务的检查方式不一致")
    state["groups"] = [_group_from_dict(group) for group in state.get("groups", [])]
    session = _restore_source(SessionState(**state))
    _publish_review_images(session)
    return session, [ImageInfo(**source_relocation.project(info, job.folder, session.folder))
                     for info in data.get("infos", [])]


def _group_owner(state, group):
    sources = getattr(state, "_part_sources", {})
    jid = sources.get(group.id)
    children = getattr(state, "_part_sessions", {})
    if jid in children:
        children[jid] = SESSIONS.get(jid) or children[jid]
        return children[jid]
    return state


def _refresh_merged_groups(state):
    if getattr(state, "_part_sessions", None):
        state.groups = [next((owned for owned in _group_owner(state, group).groups if owned.id == group.id), group)
                        for group in state.groups]


def _operation_modes(state):
    return {file_checks.operation(child) for child in (getattr(state, "_part_sessions", None) or {None: state}).values()}


def _project_results(project_id, *, load=False):
    """Only durable, complete parts of this project can form a result view."""
    children = sorted((j for j in JOBS.values() if project_id and j.project_id == project_id), key=lambda j: j.part_index)
    total = max((j.part_count for j in children), default=0)
    problems, states, settings, problem_parts = [], {}, [], []
    if not total or len(children) != total or [j.part_index for j in children] != list(range(1, total + 1)):
        problems.append("任务部分不齐全，请检查任务记录")
    seen, group_ids = set(), set()
    for job in children:
        prefix = f"第 {job.part_index} 部分"
        if job.part_count != total:
            problems.append(f"{prefix}：部分总数不匹配")
        if (job.worker_active or job.status not in {"done", "done(ai-review)", "done(prescreen)"}
                or job.review_rerate.get("status") in {"pending", "running", "paused"}
                or _PART_GROUPINGS.get(job.job_id, {}).get("status") == "running"):
            problems.append(f"{prefix}：尚未完成分析")
            problem_parts.append(job.part_index)
            continue
        paths = (_session_memory_path(job.folder, job.job_id), state_path(job.folder, job.job_id))
        try:
            stamp = (tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in paths if p.is_file()),
                     tuple(job.skipped))
            cached = _MERGE_CHECKS.get(job.job_id)
            if cached and cached[0] == stamp and not load:
                facts = cached[1]
                state = None
            else:
                memory = _load_session_memory(job)
                state = memory[0] if memory else load_state(job.folder, job.job_id)
                if state is None or state.job_id != job.job_id or source_relocation.home(state) != job.folder:
                    raise ValueError("结果尚未成功保存或无法读取")
                if load and memory:
                    state._saved_infos = memory[1]
                covered = set(state.prescreen_rejected)
                for group in state.groups:
                    covered.update(group.images + group.auto_rejected)
                    covered.update(e["src"] for e in group.move_log)
                covered.update(p for p, _ in job.skipped)
                saved_state = _project_source(state, job.folder)
                facts = dict(covered={source_relocation.translate(p, state.folder, job.folder) for p in covered}, groups={g.id for g in state.groups},
                             grouped=bool(state.groups) or state.prescreen_reviewed,
                             settings=(job.folder, state.engine, state.mode, state.dry_run, state.pipeline_version, state.selection_config, saved_state.archive_root, state.archive_layout, saved_state.archive_parent, state.archive_owner))
                # Cache only validation facts; do not retain inactive session images/embeddings.
                _MERGE_CHECKS[job.job_id] = (stamp, facts)
            inputs = {r["path"] for r in job.input_manifest or []}
            if not inputs or not inputs <= facts["covered"] or not facts["grouped"]:
                raise ValueError("分组结果不完整，请先完成该部分")
            if seen & inputs or group_ids & facts["groups"]:
                raise ValueError("照片或组记录重复，请检查该部分")
            seen.update(inputs)
            group_ids.update(facts["groups"])
            settings.append(facts["settings"])
            states[job.job_id] = state
        except (OSError, ValueError, TypeError, KeyError) as exc:
            problems.append(f"{prefix}：{exc}")
            problem_parts.append(job.part_index)
    if settings:
        if any(value != settings[0] for value in settings):
            problems.append("各部分的处理模式或评分设置不一致，请检查任务记录")
    records = [row for job in children for row in job.input_manifest or []]
    files = {row["path"]: row for record in records for row in [record, *record.get("companion_stats", [])]}
    dates = sorted(datetime.fromtimestamp(row["mtime_ns"] / 1e9).strftime("%Y-%m-%d")
                   for row in files.values() if isinstance(row.get("mtime_ns"), (int, float)) and row["mtime_ns"] > 0)
    sizes = [row["size"] for row in files.values() if isinstance(row.get("size"), (int, float)) and row["size"] >= 0]
    summary = dict(photo_count=len(records), file_count=len(files), size_bytes=sum(sizes) if sizes else None,
                   size_complete=len(sizes) == len(files), earliest=dates[0] if dates else None, latest=dates[-1] if dates else None,
                   skipped_count=sum(len(job.skipped) for job in children))
    return dict(project_id=project_id, merged=any(j.project_merged for j in children),
                ready=not problems, completed=len(states), total=total,
                problems=problems, problem_parts=problem_parts, summary=summary), states


def _part_digest(state):
    return hashlib.sha256(json.dumps(state, default=_memory_json, sort_keys=True).encode()).hexdigest()


def _save_merged_state(state):
    """Fan decisions back to the owning parts; the merged view has no result copy."""
    JOB = _task_view("JOB", globals()["JOB"])
    groups = {group.id: group for group in state.groups}
    changed = []
    for jid, child in state._part_sessions.items():
        # Check policies, identities, decisions and receipts belong to their child; the merged view may be stale.
        paths = {p for group in child.groups for p in group.images + group.extra_winners}
        paths.update(p for group in child.groups for e in group.move_log for p in (e["src"], e["dst"]))
        child.companions = {**{p: cs for p, cs in child.companions.items() if p not in paths},
                            **{p: cs for p, cs in state.companions.items() if p in paths}}
        child.meta = {**{p: meta for p, meta in child.meta.items() if p not in paths},
                      **{p: meta for p, meta in state.meta.items() if p in paths}}
        child.prescreen_restored = [p for p in state.prescreen_restored if p in child.prescreen_rejected]
        child.prescreen_reviewed = child.prescreen_reviewed or state.prescreen_reviewed
        if state.ai_reviewed or any(not g.finished for g in child.groups):
            child.ai_reviewed = state.ai_reviewed
        current = state.groups[state.current_group] if state.current_group < len(state.groups) else None
        if current and state._part_sources[current.id] == jid:
            child.current_group = next(i for i, group in enumerate(child.groups) if group.id == current.id)
        digest = _part_digest(child)
        if digest != state._part_digests.get(jid):
            changed.append((child, digest))
    # Metadata is rolled back on a partial save; file operations retain their write-ahead records.
    previous = {}
    try:
        for child, digest in changed:
            for path in (state_path(child.folder, child.job_id), _session_memory_path(child.folder, child.job_id)):
                previous[path] = json.loads(path.read_text()) if path.exists() else None
            save_state(child)
    except OSError:
        for path, payload in previous.items():
            if payload is not None:
                _atomic_json_write(path, payload)
        raise
    state._part_digests.update({child.job_id: digest for child, digest in changed})
    if JOB is not None and JOB.job_id == state.job_id:
        _sync_session_phase(JOB, state)
    save_jobs_registry(force=True, strict=True)


def _merged_result_job(project_id):
    info, saved = _project_results(project_id, load=True)
    if not info["ready"]:
        raise ValueError("；".join(info["problems"]))
    children = {jid: SESSIONS.get(jid) or s for jid, s in saved.items()}
    for jid, child in children.items():
        SESSIONS[jid] = child
        if jid not in INFOS_BY_JOB and hasattr(saved[jid], "_saved_infos"):
            INFOS_BY_JOB[jid] = saved[jid]._saved_infos
    state = copy.copy(next(iter(children.values())))
    state.job_id = "project:" + project_id
    state.groups = [group for child in children.values() for group in child.groups]
    state.photo_items = [dict(item, index=i) for i, item in enumerate(
        item for child in children.values() for item in child.photo_items)]
    for name in ("companions", "meta", "prescreen_reject_reasons", "operation_identities"):
        setattr(state, name, {k: v for child in children.values() for k, v in getattr(child, name).items()})
    for name in ("prescreen_rejected", "prescreen_restored"):
        setattr(state, name, list(dict.fromkeys(p for child in children.values() for p in getattr(child, name))))
    state.ai_reviewed = all(s.ai_reviewed for s in children.values())
    state.prescreen_reviewed = all(s.prescreen_reviewed for s in children.values())
    state.current_group = next((i for i, group in enumerate(state.groups) if not group.finished), len(state.groups))
    state.undo_stack = []
    state._part_sessions = children
    state._part_sources = {g.id: jid for jid, child in children.items() for g in child.groups}
    state._part_digests = {jid: _part_digest(child) for jid, child in children.items()}
    _publish_review_images(state)
    job = JobState(folder=state.folder, dry_run=state.dry_run, mode=state.mode, engine=state.engine,
                   job_id=state.job_id, project_id=project_id, part_count=info["total"], status="done",
                   pipeline_version=state.pipeline_version, selection_config=state.selection_config,
                   operation_check_mode=state.operation_check_mode,
                   archive_root=state.archive_root, archive_layout=state.archive_layout,
                   archive_parent=state.archive_parent, archive_owner=state.archive_owner,
                   photo_items=state.photo_items)
    job.total = job.done = sum(len(j.input_manifest or []) for j in JOBS.values() if j.project_id == project_id)
    job.skipped = [record for child in JOBS.values() if child.project_id == project_id for record in child.skipped]
    _sync_session_phase(job, state)
    return job, state


@app.route("/api/task_parts/merge")
def api_merge_info():
    info, _ = _project_results(request.args.get("project_id", ""))
    return jsonify(info)


def _release_job_control(job):
    control, job.request_control = job.request_control, None
    if control is not None:
        for name in ("on_pause", "cancel_check", "on_content_skip", "fatal_error"):
            setattr(control, name, None)


IDLE_RELEASE_TIMINGS = {}  # G6：最近一次闲置释放各阶段耗时（秒），供全量测试超时时定位


def _release_idle_memory():
    """Park each idle task under its own lock; saving never owns the switch lock."""
    released = []
    if _CACHE_CLEANING or _CACHE_MUTATIONS > 1:
        return released
    began = time.monotonic()
    IDLE_RELEASE_TIMINGS.clear()
    busy = _cache_busy_reason()
    for job_id, state in list(SESSIONS.items()):
        lock = _task_lock_for(job_id)
        if not lock.acquire(blocking=False):
            continue
        try:
            with _SWITCH_LOCK:
                if (_TASK_READERS.get(job_id) or ACTIVE_JOB is None or job_id == ACTIVE_JOB
                        or state is SESSION or job_id in getattr(SESSION, "_part_sessions", {})):
                    continue
            job = JOBS.get(job_id)
            if (busy and not getattr(job, "project_id", "")
                    or job and (job.worker_active or job.status == "paused" or job.review_rerate.get("status") in {"pending", "running", "paused"})
                    or any(w.get("status") == "writing" for group in state.groups for w in group.rating_writes.values())
                    or _PART_GROUPINGS.get(job_id, {}).get("status") == "running"):
                continue
            try:
                _save_session_memory(state)
                for group in state.groups:
                    for path, score in group.ai_scores.items():
                        task_statistics.photo(job_id, path, score, baseline=not getattr(job, "statistics_run", None))
            except (OSError, TypeError, ValueError):
                logger.warning("任务保存失败，保留内存：%s", job_id, exc_info=True)
                continue
            with _SWITCH_LOCK:
                if job_id == ACTIVE_JOB or job_id in getattr(SESSION, "_part_sessions", {}) or SESSIONS.get(job_id) is not state:
                    continue
                SESSIONS.pop(job_id, None)
                INFOS_BY_JOB.pop(job_id, None)
            if job is not None:
                job.score_events.clear()
                job.recent_events.clear()
                if not busy:
                    _release_job_control(job)
            released.append(job_id)
        finally:
            lock.release()
    IDLE_RELEASE_TIMINGS["park"] = round(time.monotonic() - began, 3)
    began = time.monotonic()
    # Model teardown has its own internal lifetime guards and is not a switch prerequisite.
    # G6：不排队等正在推理的任务，也不等旧本地视觉进程退出。
    if not busy:
        scoring = sys.modules.get("pic_selecter.scoring_pipeline_v42")
        if scoring:
            scoring.image_preview.cache_clear()
            scoring.technical_preview.cache_clear()
        vision = sys.modules.get("pic_selecter.vision")
        if vision:
            IDLE_RELEASE_TIMINGS["models_released"] = vision.reset_runtime_state(wait=False)
    IDLE_RELEASE_TIMINGS["teardown"] = round(time.monotonic() - began, 3)
    began = time.monotonic()
    gc.collect()
    IDLE_RELEASE_TIMINGS["gc"] = round(time.monotonic() - began, 3)
    return released


@app.route("/api/memory/idle", methods=["POST"])
def api_memory_idle():
    return jsonify({"ok": True, "released_tasks": _release_idle_memory()})


def _cache_busy_reason():
    if _CACHE_CLEANING:
        return "正在清理缓存，请稍后操作。"
    from pic_selecter import scheduler_v2
    with scheduler_v2._LOCK:
        if any(scope.active for scope in scheduler_v2._SCOPES.values()):
            return "有API请求正在执行或结束，请稍后清理缓存。"
    if any(j.worker_active or j.status in _RUNNING_STATUSES or j.status == "queued" or
           j.review_rerate.get("status") in {"pending", "running", "paused"} for j in JOBS.values()):
        return "有任务正在运行或保存进度，请先停止任务，再清理缓存。"
    if _GROUPING.get("status") == "running" or any(v.get("status") == "running" for v in _PART_GROUPINGS.values()) or getattr(globals().get("WATERMARK_JOB"), "status", "") == "running":
        return "正在分组或导出，请完成或停止后再清理缓存。"
    if any(w.get("status") == "writing" for s in SESSIONS.values() for group in s.groups for w in group.rating_writes.values()):
        return "正在写入星级，请完成后再清理缓存。"
    return ""


@app.route("/api/data_directory/prepare", methods=["POST"])
def api_data_directory_prepare():
    """封住新写入，等待现有工作保存断点；超时留在原目录。"""
    global _DATA_SWITCH_TOKEN, _DATA_SWITCH_UNTIL
    with _CACHE_LOCK:
        if _CACHE_CLEANING or _CACHE_MUTATIONS > 1 or (_DATA_SWITCH_TOKEN and time.monotonic() < _DATA_SWITCH_UNTIL):
            return jsonify(error="还有操作正在完成，请稍后重新定位目录"), 409
        if (_GROUPING.get("status") == "running"
                or any(v.get("status") == "running" for v in _PART_GROUPINGS.values())
                or getattr(globals().get("WATERMARK_JOB"), "status", "") == "running"
                or any(w.get("status") == "writing" for s in SESSIONS.values() for group in s.groups for w in group.rating_writes.values())
                or any(j.review_rerate.get("status") in {"pending", "running", "paused"} for j in JOBS.values())):
            return jsonify(error="请先完成或停止写星、导出、重新分组及补评，再切换目录"), 409
        token = _DATA_SWITCH_TOKEN = uuid.uuid4().hex
        _DATA_SWITCH_UNTIL = time.monotonic() + 120
    prepared = False
    try:
        with _state_lock():
            for job in JOBS.values():
                if job.worker_active or job.status in _RUNNING_STATUSES or job.status == "queued":
                    job.part_hold = bool(job.project_id)
                    job.cancel_requested = True
                    if job.request_control:
                        job.request_control.cancel()
                    if not job.worker_active:
                        job.status = "part-paused" if job.part_hold else "cancelled"
                    job.label = "正在保存断点…" if job.worker_active else "已暂停，可继续"
        deadline = time.monotonic() + 20
        while _cache_busy_reason():
            if time.monotonic() >= deadline:
                raise TimeoutError("断点尚未保存完成，已保留原目录，请稍后重试")
            time.sleep(.1)
        with _state_lock():
            for state in list(SESSIONS.values()):
                if not getattr(state, "_part_sessions", None):
                    _save_session_memory(state)
            save_jobs_registry(force=True, strict=True)
        response = jsonify(ok=True, token=token)
        prepared = True
        return response
    except (OSError, ValueError, TypeError, TimeoutError):
        return jsonify(error="断点尚未安全保存，已保留原目录，请稍后重试"), 409
    finally:
        if not prepared:
            with _CACHE_LOCK:
                if _DATA_SWITCH_TOKEN == token:
                    _DATA_SWITCH_TOKEN, _DATA_SWITCH_UNTIL = "", 0


@app.route("/api/data_directory/release", methods=["POST"])
def api_data_directory_release():
    global _DATA_SWITCH_TOKEN, _DATA_SWITCH_UNTIL
    data = request.get_json(silent=True) or {}
    with _CACHE_LOCK:
        if not _DATA_SWITCH_TOKEN or data.get("token") != _DATA_SWITCH_TOKEN:
            return jsonify(error="目录切换凭据无效"), 409
        _DATA_SWITCH_TOKEN, _DATA_SWITCH_UNTIL = "", 0
    return jsonify(ok=True)


def _preserve_task_caches():
    """把仅存在于缓存的输入描述和更晚的合法阶段归入任务记录。"""
    work = DATA / "work"
    if not work.is_dir() or work.is_symlink():
        return
    for folder in work.iterdir():
        if not folder.is_dir() or folder.is_symlink():
            continue
        info_path = folder / INFOS_CACHE_FILENAME
        if info_path.is_file() and not info_path.is_symlink():
            payload = json.loads(info_path.read_text())
            records = payload.get("files", {})
            minimal = {}
            for path, record in records.items():
                info = record.get("info", {})
                minimal[path] = {"size": record.get("size"), "mtime_ns": record.get("mtime_ns"),
                    "info": {k: info[k] for k in ("path", "phash", "timestamp", "size", "mtime", "companions",
                                                  "companions_verified", "exif_summary") if k in info}}
            _atomic_json_write(folder / ".shiguang2_inputs.json", {"files": minimal})
        candidates = list(folder.glob(".pic_selecter_autosave*.json"))
        cp_root = folder / "checkpoints"
        if cp_root.is_dir() and not cp_root.is_symlink():
            candidates += list(cp_root.glob("*.json"))
        for path in candidates:
            if path.is_symlink():
                continue
            data = json.loads(path.read_text())
            if not _valid_ai_checkpoint(data):
                raise ValueError(f"任务断点无法确认完整性，已保留缓存：{path.name}")
            changed = False
            for name, stage in data["checkpoint"].get("v42_stages", {}).items():
                cache_key = stage.get("cache_key", "") if isinstance(stage, dict) else ""
                if not re.fullmatch(r"[a-f0-9]{64}", cache_key):
                    continue
                try:
                    cached = json.loads((DATA / "evaluation_cache" / (cache_key + ".json")).read_text())
                except FileNotFoundError:
                    continue
                if (cached.get("cache_key"), cached.get("evaluation_id")) != (cache_key, stage.get("evaluation_id")):
                    continue
                progress = lambda s: (len(s.get("rounds", [])) * 12 + len((s.get("dimension_round") or {}).get("dimensions", {})),
                                      len(s.get("request_meta", [])))
                if progress(cached) > progress(stage):
                    data["checkpoint"]["v42_stages"][name] = cached
                    changed = True
            if changed:
                _atomic_json_write(path, data)


def _cache_inventory(include_models=False, include_rating_backups=False):
    unfinished = [j for j in JOBS.values() if j.status != "done"]
    # 特征缓存由多个任务复用；有待续任务时保守保留整个分析缓存池。
    plan = cache_cleanup.inventory(DATA, _CACHE_PROJECT_ROOT, include_models=include_models,
                                   preserve_analysis=bool(unfinished), include_rating_backups=include_rating_backups)
    return plan | {"cache_policy_version": 3, "unfinished_tasks": len(unfinished), "analysis_preserved": bool(unfinished),
                   "offline_tasks": sum(not Path(j.folder).is_dir() for j in unfinished)}


@app.route("/api/cache", methods=["GET", "POST"])
def api_cache():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    global _CACHE_CLEANING, LAST_INFOS
    if request.method == "GET":
        if request.args.get("include_models", "0") not in {"0", "1"}:
            return jsonify({"error": "模型清理选项无效"}), 400
        if request.args.get("include_rating_backups", "0") not in {"0", "1"}:
            return jsonify({"error": "写星撤销备份清理选项无效"}), 400
        plan = _cache_inventory(request.args.get("include_models") == "1",
                                request.args.get("include_rating_backups") == "1")
        return jsonify({k: v for k, v in plan.items() if k != "entries"} | {"blocked_reason": _cache_busy_reason()})
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "清理请求格式无效"}), 400
    if data.get("confirm") is not True or not isinstance(data.get("revision"), str):
        return jsonify({"error": "请先查看清理范围并确认"}), 400
    if not isinstance(data.get("include_models", False), bool):
        return jsonify({"error": "模型清理选项无效"}), 400
    if not isinstance(data.get("include_rating_backups", False), bool):
        return jsonify({"error": "写星撤销备份清理选项无效"}), 400
    retry_paths = data.get("retry_paths")
    if retry_paths is not None and (not isinstance(retry_paths, list) or
                                   any(not isinstance(path, str) for path in retry_paths)):
        return jsonify({"error": "重试清单无效"}), 400
    with _CACHE_LOCK:
        reason = _cache_busy_reason()
        if reason or _CACHE_MUTATIONS > 1:
            return jsonify({"error": reason or "有操作正在进行，请稍后清理"}), 409
        _CACHE_CLEANING = True
    try:
        plan = _cache_inventory(data.get("include_models", False), data.get("include_rating_backups", False))
        if plan["revision"] != data["revision"]:
            return jsonify({"error": "缓存大小已变化，请重新打开清理窗口确认"}), 409
        for state in list(SESSIONS.values()):
            save_state(state)
        if SESSION is not None and all(SESSION is not s for s in SESSIONS.values()):
            save_state(SESSION)
        if bool(any(j.status != "done" for j in JOBS.values())) != plan["analysis_preserved"]:
            return jsonify({"error": "任务状态已变化，请重新确认清理范围"}), 409
        save_jobs_registry(force=True, strict=True)
        with _STATE_LOCK:
            _preserve_task_caches()
        for job_id in list(_JOB_LOGS):
            _close_job_log(job_id)
        for handler in list(logger.handlers):
            if isinstance(handler, logging.FileHandler):
                logger.removeHandler(handler)
                handler.close()
        if retry_paths is not None:
            # 重试仅能触及新清单中仍可安全删除的失败文件。
            wanted = set(retry_paths)
            plan["entries"] = [entry for entry in plan["entries"] if entry["path"] in wanted]
        result = cache_cleanup.clear(plan)
        from pic_selecter import llm_judge, llm_runtime, scheduler_v2, scoring_pipeline_v42
        scoring_pipeline_v42.image_preview.cache_clear()
        scoring_pipeline_v42.technical_preview.cache_clear()
        llm_judge.reset_clients()
        with llm_runtime._LOCK:
            llm_runtime._LIMITERS.clear()
        with scheduler_v2._LOCK:
            scheduler_v2._SCOPES.clear()
            scheduler_v2._FLIGHTS.clear()
        if "pic_selecter.vision" in sys.modules:
            sys.modules["pic_selecter.vision"].reset_runtime_state()
        INFOS_BY_JOB.clear()
        LAST_INFOS = None
        response = jsonify({"ok": not result["errors"], **result})
        response.headers["Clear-Site-Data"] = '"cache"'
        return response
    except (OSError, ValueError, TypeError) as exc:
        return jsonify({"error": f"任务记录未能安全保存，已停止清理：{exc}"}), 503
    finally:
        with _CACHE_LOCK:
            _CACHE_CLEANING = False

# 异步分组进度（confirm_prescreen 启动后台线程，前端轮询进度）
_GROUPING: dict = {
    "status": "idle",     # idle | running | done | error
    "groups": [],         # 逐个追加的组信息 [{id, size, samples, ...}]
    "all_paths": [],      # 全部照片路径（strip 用）
    "total": 0,
    "multi": 0,
    "error": None,
}
_PART_GROUPINGS: dict[str, dict] = {}


def _grouping_state(job_id):
    job = JOBS.get(job_id)
    if job and job.project_id:
        return _PART_GROUPINGS.setdefault(job_id, dict(status="idle", groups=[], all_paths=[], total=0, multi=0, error=None))
    return _GROUPING


@app.after_request
def _no_cache_static(resp):
    """前端三件套不让浏览器缓存，避免 token bug 这种"304 拿旧版"的坑。"""
    if request.path == "/" or request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    if request.path.startswith("/api/") and resp.is_json:
        from pic_selecter.public_errors import sanitize_errors
        original = resp.get_json(silent=True)
        public = sanitize_errors(original)
        if public != original:
            resp.set_data(app.json.dumps(public))
    return resp


@app.before_request
def _security_check():
    """本地访问保护：依赖浏览器 Origin/Referer 检查，挡 DNS rebinding 与外部脚本。

    放行规则（任一满足即放行）：
    - 静态资源 / 首页
    - Origin/Referer 在 allowed_origins 内
    - 配置了 SCRIPT_TOKEN 且请求带正确 token
    - 没有 Origin 也没有 Referer 的纯 GET（如用户复制图片 URL 到新 tab）
    """
    from urllib.parse import urlsplit
    try:
        host = urlsplit("http://" + request.host)
        if host.hostname not in {"localhost", "127.0.0.1", "::1"} or host.port not in {None, app.config.get("LOCAL_PORT", 5073)}:
            return jsonify(error="forbidden host"), 403
    except ValueError:
        return jsonify(error="forbidden host"), 403
    port = app.config.get("LOCAL_PORT", 5073)
    allowed_origins = {f"http://{name}:{port}" for name in ("localhost", "127.0.0.1", "[::1]")}
    if host.port is None:
        allowed_origins |= {"http://localhost", "http://127.0.0.1", "http://[::1]"}

    origin = request.headers.get("Origin", "")
    referer = request.headers.get("Referer", "")
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return jsonify(error="forbidden cross-site request"), 403

    if origin:
        if origin in allowed_origins:
            return None
        return jsonify({"error": "forbidden origin"}), 403

    if referer:
        try:
            from urllib.parse import urlparse
            u = urlparse(referer)
            if f"{u.scheme}://{u.netloc}" in allowed_origins:
                return None
        except Exception:
            pass
        return jsonify({"error": "forbidden referer"}), 403

    # 没 Origin / Referer：脚本访问。允许 GET 只读，拒绝修改请求。
    if SCRIPT_TOKEN:
        tok = request.headers.get("X-Token") or request.args.get("token")
        if tok == SCRIPT_TOKEN:
            return None

    if request.method == "GET":
        return None
    return jsonify({"error": "POST 需要浏览器 Origin 或 X-Token"}), 403


def _serialize_image_meta(path: Optional[str]) -> Optional[dict]:
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if not path or SESSION is None:
        return None
    return SESSION.meta.get(path)


def _members_for(group: GroupState) -> list[dict]:
    """组内每张图的状态。"""
    out = []
    loser_set = set(group.losers)
    extra_set = set(group.extra_winners)
    pending_set = set(group.pending)
    for p in group.images:
        if p == group.left:
            status = "current-left"
        elif p == group.right:
            status = "current-right"
        elif p in loser_set:
            status = "loser"
        elif p in extra_set:
            status = "winner"
        elif p in pending_set:
            status = "pending"
        elif p == group.winner and group.finished:
            status = "winner"
        else:
            status = "pending"
        out.append({"path": p, "name": Path(p).name, "status": status})
    return out


def _group_best_path(g: GroupState) -> Optional[str]:
    """组内质量分最高的路径——做"AI 候选"视觉提示用。"""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None or not g.images:
        return None
    best_path: Optional[str] = None
    best_score = -1.0
    for p in g.images:
        m = SESSION.meta.get(p) or {}
        s = m.get("quality_score")
        if s is None:
            continue
        try:
            s = float(s)
        except (TypeError, ValueError):
            continue
        if s > best_score:
            best_score = s
            best_path = p
    return best_path


def _group_earliest_dt(g: GroupState) -> Optional[str]:
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None or not g.images:
        return None
    dts = []
    for p in g.images:
        dt = (SESSION.meta.get(p) or {}).get("datetime")
        if dt:
            dts.append(dt)
    return min(dts) if dts else None


def _serialize_group(g: GroupState, idx: int) -> dict:
    SESSION = _task_view("SESSION", globals()["SESSION"])
    decided = len(g.losers) + len(g.extra_winners)
    can_undo = bool(SESSION and SESSION.undo_stack
                    and SESSION.undo_stack[-1]["group_index"] == idx)
    left_meta = _serialize_image_meta(g.left)
    right_meta = _serialize_image_meta(g.right)
    if _explicit_arena() and SESSION:
        for path, meta in ((g.left, left_meta), (g.right, right_meta)):
            if path:
                decision = g.rating_decisions.get(path) or {}
                stars = decision.get("effective_stars")
                if stars is None:
                    stars = decision.get("original_stars")
                if stars is None:
                    stars = (g.ai_scores.get(path) or {}).get("stars")
                if stars is None:
                    continue
                if path == g.left:
                    left_meta = {**(meta or {}), "stars": stars}
                else:
                    right_meta = {**(meta or {}), "stars": stars}
    return {
        "best_path": _group_best_path(g),
        "earliest_dt": _group_earliest_dt(g),
        "index": idx,
        "id": g.id,
        **({"arena_number": g.arena_number or idx + 1} if _explicit_arena() else {}),
        "id_short": g.id[:6] if g.id else "",
        "total_images": len(g.images),
        "decided": decided,
        "remaining_in_group": (1 if g.left else 0) + (1 if g.right else 0) + len(g.pending),
        "left": g.left,
        "right": g.right,
        "left_meta": left_meta,
        "right_meta": right_meta,
        "members": _members_for(g),
        "next_preload": g.pending[0] if g.pending else None,
        "pending_count": len(g.pending),
        "loser_count": len(g.losers),
        "winner": g.winner,
        "finished": g.finished,
        "applied": g.applied,
        "can_undo": can_undo,
    }


def _bind_thread_job(job: Optional[JobState]) -> None:
    """后台 worker 线程把自己的 JobState 绑到 thread-local。

    多任务并行时，每个线程的进度/取消回调只动自己那个任务，
    互不干扰；全局 JOB 只是「激活任务」的快捷引用。
    """
    if job is not None and not isinstance(job, JobState):
        # CP11：只接受 JobState 或 None；传入字符串会在稍后 _task_dir 访问 .folder 时才暴露为 500
        raise TypeError(f"_bind_thread_job 需要 JobState 或 None，收到 {type(job).__name__}")
    _THREAD_JOB.job = job
    file_checks.bind(file_checks.saved(job) if job is not None else "content")


def _current_thread_job() -> Optional[JobState]:
    """当前 worker 线程绑定的任务；未绑定（主线程/API 线程）则回落全局激活任务。"""
    JOB = _task_view("JOB", globals()["JOB"])
    j = getattr(_THREAD_JOB, "job", None)
    return j if j is not None else JOB


def _job_event(name: str, path: str, info, reason) -> None:
    """每过一张图 grouper 调一次：把简要事件塞进 JOB.recent_events 给前端流式 log。

    事件 schema：
        {
          seq, name, path, ok, reject, reason, verdict,
          engine: "fast" | "expert",
          shutter, aperture, iso,                     # EXIF
          signals: [{kind, label, value}, ...],       # 按 engine 各自给 3 列
        }

    fast 信号列：hash / color / orb
    expert 信号列：dino / 美学三联 (NIMA·MUSIQ·CLIP) / face
    tycoon 信号列：dino / LLM 判定·理由 / face
    """
    if _current_thread_job() is None:
        return
    job = _current_thread_job()
    q = (info.quality if info is not None else None) or {}
    auto_reject = bool(q.get("auto_reject"))
    rej_reason = q.get("reject_reason") if auto_reject else None
    exif = (info.exif_summary if info is not None else None) or {}
    engine = job.engine

    if info is None:
        signals = [
            {"kind": "skip", "label": "—", "value": "—"},
            {"kind": "skip", "label": "—", "value": "—"},
            {"kind": "skip", "label": "—", "value": "—"},
        ]
    elif engine == "fast":
        # 三列：hash 摘要 / HSV 颜色指纹 / ORB 关键点数 + 锐度
        ph = (info.phash or "")[:4]
        dh = (info.dhash or "")[:4]
        hash_val = f"{ph}·{dh}" if (ph and dh) else "—"
        color_val = "已建" if info.color_hist is not None else "数据不足"
        orb_n = (0 if info.orb_descs is None else len(info.orb_descs))
        sharp = q.get("quality_score")
        orb_val = f"{orb_n}pt" if orb_n else "数据不足"
        sharp_val = f"分 {sharp:.0f}" if sharp is not None else "—"
        signals = [
            {"kind": "hash", "label": "hash", "value": hash_val},
            {"kind": "color", "label": "HSV", "value": color_val},
            {"kind": "orb", "label": "ORB", "value": f"{orb_val} · {sharp_val}"},
        ]
    elif engine == "tycoon":
        dv = getattr(info, "dinov2", None)
        dino_val = f"feat {dv.shape[0]}d" if dv is not None else "缺失"
        verdict_llm = getattr(info, "llm_verdict", None) or q.get("llm_verdict")
        reason_llm = getattr(info, "llm_reason", None) or q.get("llm_reason") or ""
        if verdict_llm:
            llm_val = f"{verdict_llm.upper()} · {reason_llm}" if reason_llm else verdict_llm.upper()
        elif q.get("auto_reject"):
            # 没 LLM 判定但已被 auto_reject → 是极速进阶版预审拒掉的，LLM 就没跑
            llm_val = "初筛不通过，LLM 无需介入"
        else:
            llm_val = "缺失"
        fe = getattr(info, "face_embeddings", None) or []
        face_val = f"脸×{len(fe)}" if fe else "无脸"
        signals = [
            {"kind": "dino", "label": "DINOv2", "value": dino_val},
            {"kind": "llm", "label": "智能分析", "value": llm_val},
            {"kind": "face", "label": "脸", "value": face_val},
        ]
    else:  # expert
        dv = getattr(info, "dinov2", None)
        dino_val = f"feat {dv.shape[0]}d" if dv is not None else "缺失"
        aes = getattr(info, "aesthetic_score", None)
        musiq = getattr(info, "musiq_score", None)
        clip = getattr(info, "clipiqa_score", None)
        parts = []
        if aes is not None: parts.append(f"N{aes:.1f}")
        if musiq is not None: parts.append(f"M{musiq:.0f}")
        if clip is not None: parts.append(f"C{clip:.2f}")
        aes_val = "·".join(parts) if parts else "缺失"
        fe = getattr(info, "face_embeddings", None) or []
        face_val = f"脸×{len(fe)}" if fe else "无脸"
        signals = [
            {"kind": "dino", "label": "DINOv2", "value": dino_val},
            {"kind": "nima", "label": "美学", "value": aes_val},
            {"kind": "face", "label": "脸", "value": face_val},
        ]

    if info is None:
        verdict = "无法读取"
    elif auto_reject:
        verdict = f"拒：{rej_reason}" if rej_reason else "拒"
    else:
        verdict = "通过"

    job.event_seq += 1
    item = {
        "seq": job.event_seq,
        "name": name,
        "path": path,
        "engine": engine,
        "ok": (info is not None) and (not auto_reject),
        "reject": auto_reject,
        "reason": rej_reason if auto_reject else (reason if info is None else None),
        "shutter": exif.get("shutter"),
        "aperture": exif.get("aperture"),
        "iso": exif.get("iso"),
        "metadata": dict(exif),
        "signals": signals,
        "verdict": verdict,
    }
    job.recent_events.append(item)
    if len(job.recent_events) > 60:
        job.recent_events = job.recent_events[-60:]

    # 详细 per-image 日志，写入 log.txt 用于复盘分析
    if info is None:
        logger.info(f"[{engine}] PHOTO {name} | LOAD_FAIL: {reason or '未知'}")
    else:
        flags = q.get("flags") or []
        score = q.get("quality_score")
        if engine == "fast":
            extra = (
                f"salient={q.get('salient_sharpness')} "
                f"blur_combined={q.get('blur_combined')} "
                f"focus_ratio={q.get('focus_ratio')} "
                f"motion_aniso={q.get('motion_anisotropy')} "
                f"edge_w={q.get('edge_width_pix')} "
                f"horizon_tilt={q.get('horizon_tilt_deg')} "
                f"sharp={q.get('blur_score')} "
                f"bright={q.get('brightness_mean')} "
                f"under/over={q.get('underexposed_ratio')}/{q.get('overexposed_ratio')}"
            )
        elif engine == "tycoon":
            extra = (
                f"llm_verdict={q.get('llm_verdict')} "
                f"reason='{q.get('llm_reason')}' "
                f"face_count={q.get('face_count')} "
                f"sharp={q.get('blur_score')} "
                f"bright={q.get('brightness_mean')}"
            )
        else:
            extra = (
                f"face_count={q.get('face_count')} "
                f"face_sharp={q.get('face_sharpness')} "
                f"eyes={q.get('eyes_open_score')} "
                f"nima={q.get('aesthetic_score')} "
                f"musiq={q.get('musiq_score')} "
                f"clipiqa={q.get('clipiqa_score')} "
                f"sharp={q.get('blur_score')} "
                f"salient={q.get('salient_sharpness')}"
            )
        verdict_log = f"REJECT[{rej_reason}]" if auto_reject else "PASS"
        logger.info(
            f"[{engine}] PHOTO {name} | {verdict_log} | "
            f"score={score} flags={flags} | {extra}"
        )

    # 也写到 per-job log（如果开了）
    jlog = _JOB_LOGS.get(job.job_id) if job is not None else None
    if jlog is not None:
        jlog.log_image(
            name=name,
            engine=engine,
            ok=(info is not None) and (not auto_reject),
            reject=auto_reject,
            reason=rej_reason if auto_reject else (reason if info is None else None),
            quality=q if info is not None else None,
            info_extras=(
                {
                    "shutter": exif.get("shutter"),
                    "aperture": exif.get("aperture"),
                    "iso": exif.get("iso"),
                }
                if info is not None else None
            ),
        )


def _job_progress(done: int, total: int, label: str) -> None:
    job = _current_thread_job()
    if job is None or job.cancel_requested:
        return
    job.done = done
    job.total = total
    # 同步真实照片计数（扫描阶段 done/total 即照片张数）
    if not job.photo_items:
        job.scan_done = done
        job.scan_total = total
    job.label = label


def _cancel_check() -> bool:
    job = _current_thread_job()
    return job is not None and job.cancel_requested


def _record_skipped(folder: str, items: list[tuple[str, str]]) -> None:
    if not items:
        return
    try:
        d = pic_dir(folder)
        d.mkdir(exist_ok=True)
        with open(skipped_log_path(folder), "a", encoding="utf-8") as f:
            for p, reason in items:
                f.write(f"{int(time.time())}\t{p}\t{reason}\n")
    except Exception as e:
        logger.warning(f"写 skipped.log 失败: {e}")


def _wipe_caches(folder: str) -> None:
    """全新开始：把目录恢复到"从没用过本工具"的状态。

    - copy 模式：winners/ losers/ 是副本，原图还在原目录 → 直接删 winners/ losers/。
    - move 模式：递归恢复归档文件的原路径，再删空目录。
    - 同时清掉 phash 缓存、session 进度、_pic_selecter/（日志/缩略图/skipped）。
    """
    # 先读上次的 mode（在删 state 之前），决定 winners/losers 怎么处理。
    # 读不到时默认按 move 处理（先把文件搬回根目录再删空）—— 这样即使原本是
    # copy 模式也只是产生重名副本，不会丢图；反过来按 copy 误删就是真丢数据。
    prev_mode = "move"
    data = {}
    sp = state_path(folder)
    if sp.exists():
        try:
            data = json.loads(sp.read_text())
            if data.get("mode") in ("copy", "move", "rate"):
                prev_mode = data["mode"]
        except Exception as e:
            data = {}
            logger.warning(f"读 state 判断 mode 失败，按 move 兜底处理: {e}")

    root = Path(folder)
    original_paths = {
        entry["dst"]: entry["src"]
        for group in data.get("groups", [])
        for entry in group.get("move_log", [])
        if entry.get("src") and entry.get("dst")
    }
    restore_failed = False
    for sub in ("winners", "losers"):
        d = _work_dir_for(folder) / sub
        if not d.is_dir():
            continue
        sub_failed = False
        if prev_mode == "move":
            for f in list(d.rglob("*")):
                if not f.is_file() and not f.is_symlink():
                    continue
                original = Path(original_paths.get(str(f), root / f.relative_to(d)))
                target = _unique_target(original.parent, original.name)
                ok, error = _do_transfer(str(f), target, "move")
                if not ok:
                    sub_failed = restore_failed = True
                    logger.warning(f"还原 {f} 失败: {error}")
        if not sub_failed:
            try:
                shutil.rmtree(d)
            except OSError as e:
                logger.warning(f"删 {sub}/ 失败: {e}")

    if restore_failed:
        raise OSError("部分归档文件恢复失败，已保留未恢复文件和会话记录")

    # 清 state.json
    try:
        if sp.exists():
            sp.unlink()
    except OSError as e:
        logger.warning(f"清 state.json 失败 {sp}: {e}")

    # 清本地分析缓存：重做本次必须真正重新分析。
    try:
        cache_file = infos_cache_path(folder)
        if cache_file.exists():
            cache_file.unlink()
    except OSError as e:
        logger.warning(f"清本地分析缓存失败: {e}")

    pd = pic_dir(folder)
    if pd.exists():
        try:
            shutil.rmtree(pd)
        except OSError as e:
            logger.warning(f"清 _pic_selecter 目录失败: {e}")


def _require_engine(engine: str) -> None:
    """启动期硬校验当前 engine 的全部依赖。任何缺失 → 抛异常，由 _run_job 接住置 error。

    极速模式：cv2 (含 saliency 子模块) + imagehash —— 全部本地、无网络。
    专家模式：torch / transformers / insightface / onnxruntime + 模型权重
              （首次跑会下载）。这里调 vision.prewarm_all() 把模型一次性加载完，
              失败立即抛——避免每张图都"跑了但没真跑"的鬼祟降级。
    """
    if engine == "fast":
        import importlib
        for mod in ("cv2", "imagehash", "pic_selecter.fast_quality", "pic_selecter.fast_clustering"):
            try:
                importlib.import_module(mod)
            except ImportError as e:
                raise RuntimeError(f"[fast] 缺少依赖 {mod}: {e}") from e
        # A1 修复：fast 用 ORB（cv2 主包自带）+ 本地 FFT saliency（不依赖 contrib）。
        # 旧注释错说"含 saliency 子模块"——fast_quality._saliency_map 是 numpy FFT
        # 自己实现，不读 cv2.saliency。这里只校验 ORB 真能调起来。
        import cv2
        try:
            cv2.ORB_create()
        except Exception as e:
            raise RuntimeError(f"[fast] cv2.ORB_create 不可用：{type(e).__name__}: {e}") from e
        logger.info("[fast] 依赖校验通过：cv2(ORB), imagehash, fast_quality, fast_clustering")
    elif engine == "expert":
        try:
            import cv2  # noqa: F401
        except ImportError as e:
            raise RuntimeError(f"[expert] 缺少 cv2：{e}") from e
        from pic_selecter import vision
        vision.require_expert_capabilities()  # imports 检查
        vision.prewarm_all()                  # 真正加载模型权重；失败 raise
        logger.info("[expert] 依赖校验通过：DINOv2 / NIMA / MUSIQ / CLIP-IQA+ / InsightFace 全部就绪")
    elif engine == "tycoon":
        # 土豪模式 v2：分组与评分全部由视觉 LLM 完成（小图网格分组 + 512px 评分），
        # 不再依赖 DINOv2 / InsightFace，启动更快、更省内存。
        from pic_selecter import llm_judge
        llm_judge.require_llm_capabilities()  # ARK_API_KEY + list_models() 联通
        logger.info("[tycoon] API 配置已就绪；图片输入与评分合同将在请求阶段校验")
    else:
        raise ValueError(f"未知 engine: {engine!r}")


def _run_job(job_id: str, folder: str, dry_run: bool, mode: str, wipe_cache: bool,
             threshold_near: int, threshold_far: int, near_seconds: int,
             prescreen_enabled: bool, prescreen_strength: str,
             face_aware: bool = True, engine: str = "fast",
             llm_model: Optional[str] = None,
             file_types=None, prefer_preview: bool = False,
             group_strictness: str = "standard",
             score_profile: str = "standard",
             raw_relax: bool = True,
             genre_hint: str = "",
             score_granularity: str = "single",
             score_scope: str = "selected_only", score_image_side: int = 512,
             recursive: bool = True, performance_profile: str = "auto") -> None:
    global SESSION, LAST_INFOS
    job = JOBS[job_id]
    _bind_thread_job(job)
    assert job is not None
    from pic_selecter import llm_judge
    config_token = llm_judge.set_task_config(_llm_config_for_job(job))
    from pic_selecter.llm_runtime import set_task_profile
    set_task_profile(performance_profile)
    job.performance_profile = performance_profile
    checkpoint_writer = None
    model_resources = contextlib.ExitStack()
    # 默认保留缓存与断点；只有显式要求全新开始时才执行清理。
    if wipe_cache:
        _wipe_caches(folder)
    with _SWITCH_LOCK:
        if ACTIVE_JOB == job_id:
            LAST_INFOS = None
    setup_logger(folder)
    # 单任务日志（每次 /api/start 一个文件，便于复盘单次运行的数据）
    picked_types = grouper.normalize_file_types(file_types)
    jlog = _open_job_log(job_id, folder, engine, llm_model)
    if jlog:
        jlog.header(
            folder=folder,
            engine=engine,
            mode=mode,
            dry_run=dry_run,
            prescreen=f"{prescreen_enabled}/{prescreen_strength}",
            face_aware=face_aware,
            file_types="+".join(picked_types),
            prefer_preview=prefer_preview,
            llm_model=llm_model or "(none)",
            threshold_near=threshold_near,
            threshold_far=threshold_far,
            near_seconds=near_seconds,
        )
    try:
        job.started_at = time.time()
        task_statistics.begin(job)

        # ---- 启动期能力硬校验：缺一即报错，不进入"假装在跑"的状态 ----
        job.status = "checking"
        job.label = f"校验 {engine} 模式依赖..."
        if jlog: jlog.event("CHECK", f"engine={engine} 依赖校验中…")
        logger.info(f"[{engine}] 启动任务：folder={folder} prescreen={prescreen_enabled}/{prescreen_strength} mode={mode}")
        if job.input_manifest is None:
            pairs = grouper.scan_folder(folder, file_types=picked_types,
                                        prefer_preview=prefer_preview, recursive=recursive, cancel_check=_cancel_check, file_check_mode=job.file_check_mode)
            with file_checks.attribute_scope():
                job.input_manifest = [_input_record(path, companions) for path, companions in pairs]
            save_jobs_registry(force=True, strict=True)
        if _cancel_check():
            raise CancelledError()
        if engine == "expert" or (job.pipeline_version and engine == "fast" and any(job.selection_config["weights"][k] for k in ("aesthetic", "face"))):
            from pic_selecter import vision
            model_resources.enter_context(vision.model_session())
        if job.pipeline_version:
            _require_engine("fast")
            if engine == "tycoon":
                _require_engine("tycoon")
        else:
            _require_engine(engine)
        if jlog: jlog.event("CHECK", "依赖校验通过")

        job.status = "hashing"
        if engine == "fast":
            job.label = "扫描与计算指纹（pHash + dHash + wHash + aHash + HSV + ORB）..."
        elif engine == "tycoon":
            job.label = "扫描照片（轻量指纹 + EXIF），本地分组与 API 评级稍后进行..."
        else:
            job.label = "扫描照片与拍摄信息，本地视觉特征稍后计算..."
        preparation_skipped = [tuple(row) for row in job.preparation_progress.get("failures", [])]
        unreadable = {path for path, _ in preparation_skipped}
        infos, skipped = grouper.compute_infos(
            folder,
            progress=_job_progress,
            cancel_check=_cancel_check,
            strength=prescreen_strength if prescreen_enabled else "standard",
            face_aware=face_aware and prescreen_enabled and engine == "expert",
            event_cb=_job_event,
            engine="fast" if job.pipeline_version and engine != "tycoon" else engine,
            llm_model=llm_model,
            file_types=picked_types,
            prefer_preview=prefer_preview,
            recursive=recursive,
            cache_path=str(infos_cache_path(folder, job_id)),
            file_pairs=[(item["path"], item.get("companions", [])) for item in job.input_manifest
                        if item["path"] not in unreadable],
            saved_infos=_saved_input_infos(job) if engine == "tycoon" else None,
            file_check_mode=job.file_check_mode,
        )
        if _cancel_check():
            raise CancelledError()
        skipped = preparation_skipped + list(skipped)
        job.skipped = list(skipped)
        _record_skipped(folder, skipped)
        if not infos and skipped:
            raise ValueError("没有可读取的照片，无法读取的文件已列入处理明细；原文件未改动")
        # 扫描完成后先固定完整照片清单并预生成缩略图。后续处理页、复核页和图片接口
        # 都以这份清单为准，避免事件轮询窗口导致照片被漏显示。
        _prepare_photo_items(folder, infos, job, max_side=512)
        if _cancel_check():
            raise CancelledError()
        if engine == "tycoon" and not Path(folder).is_dir():
            job.pending_sources = list(dict.fromkeys(job.pending_sources + [p for p, _ in skipped
                if not photo_cache.lookup(p)]))
        checkpoint_infos = list(infos)
        known = {i.path for i in checkpoint_infos}
        for item in job.input_manifest or []:
            if item["path"] in job.pending_sources and item["path"] not in known:
                checkpoint_infos.append(ImageInfo(path=item["path"], phash="", file_check_mode=job.file_check_mode, companions=item.get("companions", [])))

        if engine == "tycoon":
            # 土豪模式 v2：扫描（轻量）后，由视觉 LLM 做两阶段——
            #   ① 256px 小图 3×3 网格分组 + 组内选最佳（可复核推翻）
            #   ② 512px 逐张量化评分（胜者+独照）→ 0-4 星 + RAW「修」标记
            # 不再走本地 DINOv2 分组，也不再走逐张初筛复核页。
            from pic_selecter import tycoon_pipeline
            from pic_selecter.llm_runtime import TaskControl, TaskStopped
            def _pause_ai(reason):
                if job.cancel_requested:
                    raise TaskStopped("任务已停止")
                summary = control.failure_summary
                job.pause_reason = reason
                if summary:
                    job.pause_reason += f"\n失败项：{len(summary)} 个（仅重试失败项）"
                job.status = "paused"
                job.paused_at = time.time()
                job.llm_model = control.model
                job.api_error = True
                job.api_error_kind = control.error_kind
                job.label = ("服务商内容审核拒绝，等待选择继续其余任务或更换模型"
                             if control.error_kind == "content_rejected" else "当前模型请求未完成，等待选择重试、模型或停止")
                if checkpoint_writer:
                    checkpoint_writer(job.ai_stage, True, "paused", reason)
                save_jobs_registry(force=True)
            control = TaskControl(llm_model, on_pause=_pause_ai, cancel_check=lambda: job.cancel_requested)
            control.rate_limit_retries = job.rate_limit_retries
            job.request_control = control
            task_statistics.attach(control, job)
            # 扫描完成：锁定真实照片计数（之后 AI 分组/评分不再覆盖"总张数"）
            n_photos = len(infos)
            job.done = job.total = n_photos
            job.scan_done = job.scan_total = n_photos
            job.status = "grouping"

            def _ai_detail_event(stage, detail):
                """AI 分组/选最佳/评分的逐张明细，进事件流供前端黑框实时展示。"""
                path = detail.get("path") or detail.get("sample")
                name = (detail.get("name") or detail.get("sample_name")
                        or (os.path.basename(path) if path else ""))
                job.event_seq += 1
                if stage == "scoring":
                    _remember_scoring_result(job, detail, seq=job.event_seq)
                job.recent_events.append({
                    "seq": job.event_seq,
                    "kind": "ai",
                    "ai_stage": stage,
                    "engine": "tycoon",
                    "name": name,
                    "path": path,
                    "ok": True,
                    "reject": False,
                    "ai": detail,
                    "signals": [],
                    "group_paths": list(detail.get("group_paths") or []),
                    "batch_paths": list(detail.get("batch_paths") or []),
                    "groups": [list(g) for g in (detail.get("groups") or [])],
                    "verdict": "",
                })
                if len(job.recent_events) > 80:
                    job.recent_events = job.recent_events[-80:]

            def _ai_progress(stage, done, total, label, detail=None):
                task_statistics.activity(getattr(job, "statistics_run", None), not control.paused,
                    phase="scoring" if job.ai_stage == "scoring" and stage in {"grouping", "picking"} else stage)
                if stage == "scoring" and detail and detail.get("path"):
                    task_statistics.photo(job_id, detail["path"], detail)
                if _cancel_check() or job.status == "cancelled":
                    raise tycoon_pipeline.TycoonCancel()
                if not control.paused:
                    job.status = "grouping"
                if detail and detail.get("replace_scoring_snapshot"):
                    job.score_events = {}
                    job.scoring_snapshot_seq = job.event_seq
                    job.ai_run_baseline = int(done)
                    job.ai_stage_started = time.time()
                    job.scoring_snapshot_id = uuid.uuid4().hex
                if detail and isinstance(detail.get("scoring_progress"), dict):
                    job.scoring_progress = detail["scoring_progress"]
                for record in (detail or {}).get("restored_scores", []):
                    _remember_scoring_result(job, record)
                _remember_grouping_display(job, stage, done, total, label, detail)
                # 选优与评分并行，迟到的选优进度不能把界面切回旧阶段。
                if job.ai_stage == "scoring" and stage in {"picking", "grouping"}:
                    job.label = f"继续照片评分 · 后台{label}"
                    if detail and not detail.get("progress_only"):
                        _ai_detail_event(stage, detail)
                    return
                # AI 子进度单独记录，不覆盖照片计数（已过目/总张数）
                if job.ai_stage != stage:
                    job.ai_stage = stage
                    job.ai_stage_started = time.time()
                job.ai_done = int(done)
                job.ai_total = max(int(total), 1)
                if detail:
                    job.ai_batch_done = int(detail.get("batch", job.ai_batch_done) or job.ai_batch_done)
                    job.ai_batch_total = int(detail.get("total_batches", job.ai_batch_total) or job.ai_batch_total)
                if not control.paused:
                    job.source_offline = not Path(folder).is_dir()
                    job.label = label + (" · 磁盘离线，缓存分析中" if job.source_offline else "")
                if detail and not detail.get("progress_only"):
                    _ai_detail_event(stage, detail)

            checkpoint_config = _checkpoint_config_for_job(job)
            loaded_checkpoint = None if job.restart_requested else load_ai_checkpoint(
                folder, checkpoint_config, checkpoint_infos, job_id=job.resume_checkpoint_id, source_config=job.resume_source_config)
            if (job.resume_checkpoint_id and not job.restart_requested and loaded_checkpoint is None
                    and (job.ai_stage or job.checkpoint_completed)):
                raise RuntimeError("断点与当前照片不兼容，请返回首页确认是否重新分析")
            checkpoint = loaded_checkpoint or {
                "groups": {}, "picks": {}, "scores": {}, "score_batches": {}
            }
            checkpoint["v42_input_count"] = max(checkpoint.get("v42_input_count", 0), len(job.input_manifest or checkpoint_infos))
            if job.restart_requested:
                checkpoint["fresh_evaluation"] = True
            elif job.resume_checkpoint_id:
                checkpoint["resume_successful_stages"] = True
                _restore_scoring_progress(job, checkpoint)
            checkpoint_lock = threading.RLock()
            last_checkpoint = {"at": 0.0, "completed": 0}

            def _save_checkpoint(stage="", force=False, status="running", error=None):
                now = time.time()
                with checkpoint_lock:
                    completed, unit = checkpoint_progress(checkpoint, stage)
                    if not force and now - last_checkpoint["at"] < AUTOSAVE_INTERVAL_SECONDS and not (
                            len(infos) > AUTOSAVE_LARGE_INPUTS and completed > last_checkpoint["completed"]):
                        return
                    save_ai_checkpoint(folder, checkpoint_config, checkpoint_infos, checkpoint,
                                       job_id=job_id, status=status, stage=stage, error=error)
                    last_checkpoint.update(at=now, completed=completed)
                    job.autosave_status = "已保存" if status == "running" else status
                    job.autosave_at = now
                    job.checkpoint_stage = stage
                    job.checkpoint_completed = completed
                    job.checkpoint_unit = unit

            def _checkpoint_cb(stage, value):
                task_statistics.checkpoint(job_id, stage, value)
                with checkpoint_lock:
                    new_layout = stage == "local_groups" and value.keys() != checkpoint.get(stage, {}).keys()
                    checkpoint[stage] = copy.deepcopy(value)
                _save_checkpoint(job.ai_stage if stage in {"group_rejections", "content_policy"} else stage,
                    force=new_layout or stage in {"groups", "group_reviews", "grouping_result", "group_rejections", "content_policy", "picks", "v42_stages"})

            def _checkpoint_batch(values):
                with checkpoint_lock:
                    checkpoint.update(copy.deepcopy(values))
                for stage, value in values.items():
                    task_statistics.checkpoint(job_id, stage, value)
                _save_checkpoint("v42_stages", force=True)
            _checkpoint_cb.batch = _checkpoint_batch

            checkpoint_writer = _save_checkpoint
            for statistics_stage in ("scores", "score_batches", "v42_stages"):
                task_statistics.checkpoint(job_id, statistics_stage, checkpoint.get(statistics_stage), baseline=True)
            job.restart_requested = False
            _save_checkpoint("scoring" if job.ai_stage == "scoring" else "started", force=True)
            infos = [i for i in infos if i.path not in job.pending_sources]
            try:
                from pic_selecter import hybrid_pipeline
                pipeline = hybrid_pipeline.run if job.pipeline_version else tycoon_pipeline.run_tycoon_pipeline
                ai_groups = pipeline(
                    infos, model=llm_model,
                    strength=(score_profile or prescreen_strength or "standard"),
                    progress_cb=_ai_progress, cancel_check=_cancel_check,
                    score_workers=None,
                    group_strictness=group_strictness,
                    raw_relax=raw_relax,
                    genre_hint=genre_hint if genre_hint not in ("auto", "") else "",
                    score_granularity=score_granularity,
                    score_scope=score_scope, score_image_side=score_image_side, control=control,
                    checkpoint=checkpoint, checkpoint_cb=_checkpoint_cb,
                    **({"config": job.selection_config} if job.pipeline_version else {}),
                    **({"local_finished": lambda: PART_QUEUE.local_finished(job_id)} if job.project_id and job.pipeline_version else {}),
                )
                llm_model = control.model
            except (tycoon_pipeline.TycoonCancel, TaskStopped):
                raise CancelledError()
            if _cancel_check() or job.status == "cancelled":
                raise CancelledError()

            if job.pending_sources:
                job.status = "interrupted"
                job.source_offline = not Path(folder).is_dir()
                job.label = f"缓存照片已分析并保存 · {len(job.pending_sources)} 张等待磁盘，连接后继续任务"
                _save_checkpoint("waiting_source", True, "等待磁盘")
                save_jobs_registry(force=True)
                return

            sess = build_tycoon_ai_session(
                folder, dry_run, mode, infos, ai_groups,
                threshold_near, threshold_far, near_seconds,
                prescreen_strength, llm_model,
                file_types=picked_types, prefer_preview=prefer_preview,
                job_id=job_id, score_scope=score_scope,
                photo_items=list(job.photo_items or []),
            )
            with _state_lock():
                SESSIONS[job_id] = sess
                INFOS_BY_JOB[job_id] = infos
                with _SWITCH_LOCK:
                    if ACTIVE_JOB == job_id:
                        LAST_INFOS = infos
                        SESSION = sess
            # 土豪 AI 分组/评分完成但尚未复核：停在「待复核」，任务面板据此显示琥珀色，
            # 等用户在复核页全部接受 / 打完擂台后由 _sync_terminal_status 转为 done。
            job.status = "done(ai-review)"
            n_multi = sum(1 for gg in ai_groups if len(gg.get("images", [])) > 1)
            job.label = f"AI 完成：{len(sess.groups)} 组（{n_multi} 个重复组），等待复核"
            blocked = {p for gg in ai_groups for p, sc in gg.get("scores", {}).items()
                       if sc.get("error_kind") == "content_rejected"}
            if blocked:
                scored = sum(not _score_requires_review(sc) for gg in ai_groups for sc in gg.get("scores", {}).values())
                job.label = f"AI 部分完成：有效评分 {scored} 张 · {len(blocked)} 张审核相关待人工处理"
            job.done = job.total = n_photos
            job.scan_done = job.scan_total = n_photos
            job.ai_done = job.ai_total = max(job.ai_total, 1)
            job.finished_at = time.time()
            if checkpoint_writer:
                checkpoint_writer("completed", True, "已完成")
            if jlog:
                jlog.footer(
                    status="done(ai-review)",
                    extra={"groups": len(sess.groups),
                           "multi": n_multi, "label": job.label},
                )
            save_jobs_registry(force=True)
            return

        if job.pipeline_version:
            from pic_selecter import selection
            for index, info in enumerate(infos):
                if _cancel_check():
                    raise CancelledError()
                selection.enrich(info, job.selection_config, expert=engine == "expert")
                _job_progress(index+1, len(infos), "本地技术与推荐测量")
        if prescreen_enabled:
            rejected, reasons = _prescreen_rejections(infos)
            # 落总结到 log.txt：每个 reject 一行，便于复盘
            from collections import Counter
            reason_counts = Counter(reasons.values())
            logger.info(
                f"[{engine}] 初筛汇总：共 {len(infos)} 张，自动 reject {len(rejected)} 张"
            )
            for r, n in reason_counts.most_common():
                logger.info(f"[{engine}]   · {r}: {n} 张")
            sess = build_prescreen_session_from_infos(
                folder, dry_run, mode, infos,
                threshold_near, threshold_far, near_seconds,
                prescreen_enabled, prescreen_strength, engine=engine,
                file_types=picked_types, prefer_preview=prefer_preview,
                job_id=job_id,
            )
            sess.llm_model = llm_model
            sess.pipeline_version=job.pipeline_version
            sess.selection_config=copy.deepcopy(job.selection_config)
            save_state(sess)
            if _cancel_check() or job.status == "cancelled":
                raise CancelledError()
            with _state_lock():
                SESSIONS[job_id] = sess
                INFOS_BY_JOB[job_id] = infos
                with _SWITCH_LOCK:
                    if ACTIVE_JOB == job_id:
                        LAST_INFOS = infos
                        SESSION = sess
            job.status = "done"
            if rejected:
                job.label = f"初筛出 {len(rejected)} 张失败照片，等待复核"
            else:
                job.label = f"扫描 {len(infos)} 张，未发现失败照片"
            job.done = job.total = len(infos)
            job.finished_at = time.time()
            if jlog:
                jlog.footer(
                    status="done(prescreen)",
                    extra={
                        "total_images": len(infos),
                        "prescreen_rejected": len(rejected),
                        "label": job.label,
                    },
                )
            return

        job.status = "grouping"
        job.label = "构建分组..."
        raw_groups = group_infos(
            infos,
            threshold_near=threshold_near,
            threshold_far=threshold_far,
            near_seconds=near_seconds,
            engine=engine,
            **({"strictness": job.selection_config["strictness"], "selection_config": job.selection_config,
                "cancel_check": _cancel_check} if job.pipeline_version else {}),
        )
        sess = build_session_from_groups(
            folder, dry_run, mode, raw_groups, infos,
            threshold_near, threshold_far, near_seconds,
            prescreen_enabled=False,
            prescreen_strength=prescreen_strength,
            engine=engine,
            file_types=picked_types,
            prefer_preview=prefer_preview,
            job_id=job_id,
        )
        sess.llm_model = llm_model
        sess.pipeline_version = job.pipeline_version
        sess.selection_config = copy.deepcopy(job.selection_config)
        if job.pipeline_version:
            _local_recommendations(sess,raw_groups,job.selection_config,_cancel_check)
        sess.runtime = _normalize_runtime(os.environ.get("PIC_SELECTER_RUNTIME"))
        sess.prescreen_enabled = prescreen_enabled
        sess.prescreen_strength = prescreen_strength
        sess.prescreen_reviewed = True
        save_state(sess)
        if _cancel_check() or job.status == "cancelled":
            raise CancelledError()
        with _state_lock():
            SESSIONS[job_id] = sess
            INFOS_BY_JOB[job_id] = infos
            with _SWITCH_LOCK:
                if ACTIVE_JOB == job_id:
                    LAST_INFOS = infos
                    SESSION = sess
        job.status = "done"
        if skipped:
            job.label = f"共 {len(sess.groups)} 组（跳过 {len(skipped)} 张无法读取）"
        else:
            job.label = f"共 {len(sess.groups)} 组"
        job.done = job.total = len(sess.groups)
        job.finished_at = time.time()
        if jlog:
            jlog.footer(
                status="done",
                extra={
                    "groups": len(sess.groups),
                    "skipped": len(skipped),
                    "label": job.label,
                },
            )
    except CancelledError:
        if checkpoint_writer:
            try:
                checkpoint_writer(job.ai_stage or "cancelled", True, "已取消")
            except Exception:
                job.autosave_status = "保存失败"
                logger.exception("取消后保存断点失败")
        # 状态可能已由 api_cancel_job 提前置位
        if job.status != "cancelled":
            job.status = "cancelled"
            job.label = "已取消"
            job.finished_at = time.time()
        logger.info("job cancelled")
        if jlog: jlog.footer(status="cancelled")
        save_jobs_registry(force=True)
    except Exception as e:
        if job.cancel_requested:
            job.status, job.label = "cancelled", "已取消"
            if checkpoint_writer:
                try:
                    checkpoint_writer(job.ai_stage, True, "已取消")
                except Exception:
                    job.autosave_status = "保存失败"
                    logger.exception("取消后保存断点失败")
            return
        logger.exception("job error")
        job.status = "error"
        job.error = str(e)
        job.label = "任务出错，可检查断点后继续"
        if checkpoint_writer:
            try:
                checkpoint_writer("failed", True, "失败", str(e))
            except Exception:
                job.autosave_status = "保存失败"
                job.label = "任务出错，断点保存失败，请检查磁盘"
                logger.exception("任务失败后保存断点失败；保留原始错误")
        from pic_selecter.llm_judge import LLMJudgeError, request_error_kind
        job.api_error = isinstance(e, LLMJudgeError)
        job.api_error_kind = request_error_kind(e) if job.api_error else ""
        if job.api_error_kind == "api_configuration":
            job.label = "API 配置需要检查，断点已保存"
        job.finished_at = time.time()
        if jlog: jlog.footer(status="error", error=str(e))
        save_jobs_registry(force=True)
    finally:
        _close_job_log(job_id)
        task_statistics.activity(getattr(job, "statistics_run", None), False, end=True)
        if job.cancel_requested:
            job.status = "part-paused" if job.part_hold else "cancelled"
            job.label = ("已暂停" if job.part_hold else "已取消") if job.autosave_status != "保存失败" else "断点保存失败，请检查磁盘"
            job.finished_at = job.finished_at or time.time()
        job.worker_active = False
        _repair_terminal_job(job)
        # 控制器回调会闭包引用完整断点；线程退出后不再需要。
        _release_job_control(job)
        save_jobs_registry(force=True)
        llm_judge.reset_task_config(config_token)
        model_resources.close()
        _release_idle_memory()
        PART_QUEUE.finished(job_id)
        _bind_thread_job(None)


def _llm_config_for_job(job: JobState) -> dict:
    from pic_selecter import llm_judge
    if job.llm_pool:
        from pic_selecter import provider_pool
        return provider_pool.current()
    if not job.llm_provider or not job.llm_base_url:
        current = llm_judge.active_config()
        model = str(job.llm_model or "").lower()
        old_provider = ("zhipu" if model.startswith("glm-") else
                        "ark" if model.startswith(("doubao", "seed")) else None)
        if old_provider and current["provider"] != old_provider:
            current = {"provider": old_provider, "base_url": llm_config.PROVIDERS[old_provider]["base_url"],
                       "api_key": llm_config.get_key(old_provider)}
        job.llm_provider = current["provider"]
        job.llm_base_url = current["base_url"]
        job.llm_api_key = current.get("api_key", "")
    key = job.llm_api_key
    if not key:
        # 重启后按原服务商找密钥，避免把新服务商的 Key 发给旧端点。
        current = llm_judge.active_config()
        if job.llm_provider == current["provider"] and job.llm_base_url == current["base_url"]:
            key = current.get("api_key", "")
        else:
            key = llm_config.get_key(job.llm_provider, job.llm_base_url)
        job.llm_api_key = key
    return {"provider": job.llm_provider, "base_url": job.llm_base_url, "api_key": key, "model": job.llm_model}


# ---------------- API ----------------

@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/ark_key", methods=["GET"])
@app.route("/api/llm_config", methods=["GET"])
def api_ark_key_status():
    """返回 Ark API Key 当前状态——给 UI 决定显示"已配置/未配置"。"""
    state = llm_config.public_state()
    return jsonify({**state, "masked": "已配置" if state["configured"] else None})


def _submitted_llm_config(data):
    """解析草稿，不改当前配置，也不向其他地址借用密钥。"""
    if not isinstance(data, dict):
        raise ValueError("配置必须是 JSON 对象")
    current = llm_config.load_config()
    raw_url, raw_key, model = data.get("base_url", ""), data.get("key", ""), data.get("model", "")
    if not all(isinstance(value, str) for value in (raw_url, raw_key, model)):
        raise ValueError("Base URL、Key 和模型 ID 必须是字符串")
    provider = data.get("provider", "auto" if raw_url else current["provider"])
    if not isinstance(provider, str) or provider not in {*llm_config.PROVIDERS, "auto"}:
        raise ValueError("请选择有效服务商")
    normalized = llm_config.normalize_base_url(raw_url)
    if provider == "auto":
        if not normalized:
            raise ValueError("请填写接口网址")
        provider = llm_config.detect_provider(normalized)
    base_url = normalized if provider == "custom" else llm_config.PROVIDERS[provider]["base_url"]
    from urllib.parse import urlparse
    preset = urlparse(base_url)
    if normalized and provider != "custom" and normalized.rstrip("/") not in {base_url, f"{preset.scheme}://{preset.netloc}"}:
        raise ValueError("服务商与接口网址不一致，请使用自动识别或自定义接口")
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("请输入有效的 http(s) Base URL（不包含密码、查询参数或片段）")
    key = raw_key.strip()
    connection_id = data.get("connection_id")
    if connection_id:
        from pic_selecter import provider_pool
        saved = provider_pool.get(connection_id)
        if saved is None:
            raise ValueError("供应商不存在，请刷新列表")
        if not key and saved["base_url"] == base_url:
            key = saved["api_key"]
        if not key:
            raise ValueError("修改接口网址时请重新填写对应的API Key")
    same_endpoint = provider == current["provider"] and base_url == current["base_url"]
    if not key and (provider != "custom" or same_endpoint):
        key = llm_config.get_key(provider, base_url)
        if not key and same_endpoint:
            key = os.getenv("ARK_API_KEY", "").strip()
    if not key:
        raise ValueError("请填写 API Key / token")
    return {"provider": provider, "base_url": base_url, "api_key": key}, model.strip()


@app.route("/api/providers", methods=["GET", "POST"])
@app.route("/api/providers/<ident>", methods=["PATCH", "DELETE"])
def api_providers(ident=None):
    from pic_selecter import provider_pool, llm_judge
    config = {}
    try:
        if request.method == "GET":
            return jsonify(connections=provider_pool.public())
        if request.method == "DELETE":
            provider_pool.delete(ident)
        else:
            data = request.get_json(force=True)
            if not isinstance(data, dict):
                raise ValueError("供应商配置必须为对象")
            if ident:
                data["id"] = ident
            if ident and data.get("action") == "copy":
                copied = provider_pool.copy_config(ident)
                return jsonify(ok=True, id=copied, connections=provider_pool.public())
            if data.get("action") == "retry":
                row = provider_pool.get(data.get("id"))
                if row is None:
                    raise ValueError("供应商不存在，请刷新列表")
                provider_pool.retry(row)
                return jsonify(ok=True,id=row["id"],connections=provider_pool.public())
            models = None
            if "base_url" in data or "key" in data:
                if not data.get("id") and not str(data.get("key") or "").strip():
                    raise ValueError("新供应商需要填写独立的API Key")
                draft = {**data, "connection_id": data.get("id")}
                config, selected = _submitted_llm_config(draft)
                if not selected:
                    raise ValueError("请选择模型或手动填写模型ID")
                try:
                    models = _submitted_models(config)
                except llm_judge.ModelCatalogUnavailable:
                    models = []
                # 手动模型不依赖目录完整性；明确不支持图片的条目仍需先测试。
                if any(m["id"] == selected and m.get("vision") == "unsupported" for m in models):
                    raise ValueError("该模型目录声明不支持图片，请先进行图片测试")
                config["model"] = selected
                ident = provider_pool.save(data, config=config, models=models)
            else:
                ident = provider_pool.save(data)
        return jsonify(ok=True, id=ident, connections=provider_pool.public())
    except Exception as exc:
        detail = llm_judge.safe_error(exc)
        if config.get("api_key"):
            detail = detail.replace(config["api_key"], "[密钥已隐藏]")
        return jsonify(error=detail), 400


def _submitted_models(config, *, force=False):
    from pic_selecter import llm_judge
    token = llm_judge.set_thread_config(config)
    try:
        if config["provider"] == "openrouter":
            # /models 为公开目录；/key 才能验证用户提交的凭据。
            llm_judge._client().get("/key", cast_to=dict)
        return llm_judge.list_models(force=force, include_all=True)
    finally:
        llm_judge.reset_thread_config(token)


@app.route("/api/llm_discover", methods=["POST"])
def api_llm_discover():
    from pic_selecter import llm_judge
    config = {}
    try:
        config, selected = _submitted_llm_config(request.get_json(force=True))
        models = _submitted_models(config, force=True)
    except llm_judge.ModelCatalogUnavailable as exc:
        return jsonify({"ok": True, "provider": config["provider"], "base_url": config["base_url"],
                        "models": [], "manual": True, "model": "", "notice": str(exc)})
    except Exception as exc:
        detail = llm_judge.safe_error(exc)
        if config.get("api_key"):
            detail = detail.replace(config["api_key"], "[密钥已隐藏]")
        return jsonify({"error": detail}), 400
    current = llm_config.load_config()
    available = {m["id"] for m in models if m.get("vision") != "unsupported"}
    if not selected and config["base_url"] == current["base_url"]:
        selected = current.get("model", "")
    if selected not in available:
        preferred = llm_config.PROVIDERS[config["provider"]]["default_model"]
        supported = [m["id"] for m in models if m.get("vision") == "supported"]
        selected = preferred if preferred in supported else next(iter(supported), "")
    return jsonify({"ok": True, "provider": config["provider"], "base_url": config["base_url"],
                    "models": models, "manual": not models, "model": selected,
                    "notice": "目录不代表调用权限；图片能力待验证的模型需选择后测试。"})


@app.route("/api/ark_key", methods=["POST"])
@app.route("/api/llm_config", methods=["POST"])
def api_ark_key_set():
    """使用已发现目录验证选择，成功后原子保存；失败保留旧配置。"""
    from pic_selecter import llm_judge
    config = {}
    try:
        config, selected = _submitted_llm_config(request.get_json(force=True))
        try:
            models = _submitted_models(config)
        except llm_judge.ModelCatalogUnavailable:
            if not selected:
                raise ValueError("接口未提供模型目录，请手动填写模型 ID")
            models = []
        if not models and not selected:
            raise ValueError("接口没有返回模型，请手动填写模型 ID")
        available = {item["id"] for item in models if item.get("vision") != "unsupported"}
        if selected and models and selected not in available:
            if any(item["id"] == selected for item in models):
                raise ValueError("目录声明所选模型不支持图片输入或文字输出；若目录有误，请先点击测试图片支持，通过后再保存")
            raise ValueError("所选模型不在可用照片模型目录中，请重新选择")
        if models and not available:
            raise ValueError("目录内没有支持照片评分或能力待验证的模型")
    except Exception as exc:
        detail = llm_judge.safe_error(exc)
        if config.get("api_key"):
            detail = detail.replace(config["api_key"], "[密钥已隐藏]")
        return jsonify({"error": f"验证失败：{detail}"}), 400
    provider, base_url, key = config["provider"], config["base_url"], config["api_key"]
    preferred = llm_config.PROVIDERS[provider]["default_model"]
    if not selected:
        current = llm_config.load_config()
        previous = current.get("model") if current["base_url"] == base_url else None
        selected = previous if previous in available else preferred if preferred in available else next(item["id"] for item in models if item["id"] in available)
    try:
        with llm_config.CONFIG_LOCK:
            llm_config.persist(provider, base_url, key, selected, models=models)
            os.environ["PIC_SELECTER_LLM_PROVIDER"] = provider
            os.environ["ARK_BASE_URL"] = base_url
            os.environ["ARK_API_KEY"] = key
    except OSError as e:
        return jsonify({"error": f"保存配置失败：{llm_judge.safe_error(e)}"}), 500
    logger.info("LLM 配置已更新：provider=%s，%d 个视觉模型", provider, len(models))
    manual_model = llm_judge._with_image_probes([{"id": selected, "vision": "unknown", "source": "manual",
        "label_base": f"{selected} · 手动配置"}], config)[0] if not models else None
    return jsonify({"ok": True, "masked": "已配置", "model_count": len(models),
                    "provider": provider, "base_url": base_url, "model": selected,
                    "models": models, "manual": not models, "model_info": manual_model})


@app.route("/api/llm_probe", methods=["POST"])
def api_llm_probe():
    """显式测试随机色块，只记录图片实测能力，不更改 Key 或默认配置。"""
    from pic_selecter import llm_judge
    config, token = {}, None
    try:
        data = request.get_json(force=True)
        if not isinstance(data, dict):
            raise ValueError("配置必须是 JSON 对象")
        if "job_id" in data:
            job_id = data["job_id"]
            if not isinstance(job_id, str) or job_id not in JOBS:
                raise ValueError("任务不存在，请刷新任务列表")
            config = _llm_config_for_job(JOBS[job_id])
            model = data.get("model", "")
            if not config.get("api_key"):
                raise ValueError("原任务未找到 API Key，请先配置")
        else:
            config, model = _submitted_llm_config(data)
        if not isinstance(model, str) or not model.strip() or len(model) > 256:
            raise ValueError("请填写有效模型 ID（不超过 256 字符）")
        model = model.strip()
        if any(char.isspace() or ord(char) < 32 for char in model):
            raise ValueError("模型 ID 不能包含空白或控制字符")
        import random
        colors = random.choices(["red", "blue", "green", "yellow", "black", "white"], k=6)
        with Image.new("RGB", (300, 200)) as image:
            for index, color in enumerate(colors):
                x, y = index % 3 * 100, index // 3 * 100
                image.paste(color, (x, y, x + 100, y + 100))
            data_url, _, _ = llm_judge._image_to_data_url(image)
        token = llm_judge.set_thread_config(config)
        messages = [{"role": "user", "content": [
            {"type": "text", "text": '识别图片中2行3列色块的颜色，按从上到下、每行从左到右排列。仅返回 JSON：{"colors":[六个颜色英文名]}。颜色名限 red/blue/green/yellow/black/white。'},
            {"type": "image_url", "image_url": {"url": data_url}}]}]
        response = llm_judge._chat_once_request(llm_judge._client(), model, messages,
            base_max_tokens=1024, request_timeout=45, task_type="model_probe", defer_rate_limit=True)
        content = response.choices[0].message.content or ""
        if getattr(response.choices[0], "finish_reason", None) in {"length", "max_tokens"}:
            raise ValueError("响应达到输出上限，尚未验证图片能力；可切换模型后重试")
        result = llm_judge._parse_json_line(content)
        if not isinstance(result, dict) or result.get("colors") != colors:
            raise ValueError("测试图识别或 JSON 输出不符合要求，尚未验证图片能力")
        llm_config.record_image_probe(config, model)
        model_info = llm_judge._with_image_probes([{"id": model}], config)[0]
        return jsonify({"ok": True, "model": model, "verified": "image_json_probe", "model_info": model_info})
    except Exception as exc:
        detail = llm_judge.safe_error(exc)
        if config.get("api_key"):
            detail = detail.replace(config["api_key"], "[密钥已隐藏]")
        return jsonify({"error": detail}), 400
    finally:
        if token is not None:
            llm_judge.reset_thread_config(token)


@app.route("/api/ark_key", methods=["DELETE"])
@app.route("/api/llm_config", methods=["DELETE"])
def api_ark_key_clear():
    """清除 API Key：删本地文件 + 从 os.environ 移除。"""
    data = request.get_json(silent=True)
    if data is not None and not isinstance(data, dict):
        return jsonify({"error": "配置必须是 JSON 对象"}), 400
    provider = (data or {}).get("provider") or llm_config.load_config()["provider"]
    if not isinstance(provider, str) or provider not in llm_config.PROVIDERS:
        return jsonify({"error": "请选择有效服务商"}), 400
    try:
        llm_config.save_key(provider, "", llm_config.load_config()["base_url"])
    except OSError as e:
        return jsonify({"error": f"清除 Key 失败：{e}"}), 500
    if provider == llm_config.load_config()["provider"]:
        os.environ.pop("ARK_API_KEY", None)
    return jsonify({"ok": True})


@app.route("/api/llm_models", methods=["GET"])
def api_llm_models():
    """土豪模式：列出 Ark 上可用的 Seed 系列视觉模型，供前端 select。"""
    from pic_selecter import llm_judge
    job_id = request.args.get("job_id", "")
    job = JOBS.get(job_id) if job_id else None
    if job_id and job is None:
        return jsonify({"error": "任务不存在", "models": []}), 404
    config = _llm_config_for_job(job) if job else llm_judge.active_config()
    if not config.get("api_key"):
        return jsonify({"error": "未配置 API Key，请在模型设置中配置", "models": []}), 412
    token = llm_judge.set_thread_config(config)
    try:
        models = llm_judge.list_models(force=request.args.get("refresh") == "1")
        model = job.llm_model if job else llm_config.load_config().get("model")
        if not models and model:
            catalog = llm_judge.list_models(include_all=True)
            if not catalog:
                models = [{"id": model, "label": f"{model} · 手动配置，图片能力待验证", "vision": "unknown", "source": "manual"}]
    except llm_judge.ModelCatalogUnavailable as exc:
        model = job.llm_model if job else llm_config.load_config().get("model")
        if not model:
            return jsonify({"error": str(exc), "models": []}), 502
        models = [{"id": model, "label": f"{model} · 手动配置，图片能力待验证", "vision": "unknown", "source": "manual"}]
    except Exception as e:
        return jsonify({"error": llm_judge.safe_error(e), "models": []}), 502
    finally:
        llm_judge.reset_thread_config(token)
    if any(item.get("source") == "manual" for item in models):
        models = llm_judge._with_image_probes(models, config)
    saved = llm_config.load_config()
    return jsonify({"models": models, "provider": config["provider"],
                    "base_url": config["base_url"], "model": saved.get("model", "")})


@app.route("/api/job_log", methods=["GET"])
def api_job_log():
    """列出当前 SESSION 文件夹下所有 per-job 日志，按时间倒序。
    带 ?name=... 时直接返回那个文件的内容。"""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    jobs_dir = pic_dir(SESSION.folder) / "jobs"
    if not jobs_dir.exists():
        return jsonify({"logs": []})

    name = request.args.get("name", "").strip()
    if name:
        # 安全：只接受 jobs/ 目录里的简单文件名
        if "/" in name or ".." in name or not name.endswith(".log"):
            return jsonify({"error": "非法文件名"}), 400
        target = jobs_dir / name
        if not target.exists():
            return jsonify({"error": "文件不存在"}), 404
        try:
            content = target.read_text(encoding="utf-8")
        except OSError as e:
            return jsonify({"error": str(e)}), 500
        return Response(content, mimetype="text/plain; charset=utf-8")

    files = sorted(jobs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    return jsonify({
        "logs": [
            {
                "name": f.name,
                "size": f.stat().st_size,
                "mtime": f.stat().st_mtime,
            } for f in files[:50]
        ],
    })


@app.route("/api/llm_concurrency", methods=["GET"])
def api_llm_concurrency():
    """诊断：返回当前自适应限速器允许的并发数。
    任务跑的时候可以轮询这个看 limiter 有没有因为 429 被压低。"""
    JOB = _task_view("JOB", globals()["JOB"])
    try:
        from pic_selecter import llm_judge
        model = request.args.get("model") or (JOB.llm_model if JOB else None)
        task_type = request.args.get("task_type", "scoring")
        return jsonify({"limit": llm_judge.current_concurrency(model, task_type),
                        "model": model, "task_type": task_type})
    except Exception as e:
        return jsonify({"error": str(e), "limit": None}), 500


def _launch_part(job):
    args = (
        job.job_id, job.folder, job.dry_run, job.mode, False,
        job.threshold_near, job.threshold_far, job.near_seconds,
        job.prescreen_enabled, job.prescreen_strength, job.face_aware, job.engine,
        job.llm_model, list(job.file_types), job.prefer_preview,
        job.group_strictness, job.score_profile, job.raw_relax, job.genre_hint,
        job.score_granularity, job.score_scope, job.score_image_side, job.recursive,
        job.performance_profile)
    def run():
        try:
            _run_job(*args)
        except BaseException:
            logger.exception("分割任务后台异常退出：%s", job.job_id)
            job.status, job.worker_active = "error", False
            job.error = "后台处理异常退出，任务清单已保留，可继续"
            save_jobs_registry(force=True)
        finally:
            PART_QUEUE.finished(job.job_id)
            _bind_thread_job(None)
    threading.Thread(target=run, name="photo-part-"+str(job.part_index), daemon=True).start()


def _prepare_part_inputs(job):
    """Durable per-group verification; candidates never reach analysis or writeback."""
    policy = job.file_check_mode
    file_checks.bind(policy)
    candidates = job.input_candidates
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("照片准备清单缺失，请重新建立任务")
    checkpoint = _task_dir(job.folder, job.job_id) / "preparation.json"
    entries = {}
    if checkpoint.exists():
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        if saved.get("schema") != 1 or not isinstance(saved.get("entries"), dict):
            raise ValueError("照片准备断点损坏，原记录已保留，请选择重新开始")
        if saved.get("file_check_mode", "content") != policy:
            raise ValueError("照片准备断点的检查方式不一致，请新建任务")
        entries = saved["entries"]
    job.started_at = job.started_at or time.time()
    task_statistics.begin(job)
    old_failures = {row[0] for row in job.preparation_progress.get("failures", [])}
    job.skipped = [(p, reason) for p, reason in job.skipped if p not in old_failures]
    job.error = None
    job.status, job.label = "checking", "第一步 · 准备照片"
    pairing_label = "文件名配对" if policy == "filename" else "配对内容核验"
    progress = dict(phase="pairing", done=0, total=len(candidates), unit="组", path="",
                    cached=0, failures=[], label="第一步 · " + ("文件名配对" if policy == "filename" else "配对内容核验"))
    job.preparation_progress = progress
    manifest = []
    for index, candidate in enumerate(candidates):
        if _cancel_check():
            raise CancelledError()
        path, companions = candidate["path"], candidate.get("companions", [])
        current = _input_record(path, companions)
        if policy == "filename" and candidate.get("weak_identity") != current.get("weak_identity"):
            raise ValueError("照片路径、属性或伴随集合已变化，请新建任务")
        if current["size"] is None or any(c["size"] is None for c in current["companion_stats"]):
            raise OSError("原照片磁盘离线或文件无法读取，请连接后继续")
        progress.update(phase="pairing", done=index, path=path, unit="组", label="第一步 · " + ("文件名配对" if policy == "filename" else "配对内容核验"))
        job.label = f"{pairing_label} {index}/{len(candidates)} 组 · 已缓存 {progress['cached']} 张"
        entry = entries.get(path, {})
        if entry.get("source") != current or entry.get("decoder_version", 1) != image_io.DECODER_VERSION:
            pairs = grouper.verify_pair(path, companions, cancel_check=_cancel_check, file_check_mode=policy)
            verified = [_input_record(p, c) for p, c in pairs]
            if _input_record(path, companions) != current:
                raise OSError("照片在核验期间发生变化，请稍后继续")
            entry = dict(source=current, records=verified, decoder_version=image_io.DECODER_VERSION)
            entries[path] = entry
            _atomic_json_write(checkpoint, dict(schema=1, file_check_mode=policy, entries=entries))
        verified_paths = [p for record in entry.get("records", [])
                          for p in (record["path"], *record.get("companions", []))]
        if sorted(verified_paths) != sorted([path, *companions]):
            raise ValueError("照片准备断点与原清单不一致，请选择重新开始")
        for record in entry["records"]:
            if _cancel_check():
                raise CancelledError()
            progress.update(phase="cache", path=record["path"], label="第一步 · 缓存照片")
            try:
                image_io.with_cancellation(_cancel_check, lambda: photo_cache.ensure(
                    record["path"], record.get("companions", []), folder=job.folder, file_check_mode=policy))
                progress["cached"] += 1
            except (image_io.ImageDecodeError, TimeoutError) as exc:
                if _cancel_check():
                    raise CancelledError() from exc
                if _input_record(path, companions) != current:
                    raise OSError("照片在读取期间发生变化或连接中断，请连接后继续") from exc
                corrupt = (isinstance(exc, image_io.ImageDecodeError)
                           and image_io.decode_failure_kind(record["path"]) == image_io.HEADER_CORRUPT)
                # 保留原异常细节，供日志、缩略图错误和人工排查；前端显示 reason 原文
                reason = f"{image_io.HEADER_CORRUPT_REASON}（{exc}）" if corrupt else f"缓存读取失败：{exc}"
                progress["failures"].append((record["path"], reason))
                job.skipped.append((record["path"], reason))
                _job_event(Path(record["path"]).name, record["path"], None, reason)
                logger.warning("照片暂无法读取，保留记录并继续：%s · %s", record["path"], exc)
            manifest.append(record)
        entry["failures"] = {p: reason for p, reason in progress["failures"]
                             if p in {row["path"] for row in entry["records"]}}
        _atomic_json_write(checkpoint, dict(schema=1, file_check_mode=policy, entries=entries))
        progress.update(done=index+1)
        job.label = f"{pairing_label} {index+1}/{len(candidates)} 组 · 已缓存 {progress['cached']} 张"
        job.checkpoint_stage = "preparation"
        job.autosave_status, job.autosave_at = "已保存", time.time()
        save_jobs_registry()
    if _cancel_check():
        raise CancelledError()
    job.input_manifest = sorted(manifest, key=lambda row: row["path"])
    job.total = len(manifest)
    job.pairing_complete = True
    job.preparation_progress.update(phase="done", path="", label="照片准备完成")
    save_jobs_registry(force=True, strict=True)


def _launch_preparation(job):
    def run():
        _bind_thread_job(job)
        succeeded = False
        try:
            _prepare_part_inputs(job)
            succeeded = True
        except CancelledError:
            job.status = "part-paused" if job.part_hold else "cancelled"
            job.label = "已暂停 · 照片准备进度已保留" if job.part_hold else "已取消 · 可继续照片准备"
        except Exception as exc:
            logger.exception("照片准备中断：%s", job.job_id)
            job.status, job.error = "error", str(exc)
            import errno
            reason = ("storage" if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT)
                      else "access" if isinstance(exc, PermissionError)
                      else "source" if isinstance(exc, OSError)
                      else "memory" if isinstance(exc, MemoryError) else "preparation")
            job.preparation_progress["halt_reason"] = reason
            job.label = {"storage": "存储空间不足 · 释放空间后继续",
                         "access": "文件访问受限 · 检查权限后继续",
                         "source": "文件读取中断 · 检查磁盘连接后继续",
                         "memory": "可用内存不足 · 关闭其他程序后继续"}.get(reason, "照片准备中断 · 可继续")
        finally:
            job.worker_active = False
            if job.cancel_requested:
                succeeded = False
                job.status = "part-paused" if job.part_hold else "cancelled"
                job.label = "已暂停 · 照片准备进度已保留" if job.part_hold else "已取消 · 可继续照片准备"
            task_statistics.activity(getattr(job, "statistics_run", None), False, end=True)
            save_jobs_registry(force=True)
            if succeeded:
                PART_QUEUE.prepared(job.job_id)
            else:
                PART_QUEUE.finished(job.job_id)
            _bind_thread_job(None)
    threading.Thread(target=run, name="photo-prepare-"+str(job.part_index), daemon=True).start()


from pic_selecter import task_parts
PART_QUEUE = task_parts.PartQueue(JOBS, _launch_part, lambda: save_jobs_registry(force=True), prepare=_launch_preparation)
PART_QUEUE.external_busy = lambda: any(j.worker_active and j.job_id not in PART_QUEUE.running for j in list(JOBS.values()))
_PART_PLAN_SCANS = task_parts.PlanScans()


@app.route("/api/task_parts/plan", methods=["POST"])
def api_parts_plan():
    data = request.get_json(silent=True) or {}
    raw_folder = str(data.get("folder") or "").strip()
    folder = os.path.abspath(os.path.expanduser(raw_folder))
    size = data.get("part_size", 100)
    if type(size) is not int or size not in {0, 100, 150} or not raw_folder:
        return jsonify(error="请选择有效目录和分割方式"), 400
    request_id = data.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id)):
        return jsonify(error="清单请求标识无效，请重新开始"), 400
    try:
        policy = file_checks.saved(data.get("selection_config") or {}, default=file_checks.DEFAULT_MODE)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    file_types = list(grouper.normalize_file_types(data.get("file_types")))
    prefer_preview, recursive = bool(data.get("prefer_preview")), bool(data.get("recursive", True))
    defer_preparation = data.get("defer_preparation") is True
    if data.get("background") is True:
        key = (folder, tuple(file_types), prefer_preview, recursive, size, defer_preparation, policy)
        try:
            result = _PART_PLAN_SCANS.start(key, lambda cancel, progress: _build_part_plan(
                folder, size, file_types, prefer_preview, recursive, cancel, progress, defer_preparation, file_check_mode=policy), request_id=request_id)
            return jsonify(result)
        except ValueError as exc:
            return jsonify(error=str(exc)), 429
    try:
        if not Path(folder).is_dir():
            return jsonify(error="请选择有效目录和分割方式"), 400
        return jsonify(_build_part_plan(folder, size, file_types, prefer_preview, recursive, defer_preparation=defer_preparation, file_check_mode=policy))
    except OSError as exc:
        return jsonify(error="目录扫描不完整，请检查磁盘连接和读取权限后重试", kind="scan_incomplete", path=str(exc.filename or folder)), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.get("/api/task_parts/plan/<scan_id>")
def api_parts_plan_status(scan_id):
    result = _PART_PLAN_SCANS.get(scan_id)
    return (jsonify(result), 200) if result else (jsonify(error="清单检查已过期，请重新开始"), 404)


def _build_part_plan(folder, size, file_types, prefer_preview, recursive, cancel=None, progress=None, defer_preparation=False, *, file_check_mode=file_checks.DEFAULT_MODE):
    # Resolving a disconnected network path can block; keep it off the HTTP thread.
    folder = str(Path(folder).resolve())
    if not Path(folder).is_dir():
        raise ValueError("照片目录不可用")
    def cancelled():
        return bool((cancel and cancel()) or _CACHE_CLEANING or
                    (_DATA_SWITCH_TOKEN and time.monotonic() < _DATA_SWITCH_UNTIL))
    pairs = grouper.scan_folder(folder, file_types=file_types, prefer_preview=prefer_preview, recursive=recursive,
                                cancel_check=cancelled, on_progress=progress, verify_companions=not defer_preparation, file_check_mode=file_check_mode)
    with file_checks.attribute_scope():
        records = [_input_record(p, c, file_check_mode=file_check_mode) for p, c in pairs]
    parts = task_parts.partition(records, size)
    plan_id = uuid.uuid4().hex
    plan = dict(file_check_mode=file_check_mode, selection_config={"file_check_mode": file_check_mode}, folder=folder, file_types=file_types, prefer_preview=prefer_preview, recursive=recursive,
                part_size=size, parts=parts, created_at=time.time(), preparation_pending=defer_preparation)
    with _CACHE_LOCK:
        if cancelled():
            raise CancelledError()
        _atomic_json_write(DATA / "part_plans" / (plan_id+".json"), plan)
    return dict(plan_id=plan_id, file_check_mode=file_check_mode, selection_config={"file_check_mode": file_check_mode}, folder=folder, count=len(records),
                parts=[dict(index=i, count=len(p), previews=_part_previews(folder, p))
                       for i, p in enumerate(parts, 1)], part_size=size, preparation_pending=defer_preparation)


def _part_previews(folder, records, limit=3, job_id=None):
    # Reuse the bounded, signed landing preview route; planning never decodes images.
    return [dict(name=Path(item["path"]).name, url="/api/folder_preview?token=" +
                 _FOLDER_PREVIEW_SIGNER.dumps({"folder": folder, "path": item["path"], "job_id": job_id}))
            for item in records[:limit]]


def _validated_part_plan(data, folder, file_types, prefer_preview, recursive):
    token = data.get("part_plan_id")
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
        raise ValueError("分割清单无效，请重新选择目录")
    plan = json.loads((DATA / "part_plans" / (token+".json")).read_text())
    if (plan["folder"] != folder or set(plan["file_types"]) != set(file_types)
            or plan["prefer_preview"] != prefer_preview or plan["recursive"] != recursive):
        raise ValueError("照片范围已改变，请重新确认分割")
    policy = file_checks.saved(data.get("selection_config") or {}, default=file_checks.DEFAULT_MODE)
    if plan.get("file_check_mode", "content") != policy:
        raise ValueError("检查方式已改变，请重新建立清单和新任务")
    with file_checks.attribute_scope():
        for part in plan["parts"]:
            for item in part:
                current = _input_record(item["path"], item.get("companions", []), file_check_mode=policy)
                if any(current[k] != item[k] for k in ("size", "mtime_ns", "companion_stats", *(("weak_identity",) if policy == "filename" else ()))):
                    raise ValueError("照片已改变或磁盘已断开，请重新确认分割")
    return plan


@app.route("/api/task_parts/control", methods=["POST"])
def api_parts_control():
    data = request.get_json(silent=True) or {}
    project = data.get("project_id")
    action = data.get("action")
    children = sorted((j for j in JOBS.values() if project and j.project_id == project), key=lambda j: j.part_index)
    if not children or action not in {"pause", "continue"}:
        return jsonify(error="任务项目或操作无效"), 400
    if action == "pause":
        for job in children:
            if job.status == "queued" or job.worker_active:
                job.part_hold, job.cancel_requested = True, True
                if job.request_control:
                    job.request_control.cancel()
                if not job.worker_active:
                    job.status = "part-paused"
                job.label = "正在保存断点…" if job.worker_active else "已暂停"
    else:
        held = [j for j in children if j.part_hold]
        if any(j.worker_active for j in held):
            return jsonify(error="正在保存断点，请稍后继续"), 409
        plans = [(j, _resume_plan(j)) for j in held]
        for job, plan in plans:
            if not plan["can_resume"]:
                return jsonify(error=plan["reason"]), 409
        for job, plan in plans:
            job.cancel_requested = job.part_hold = False
            job.error, job.finished_at = None, 0
            job.request_control = None
            job.resume_checkpoint_id = job.job_id
            if plan.get("saved") is not None:
                state = plan["saved"]
                SESSIONS[job.job_id] = state
                job.status = "done"
                _sync_session_phase(job, state)
                continue
            PART_QUEUE.enqueue(job)
    save_jobs_registry(force=True)
    return jsonify(ok=True)


@app.post("/api/archive/preview")
def api_archive_preview():
    data = request.get_json(silent=True) or {}
    try:
        if not isinstance(data, dict) or not isinstance(data.get("folder"), str) or not data["folder"].strip():
            raise ValueError("请选择原照片目录")
        folder = str(Path(data["folder"]).expanduser().resolve(strict=True))
        if not Path(folder).is_dir():
            raise ValueError("原照片目录不可用")
        parent = _validate_archive_root(folder, data.get("archive_parent", data.get("archive_root")))
        pending = archive_paths.overlaps(folder, parent)
        root = str(Path(parent) / "拾光归档-新任务") if pending else parent
        if data.get("engine", "fast") == "tycoon":
            names = [f"{n}星" for n in star_rules.archive_buckets(data.get("selection_config") or {})]
        else:
            names = ["winners", "losers"]
        return jsonify(ok=True, archive_parent=parent, archive_root=root,
                       archive_layout="task_root_v2" if pending else "selected_root_v1",
                       preview=[str(Path(root) / name) for name in names], root_pending=pending, code="OK")
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        return jsonify(ok=False, error=str(exc), code="ARCHIVE_UNAVAILABLE"), 400


@app.route("/api/start", methods=["POST"])
def api_start():
    global JOB, SESSION, ACTIVE_JOB
    data = request.get_json(force=True)
    redo_job_id = data.get("redo_job_id")
    redo_state = None
    if redo_job_id:
        redo_state = previous = _task_view("SESSION", SESSION)
        previous_job = _task_view("JOB", JOB)
        if previous is None or previous.job_id != redo_job_id:
            return jsonify(error="当前任务已切换，请重新打开后再操作。"), 409
        if previous.job_id.startswith("project:") or getattr(JOBS.get(redo_job_id), "project_id", ""):
            return jsonify(error="分段任务请从原文件夹重新建立任务，以免改变本部分的照片范围。"), 409
        if data.get("part_plan_id"):
            return jsonify(error="重新分析沿用原任务的照片范围，请勿提交新的分段计划。"), 409
        if getattr(_visible_watermark_job(), "status", "") == "running":
            return jsonify(error="请先结束水印导出，再重新分析原任务。"), 409
        setting_names = ("threshold_near", "threshold_far", "near_seconds", "prescreen_enabled",
                         "prescreen_strength", "face_aware", "file_types", "prefer_preview",
                         "group_strictness", "score_profile", "raw_relax", "genre_hint",
                         "score_granularity", "score_image_side", "score_scope", "recursive",
                         "performance_profile")
        data.update({name: getattr(previous_job, name) for name in setting_names if hasattr(previous_job, name)})
        data.update(folder=previous.folder, mode=previous.mode, engine=previous.engine, dry_run=previous.dry_run,
                    selection_config=previous.selection_config, history_choice="restart")
        if previous.archive_layout:
            data["archive_parent"] = previous.archive_parent or previous.archive_root
    start_request_id = data.get("start_request_id", "")
    if not isinstance(start_request_id, str) or len(start_request_id) > 100:
        return jsonify({"error": "启动请求标识无效"}), 400
    folder = (data.get("folder") or "").strip()
    runtime = _normalize_runtime(data.get("runtime"))
    dry_run = bool(data.get("dry_run", False))
    wipe_cache = not redo_job_id and bool(data.get("wipe_cache", False))
    mode = data.get("mode", "copy")
    if mode not in ("copy", "move", "rate"):
        mode = "copy"
    engine = data.get("engine", "fast")
    if engine not in ("fast", "expert", "tycoon"):
        engine = "fast"
    from pic_selecter import selection
    try:
        selection_config = selection.normalize(data.get("selection_config"), engine)
        from pic_selecter.scoring_ordinal import PROTOCOL
        selection_config.setdefault("scoring_protocol", PROTOCOL)
        selection_config.setdefault("experiment_id", "baseline")
        if engine == "tycoon":
            selection_config.setdefault("star_mapping", star_rules.MAIN_ALT)
        if engine in {"expert", "tycoon"}:
            from pic_selecter.grouping_v23 import PROTOCOL as GROUPING_PROTOCOL
            selection_config.setdefault("grouping_protocol", GROUPING_PROTOCOL)
        # Experiment identity is persisted in each task selection_config.
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    llm_model = (data.get("llm_model") or "").strip() or None
    pool_config = None
    if engine == "tycoon":
        from pic_selecter import provider_pool
        if provider_pool.path().exists():
            try:
                pool_config = provider_pool.current()
                llm_model = pool_config["model"]
            except (ValueError, OSError) as exc:
                return jsonify(error=str(exc)), 400
    threshold_near = int(data.get("threshold_near", THRESHOLD_NEAR))
    threshold_far = int(data.get("threshold_far", THRESHOLD_FAR))
    near_seconds = int(data.get("near_seconds", NEAR_SECONDS))
    prescreen_enabled = bool(data.get("prescreen_enabled", True))
    prescreen_strength = data.get("prescreen_strength", "standard")
    # 前端历史上发过两个值：早期是 "aggressive"、后来改成 "advanced"。
    # 两个都接住兜底，谁也别再被静默打回 standard。
    if prescreen_strength == "aggressive":
        prescreen_strength = "advanced"
    if prescreen_strength not in ("standard", "advanced"):
        prescreen_strength = "standard"
    face_aware = bool(data.get("face_aware", True))
    # ---- 土豪模式（tycoon）专属 AI 参数 ----
    group_strictness = (data.get("group_strictness") or "standard").strip()
    if group_strictness not in ("loose", "standard", "strict"):
        group_strictness = "standard"
    score_profile = (data.get("score_profile") or "").strip()
    # 兼容：前端若只传 prescreen_strength，评分档位沿用它
    if score_profile not in ("standard", "advanced"):
        score_profile = prescreen_strength if prescreen_strength in ("standard", "advanced") else "standard"
    raw_relax = bool(data.get("raw_relax", True))
    genre_hint = (data.get("genre_hint") or "").strip()
    score_granularity = (data.get("score_granularity") or "grid_2x2").strip()
    if score_granularity not in ("single", "grid_2x2", "grid_3x3"):
        score_granularity = "single"
    score_image_side = data.get("score_image_side", 512)
    if type(score_image_side) is not int or score_image_side not in (256, 384, 512):
        return jsonify({"error": "评分尺寸必须为256、384或512"}), 400
    if selection_config.get("experiment_id") in {"baseline", "bilingual_reason"}:
        score_granularity = "single"
    score_scope = (data.get("score_scope") or "selected_only").strip()
    if score_scope not in ("selected_only", "all_images"):
        score_scope = "selected_only"
    recursive = bool(data.get("recursive", True))
    performance_profile = (data.get("performance_profile") or "auto").strip().lower()
    if performance_profile not in ("auto", "low", "balanced", "high"):
        performance_profile = "auto"
    # ---- 文件类型筛选：("jpg","hif","raw") 的子集，可多选 ----
    raw_types = data.get("file_types")
    if raw_types is None:
        raw_types = ["jpg", "hif", "raw"]
    if isinstance(raw_types, str):
        raw_types = [t for t in re.split(r"[,\s]+", raw_types.strip()) if t]
    file_types = grouper.normalize_file_types(raw_types)
    # RAW+JPG/HIF 双拍时只让成片上擂台（RAW 仍作为伴随文件一起搬运 / 打星）
    prefer_preview = bool(data.get("prefer_preview", False)) and "raw" in file_types

    if not folder:
        return jsonify({"error": "请填写文件夹路径"}), 400
    folder = str(Path(folder).expanduser().resolve())
    with _state_lock():
        previous = next((j for j in JOBS.values() if start_request_id
                         and j.start_request_id == start_request_id), None)
        if previous is not None:
            if previous.folder != folder or previous.engine != engine:
                return jsonify({"error": "启动请求与原任务不匹配，请刷新后重试"}), 409
            return jsonify({"ok": True, "job_id": previous.job_id, "existing": True, "project_id": previous.project_id, "file_check_mode": previous.file_check_mode})
    if "selection_config" in data and data.get("history_choice") != "restart":
        history = sorted((j for j in JOBS.values() if j.folder == folder and j.engine == engine and j.part_index in {0, 1}), key=lambda j:j.created_at, reverse=True)
        if history:
            return jsonify({"ok":True,"needs_history_choice":True,"job_id":history[0].job_id,
                            "worker_active":history[0].worker_active})
    if not Path(folder).is_dir():
        hint = ""
        # /Volumes 下不可访问：最常见是 SMB 网络共享断开（对方机器离线 / 卷被卸载）
        if folder.startswith("/Volumes/"):
            hint = (
                "\n\n路径位于 /Volumes（网络共享或外接卷）。若这是 SMB 网络盘："
                "请确认对方机器在线，并在 Finder 按 ⌘K 重新连接（smb://...）后重试。"
            )
        return jsonify({"error": f"目录不存在或不可访问: {folder}{hint}"}), 400

    archive_root, archive_layout, archive_parent, archive_owner = "", "", "", ""
    if sys.platform == "darwin" and mode in {"copy", "move"}:
        try:
            if data.get("archive_layout", "selected_root_v1") not in {"selected_root_v1", "task_root_v2"}:
                raise ValueError("归档布局版本无效，请重新选择目标目录")
            archive_parent = _validate_archive_root(folder, data.get("archive_parent", data.get("archive_root")))
            archive_root = archive_parent
            archive_layout = "task_root_v2" if archive_paths.overlaps(folder, archive_parent) else "selected_root_v1"
            selection_config.setdefault("star_mapping", "123")
            if engine == "tycoon" and selection_config.get("experiment_id") not in {"five_grade", "four_gates", "dimensions"}:
                selection_config.setdefault("archive_layout", "levels_0123")
        except (OSError, ValueError, RuntimeError) as exc:
            return jsonify(error=str(exc)), 400

    # ---- 写权限预检：打星模式需要直接修改原文件元数据 ----
    if mode == "rate":
        fp = Path(folder)
        if not (fp.exists() and os.access(fp, os.W_OK)):
            return jsonify({
                "error": f"打星模式需要写入原照片元数据，但目录没有写权限：{folder}\n\n建议：① 改用「复制」模式，输出到本机磁盘；② 或给该卷授予写权限后再试。",
                "need_write": True,
                "mode": "rate",
            }), 400
        try:
            test = fp / f".pic_selecter_rate_test_{uuid.uuid4().hex[:8]}.tmp"
            test.write_text("1", encoding="utf-8")
            test.unlink()
        except Exception as e:
            return jsonify({
                "error": f"打星模式需要写入原目录，但测试失败：{e}\n\n建议改用「复制」模式。",
                "need_write": True,
                "mode": "rate",
            }), 400

    if engine == "tycoon" and not llm_model:
        return jsonify({"error": "深度选片模式需要选择视觉模型"}), 400

    part_plan = None
    if data.get("part_plan_id"):
        try:
            part_plan = _validated_part_plan(data, folder, file_types, prefer_preview, recursive)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return jsonify(error=str(exc)), 409

    if redo_state and not dry_run and mode in {"copy", "move"} and any(
            group.move_log or group.applied for group in redo_state.groups):
        from pic_selecter import archive_undo
        from pic_selecter.edition import assert_no_legacy_conflict
        try:
            assert_no_legacy_conflict(folder)
            _validate_session_archive(redo_state)
            if any(r.get("status") == "running" or r.get("recovery_required")
                   for r in _ARCHIVE_OPERATIONS.for_jobs({redo_job_id})):
                raise ValueError("请先核对未完成的归档操作，再重新分析")
            outcome = archive_undo.undo_for_reanalysis(redo_state, save=save_state, transfer=_do_transfer)
            if not outcome["ok"]:
                first = outcome["failed"][0]
                return jsonify(error=f"{Path(first['path']).name}：{first['reason']}",
                               failed=outcome["failed"]), 409
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            return jsonify(error=str(exc)), 409

    new_job_id = uuid.uuid4().hex
    if archive_layout == "task_root_v2":
        try:
            archive_owner = new_job_id
            archive_root = archive_paths.create(folder, archive_parent, archive_owner)
        except (OSError, ValueError) as exc:
            return jsonify(error=str(exc), code="ARCHIVE_UNAVAILABLE"), 400
    restored = False
    with _state_lock():
        previous = next((j for j in JOBS.values() if start_request_id
                         and j.start_request_id == start_request_id), None)
        if previous is not None:
            return jsonify({"ok": True, "job_id": previous.job_id, "existing": True, "project_id": previous.project_id, "file_check_mode": previous.file_check_mode})
        _apply_runtime_selection(runtime)
        # 多任务：每次 start 创建独立任务，互不阻塞，可同时跑多个目录。
        # 默认（wipe_cache=False）优先接回同一文件夹上次未完成的复核进度；
        # 只有「重做本次」显式传 wipe_cache=true 时才真正全新开始。
        job_id = new_job_id
        job = JobState(
            job_id=job_id, folder=folder, dry_run=dry_run, mode=mode,
            start_request_id=start_request_id,
            engine=engine, status="pending",
            created_at=time.time(),
            threshold_near=threshold_near, threshold_far=threshold_far,
            near_seconds=near_seconds, prescreen_enabled=prescreen_enabled,
            prescreen_strength=prescreen_strength,
            face_aware=face_aware,
            llm_model=llm_model,
            file_types=list(file_types),
            prefer_preview=prefer_preview,
            score_granularity=score_granularity,
            score_scope=score_scope, score_image_side=score_image_side,
                performance_profile=performance_profile,
            group_strictness=group_strictness,
            score_profile=score_profile,
            raw_relax=raw_relax,
            genre_hint=genre_hint,
            recursive=recursive,
            pipeline_version=selection.VERSION,
            selection_config=selection_config,
            archive_root=archive_root, archive_layout=archive_layout,
            archive_parent=archive_parent, archive_owner=archive_owner,
            restart_requested=data.get("history_choice") == "restart",
        )
        JOBS[job_id] = job
        # 新任务成为当前激活任务；全局 JOB/SESSION 快捷引用同步切换
        if engine == "tycoon":
            from pic_selecter import llm_judge
            selected_config = llm_judge.active_config()
            if pool_config:
                selected_config = pool_config
                job.llm_pool = True
                job.llm_model = selected_config["model"]
            job.llm_provider = selected_config["provider"]
            job.llm_base_url = selected_config["base_url"]
            job.llm_api_key = selected_config.get("api_key", "")
        _invalidate_switches()
        ACTIVE_JOB = job_id
        JOB = job
        SESSION = None
        if not archive_layout and not wipe_cache and "selection_config" not in data:
            saved = load_state(folder)
            if (saved is not None and saved.groups
                    and saved.engine == engine and saved.mode == mode
                    and saved.job_id == _latest_autosave_job_id(folder)
                    and all(Path(p).exists() for g in saved.groups for p in g.images)):
                _install_saved_session(job, saved)
                restored = True
        # 发布任务时同时占住后台状态，避免清空操作与线程启动之间的空档。
        if not restored:
            job.worker_active = True
        children = []
        if part_plan:
            project_id = uuid.uuid4().hex
            for index, manifest in enumerate(part_plan["parts"], 1):
                child = job if index == 1 else copy.copy(job)
                if index != 1:
                    child.job_id = uuid.uuid4().hex
                    child.start_request_id = ""
                    # Mutable progress and decisions belong to one child only.
                    for name in ("recent_events", "photo_items", "resume_history", "skipped", "pending_sources"):
                        setattr(child, name, [])
                    for name in ("score_events", "scoring_progress", "wall_groups", "local_grouping_progress", "review_rerate"):
                        setattr(child, name, {})
                child.selection_config = copy.deepcopy(job.selection_config)
                child.project_id, child.part_index = project_id, index
                child.part_count, child.part_size = len(part_plan["parts"]), part_plan["part_size"]
                child.input_manifest = manifest
                if part_plan.get("preparation_pending"):
                    child.input_candidates, child.input_manifest = manifest, None
                    child.pairing_complete = False
                    child.preparation_progress = {}
                child.total = len(manifest)
                child.status, child.worker_active = "queued", False
                JOBS[child.job_id] = child
                children.append(child)

    save_jobs_registry(force=True)
    if restored:
        return jsonify({"ok": True, "job_id": job_id, "restored": True, "file_check_mode": job.file_check_mode})
    if children:
        for child in children:
            PART_QUEUE.enqueue(child)
        return jsonify(ok=True, job_id=job_id, project_id=job.project_id, part_count=len(children), file_check_mode=job.file_check_mode)
    t = threading.Thread(
        target=_run_job,
        args=(job_id, folder, dry_run, mode, wipe_cache,
              threshold_near, threshold_far, near_seconds,
              prescreen_enabled, prescreen_strength, face_aware, engine,
              llm_model, file_types, prefer_preview,
              group_strictness, score_profile, raw_relax, genre_hint,
              score_granularity, score_scope, score_image_side, recursive,
              performance_profile),
        daemon=True,
    )
    try:
        t.start()
    except RuntimeError:
        job.worker_active, job.status = False, "error"
        job.error = "后台线程启动失败，请重试"
        save_jobs_registry(force=True)
        return jsonify({"error": job.error}), 503
    return jsonify({"ok": True, "job_id": job_id, "file_check_mode": job.file_check_mode})


def _resume_llm_config(job, source):
    from pic_selecter import llm_judge
    if source == "original":
        return _llm_config_for_job(copy.copy(job))
    from pic_selecter import provider_pool
    if provider_pool.path().exists():
        return provider_pool.current()
    with llm_config.CONFIG_LOCK:
        return {**llm_judge.active_config(), "model": llm_config.load_config().get("model", "")}


def _resume_config_revision(config):
    values = [config.get(k, "") for k in ("provider", "base_url", "api_key", "model")]
    if config.get("provider_pool"):
        from pic_selecter import provider_pool
        values += [[c["connection_id"], c["revision"]] for c in provider_pool.configs(include_blocked=True)]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _resume_llm_models(config):
    from pic_selecter import llm_judge
    if not config.get("api_key"):
        raise ValueError("该配置未找到 API Key，请先在首页配置")
    if config.get("provider_pool"):
        from pic_selecter import provider_pool
        return [{"id": c["model"], "vision": "unknown", "label": c["connection_name"]+" · "+c["model"]}
                for c in provider_pool.configs(include_blocked=True)]
    try:
        models = _submitted_models(config)
    except llm_judge.ModelCatalogUnavailable:
        models = []
    if not models and config.get("model"):
        return llm_judge._with_image_probes([{"id": config["model"], "vision": "unknown", "source": "manual"}], config)
    return [m for m in models if m.get("vision") != "unsupported"]


@app.route("/api/resume_models")
def api_resume_models():
    """分别列出当前与原任务配置，避免模型名与端点、凭据错配。"""
    from pic_selecter import llm_judge
    job = JOBS.get(request.args.get("job_id", ""))
    if job is None:
        return jsonify({"error": "任务不存在或已被清理"}), 404
    requested_source = request.args.get("source")
    if requested_source is not None and requested_source not in {"current", "original"}:
        return jsonify({"error": "配置来源无效"}), 400
    sources = []
    for source in ((requested_source,) if requested_source else ("current", "original")):
        config = {}
        item = {"source": source, "models": [], "model": ""}
        try:
            config = _resume_llm_config(job, source)
            item.update(provider=config["provider"], base_url=config["base_url"], revision=_resume_config_revision(config),
                        provider_pool=bool(config.get("provider_pool")))
            item["models"] = _resume_llm_models(config)
            available = {m["id"] for m in item["models"]}
            wanted = request.args.get("current_model") if source == "current" else job.llm_model
            item["model"] = wanted if wanted in available else config.get("model") if config.get("model") in available else ""
            original = _resume_llm_config(job, "original")
            item["matches_job"] = _resume_config_revision({**config, "model": item["model"]}) == _resume_config_revision(original)
            if source == "original":
                item["same_as_current"] = _resume_config_revision(config) == _resume_config_revision(_resume_llm_config(job, "current"))
            if not available:
                item["error"] = "没有可用的图片模型，请在首页选择模型并测试"
        except Exception as exc:
            item["error"] = llm_judge.safe_error(exc).replace(config.get("api_key") or "\0", "[密钥已隐藏]")
        sources.append(item)
    return jsonify({"sources": sources})


@app.route("/api/resume_info")
def api_resume_info():
    job = JOBS.get(request.args.get("job_id", ""))
    if job is None:
        return jsonify({"error": "任务不存在或已被清理"}), 404
    plan = _resume_plan(job)
    return jsonify({"job_id": job.job_id, "can_resume": plan["can_resume"], "reason": plan["reason"],
                    "can_restart": plan.get("can_restart", True),
                    "progress": plan.get("progress", {}), "photo_count": len(plan.get("manifest") or []),
                    "worker_active": job.worker_active, "llm_model": job.llm_model,
                    "restore_only": plan.get("saved") is not None,
                    "history": job.resume_history})


@app.route("/api/resume", methods=["POST"])
def api_resume():
    """复用同一任务；恢复前校验，重新分析必须由用户明确确认。"""
    global JOB, SESSION, ACTIVE_JOB
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("job_id"), str):
        return jsonify({"error": "请提供任务编号"}), 400
    old_id = (data.get("job_id") or "").strip()
    source = data.get("config_source")
    if source is not None and (not isinstance(source, str) or source not in {"current", "original"}):
        return jsonify({"error": "请选择当前配置或原任务配置"}), 400
    selected_config = None
    if source is not None:
        from pic_selecter import llm_judge
        candidate = JOBS.get(old_id)
        if candidate is None:
            return jsonify({"error": "任务不存在或已被清理"}), 404
        if candidate.status in _RUNNING_STATUSES or candidate.worker_active:
            return jsonify({"error": "任务正在运行或保存断点，请稍候"}), 409
        try:
            selected_config = _resume_llm_config(candidate, source)
        except (ValueError, OSError) as exc:
            return jsonify(error=llm_judge.safe_error(exc)), 400
        if data.get("config_revision") != _resume_config_revision(selected_config):
            return jsonify({"error": "API 配置已变化，请重新打开继续任务窗口后确认", "config_changed": True}), 409
        try:
            available = {m["id"] for m in _resume_llm_models(selected_config)}
            if not isinstance(data.get("model"), str) or data["model"] not in available:
                raise ValueError("所选模型不在该配置的可用目录中，请重新选择或在首页测试图片能力")
        except Exception as exc:
            error = llm_judge.safe_error(exc).replace(selected_config.get("api_key") or "\0", "[密钥已隐藏]")
            return jsonify({"error": error}), 400
    restored = False
    with _state_lock():
        old = JOBS.get(old_id)
        if old is None:
            return jsonify({"error": "任务不存在或已被清理"}), 404
        if old.status in _RUNNING_STATUSES or old.worker_active:
            return jsonify({"error": "任务正在运行或保存断点，请稍候"}), 409
        if old.status == "queued":
            return jsonify(error="任务正在排队，可直接打开查看"), 409
        if selected_config is not None:
            try:
                latest_revision = _resume_config_revision(_resume_llm_config(old, source))
            except (ValueError, OSError):
                latest_revision = None
            if latest_revision != data.get("config_revision"):
                return jsonify({"error": "API 配置已变化，请重新打开继续任务窗口后确认", "config_changed": True}), 409
        model = data.get("model", old.llm_model)
        retries = data.get("rate_limit_retries", old.rate_limit_retries)
        if (model is not None and (not isinstance(model, str) or not model.strip())) or type(retries) is not int or retries not in {0, 5, 10, 25}:
            return jsonify({"error": "请选择有效模型，重试次数只能是5、10、25或持续重试"}), 400
        model = model.strip() if model else model
        folder = old.folder
        restart = data.get("restart", False)
        if type(restart) is not bool:
            return jsonify({"error": "重新分析需要明确确认"}), 400
        plan = _resume_plan(old)
        if not Path(folder).is_dir() and not any(photo_cache.lookup(r["path"]) for r in plan.get("manifest") or []):
            return jsonify({"error": "原照片磁盘离线且没有可用分析缓存，请连接磁盘后继续"}), 400
        if not plan["can_resume"] and not restart:
            return jsonify({"error": plan["reason"], "restart_required": True}), 409
        if restart and not plan.get("can_restart", True):
            return jsonify({"error": plan["reason"]}), 409
        if restart:
            # 明确重跑也保留原始断点，供故障排查和后续恢复。
            archive = _work_dir_for(folder) / "checkpoints" / "history" / uuid.uuid4().hex
            try:
                for source in (job_checkpoint_path(folder, old_id), autosave_path(folder),
                               _task_dir(folder, old_id) / "preparation.json"):
                    for candidate in (source, source.with_suffix(".previous.json")):
                        if candidate.is_file():
                            archive.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(candidate, archive / candidate.name)
                if old.input_candidates is not None:
                    _atomic_json_write(_task_dir(folder, old_id) / "preparation.json", dict(schema=1, entries={}))
            except OSError:
                return jsonify({"error": "原断点备份失败，请检查存储空间与目录权限后重试"}), 503
        # 优先接回已保存的复核进度：不重跑 AI，也不丢人工确认。
        saved = plan["saved"]
        if saved is not None:
            previous_model = old.llm_model
            if selected_config is not None:
                saved = copy.deepcopy(saved)
                saved.llm_provider, saved.llm_base_url = selected_config["provider"], selected_config["base_url"]
                saved.llm_model = model
                saved.llm_pool = bool(selected_config.get("provider_pool"))
            _invalidate_switches()
            ACTIVE_JOB = old_id
            JOB = old
            _install_saved_session(old, saved)
            if plan.get("infos"):
                INFOS_BY_JOB[old_id] = plan["infos"]
            if selected_config is not None:
                old.llm_api_key = selected_config["api_key"]
            old.cancel_requested, old.request_control = False, None
            old.api_error, old.api_error_kind, old.pause_reason, old.paused_at = False, "", "", 0
            old.resume_history.append({"at":time.time(), "action":"resume",
                                       "from_model":previous_model, "model":old.llm_model})
            old.rate_limit_retries = retries
            restored = True
        else:
            job_id = old_id
            job = old
            job.input_manifest = plan["manifest"]
            if restart and job.input_candidates is not None:
                job.input_manifest, job.pairing_complete, job.preparation_progress = None, False, {}
            if restart and job.input_manifest is not None:
                with file_checks.attribute_scope():
                    job.input_manifest = [_input_record(item["path"], item.get("companions", []))
                                          for item in job.input_manifest if isinstance(item, dict) and isinstance(item.get("path"), str)]
            job.resume_history.append({"at": time.time(), "action": "restart" if restart else "resume",
                                       "from_model": job.llm_model, "model": model,
                                       "from_provider": job.llm_provider, "from_base_url": job.llm_base_url,
                                       "provider": selected_config["provider"] if selected_config else job.llm_provider,
                                       "base_url": selected_config["base_url"] if selected_config else job.llm_base_url,
                                       "reason": plan["reason"], "progress": plan.get("progress", {})})
            if selected_config is not None:
                job.resume_source_config = plan.get("source_config") or _checkpoint_config_for_job(job)
                job.llm_provider = selected_config["provider"]
                job.llm_base_url = selected_config["base_url"]
                job.llm_api_key = selected_config["api_key"]
                job.llm_pool = bool(selected_config.get("provider_pool"))
            job.llm_model, job.rate_limit_retries = model, retries
            job.status, job.label = "pending", "正在恢复断点"
            job.recent_events, job.event_seq = [], 0
            if restart:
                job.ai_stage = ""
                job.ai_done = job.ai_total = job.ai_batch_done = job.ai_batch_total = 0
                job.scoring_progress = {}
                job.score_events = {}
                job.wall_groups = {}
                job.local_grouping_progress = {}
            else:
                _restore_scoring_progress(job, plan.get("checkpoint"))
            job.cancel_requested = False
            job.request_control = None
            job.error, job.api_error, job.pause_reason, job.paused_at = None, False, "", 0
            job.finished_at = 0
            job.restart_requested = restart
            job.resume_checkpoint_id = job_id
            # 在锁内占位，重复点击/跨窗口请求不会启动两个线程。
            job.worker_active = True
            if job.engine == "tycoon":
                _llm_config_for_job(job)
            _invalidate_switches()
            ACTIVE_JOB = job_id
            JOB = job
            SESSION = None

    save_jobs_registry(force=True)
    if restored:
        return jsonify({"ok": True, "job_id": old_id, "resumed_from": old_id,
                        "restored": True, "file_check_mode": old.file_check_mode})
    if job.project_id:
        job.part_hold = False
        PART_QUEUE.enqueue(job)
        return jsonify(ok=True, job_id=job_id, resumed_from=old_id, project_id=job.project_id)
    t = threading.Thread(
        target=_run_job,
        args=(job_id, folder, old.dry_run, old.mode, False,
              old.threshold_near, old.threshold_far, old.near_seconds,
              old.prescreen_enabled, old.prescreen_strength, old.face_aware, old.engine,
              model, list(old.file_types), old.prefer_preview,
              old.group_strictness, old.score_profile, old.raw_relax, old.genre_hint,
              old.score_granularity, old.score_scope, old.score_image_side, old.recursive,
              old.performance_profile),
        daemon=True,
    )
    job.worker_active = True
    try:
        t.start()
    except Exception:
        job.worker_active, job.status = False, "error"
        job.error = "后台线程启动失败，请重试"
        save_jobs_registry(force=True)
        raise
    return jsonify({"ok": True, "job_id": job_id, "resumed_from": old_id})


@app.route("/api/reset_session", methods=["POST"])
def api_reset_session():
    """完全重置当前激活任务：中止运行中的任务、清空 SESSION/LAST_INFOS。
    用户从任意页面"回主页"时调用——不动磁盘文件（winners/losers 已搬的留着）。
    多任务下只影响当前激活任务，其他任务不受影响。"""
    JOB = _task_view("JOB", globals()["JOB"])
    global SESSION, LAST_INFOS
    # 1. 中止当前激活 JOB（如果还在跑）
    if JOB is not None and JOB.status in ("pending", "checking", "scanning", "hashing", "grouping", "paused"):
        JOB.cancel_requested = True
        JOB.status = "cancelled"
        JOB.label = "用户重置"
        JOB.finished_at = time.time()
        jlog = _JOB_LOGS.get(JOB.job_id)
        if jlog is not None:
            jlog.event("RESET", "用户回主页，任务取消")
    # 2. 清 SESSION & LAST_INFOS（当前激活任务）
    with _state_lock():
        if JOB is not None:
            SESSIONS.pop(JOB.job_id, None)
        SESSION = None
        LAST_INFOS = None
    return jsonify({"ok": True})


@app.route("/api/job_decision", methods=["POST"])
def api_job_decision():
    data = request.get_json(silent=True) or {}
    job = JOBS.get(data.get("job_id"))
    if job is None or job.request_control is None:
        return jsonify({"error": "任务不存在或尚未进入AI阶段"}), 404
    action = data.get("action")
    if action != "stop" and job.status != "paused":
        return jsonify({"error": "任务未暂停"}), 409
    try:
        with job.request_control.condition:
            supplement = job.review_rerate.get("status") in {"pending", "running", "paused"}
            job.request_control.decide(
                action,
                data.get("model"),
                data.get("rate_limit_retries"),
            )
            if action == "stop":
                if supplement:
                    job.review_rerate["cancel_requested"] = True
                    job.status = job.review_rerate["original_status"]
                    job.label = "补评正在停止并保存…"
                else:
                    job.cancel_requested = True
                    job.status = "cancelled"
                    job.label = "已停止，成功评分缓存已保留"
                    job.finished_at = time.time()
            else:
                job.llm_model = job.request_control.model
                job.rate_limit_retries = job.request_control.rate_limit_retries
                job.api_error = False
                job.api_error_kind = ""
                job.pause_reason = ""
                if job.paused_at and job.ai_stage_started:
                    job.ai_stage_started += max(0, time.time() - job.paused_at)
                job.paused_at = 0.0
                if job.autosave_status == "paused":
                    job.autosave_status = "已保存"
                if supplement:
                    job.review_rerate["status"] = "running"
                    job.status = job.review_rerate["original_status"]
                    job.label = "按已选择模型继续补评"
                else:
                    job.status = "grouping"
                    job.label = ("保留审核拒绝项，继续处理其他照片" if action == "continue_remaining"
                                 else "按已选择模型继续处理失败项")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        return jsonify({"error": f"进度保存失败，任务仍暂停：{exc}"}), 409
    save_jobs_registry(force=True)
    return jsonify({"ok": True, "model": job.llm_model, "supplement": supplement})


@app.route("/api/cancel_job", methods=["POST"])
def api_cancel_job():
    """中止任务。可传 {job_id} 取消指定任务；不传则取消当前激活任务。
    带 operation_id 时只取消该任务的运行中归档，旧/错误标识绝不降级。
    旧任务接口幂等友好：任务不在（已结束/服务重启）也返回 ok，
    因为"停止处理"的意图在那种情况下天然已满足。"""
    JOB = _task_view("JOB", globals()["JOB"])
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error="取消请求需要 JSON 对象"), 400
    if "operation_id" in data:
        jid, operation_id = data.get("job_id"), data.get("operation_id")
        if (not isinstance(jid, str) or not jid.strip()
                or not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 128
                or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-" for c in operation_id)):
            return jsonify(error="缺少 job_id 或 operation_id 无效", code="INVALID_OPERATION_ID"), 400
        if request.headers.get("X-Task-ID", jid) != jid:
            return jsonify(error="任务标识不一致", code="OPERATION_CONFLICT"), 409
        try:
            _ARCHIVE_OPERATIONS.cancel({jid}, operation_id)
        except KeyError:
            return jsonify(error="未找到归档操作", code="OPERATION_NOT_FOUND"), 404
        except (OSError, ValueError) as exc:
            return jsonify(error=str(exc), code="OPERATION_CONFLICT"), 409
        return jsonify(ok=True, job_id=jid, operation_id=operation_id, cancel_requested=True,
                       note="正在完成当前照片并保存归档记录")
    jid = (data.get("job_id") or "").strip() or None
    archive_jid = jid or getattr(JOB, "job_id", None) or ACTIVE_JOB
    archive_ids = _task_scope_ids(archive_jid)
    archive_job = JOBS.get(archive_jid)
    if archive_job and archive_job.project_id:
        archive_ids.add("project:" + archive_job.project_id)
    if _ARCHIVE_OPERATIONS.cancel(archive_ids):
        return jsonify(ok=True, cancel_requested=True, note="正在完成当前照片并保存归档记录")
    if jid is not None and jid not in JOBS:
        return jsonify({"ok": True, "note": "no such job"})
    job = JOBS.get(jid) if jid else (JOB if JOB is not None else None)
    if job is None:
        return jsonify({"ok": True, "note": "no active job"})
    if job.status not in ("queued", "part-paused", "pending", "checking", "scanning", "hashing", "grouping", "paused"):
        # 已经是 done / error / cancelled —— 视为已停止
        return jsonify({"ok": True, "note": f"job already {job.status}"})
    job.cancel_requested = True
    if job.request_control is not None:
        job.request_control.cancel()
    # 立刻把状态翻成 cancelled，前端轮询能马上感知到。
    # 后台 worker 线程仍然会把已经在跑的图片处理完（无法强制中断），但
    # _run_job 的 except CancelledError 路径会跳过分组步骤、不发布结果。
    job.status = "cancelled"
    job.label = "正在保存断点…" if job.worker_active else "已取消"
    job.finished_at = time.time()
    jlog = _JOB_LOGS.get(job.job_id)
    if jlog is not None:
        jlog.event("CANCEL", "用户请求中止")
    save_jobs_registry(force=True)
    return jsonify({"ok": True})


@app.route("/api/cancel_all", methods=["POST"])
def api_cancel_all():
    """取消所有仍在运行的任务。已结束的（done/error/cancelled）不动。"""
    n = 0
    for jid, job in JOBS.items():
        if job.status in ("queued", "part-paused", "pending", "checking", "scanning", "hashing", "grouping", "paused"):
            job.cancel_requested = True
            if job.request_control is not None:
                job.request_control.cancel()
            job.status = "cancelled"
            job.label = "正在保存断点…" if job.worker_active else "已取消"
            job.finished_at = time.time()
            n += 1
            jlog = _JOB_LOGS.get(jid)
            if jlog is not None:
                jlog.event("CANCEL", "取消全部任务")
    save_jobs_registry(force=True)
    return jsonify({"ok": True, "cancelled": n})


_TASK_LIST_UNDO_TTL = 20
_task_list_undo = None


def _expire_task_list_undo(token):
    global _task_list_undo
    with _state_lock():
        if _task_list_undo is not None and _task_list_undo[0] == token:
            _task_list_undo = None


@app.route("/api/delete_jobs", methods=["POST"])
def api_delete_jobs():
    """移除任务记录；清空模式先停止目标任务，等待后台退出再删除。"""
    global JOB, SESSION, ACTIVE_JOB, LAST_INFOS, _task_list_undo
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "请提供任务编号列表"}), 400
    ids = data.get("job_ids")
    if not isinstance(ids, list) or not ids or any(not isinstance(jid, str) or not jid for jid in ids):
        return jsonify({"error": "请提供要删除的任务编号列表"}), 400
    clear_all = data.get("clear_all", False)
    if not isinstance(clear_all, bool):
        return jsonify({"error": "清空任务参数无效"}), 400
    reversible = data.get("reversible") is True
    ids = set(ids)
    with _state_lock():
        if any(jid not in JOBS for jid in ids):
            return jsonify({"error": "任务不存在，请刷新列表"}), 404
        if clear_all:
            for jid in ids:
                job = JOBS[jid]
                if job.worker_active or job.status in _RUNNING_STATUSES or job.status in {"queued", "part-paused"} or job.review_rerate.get("status") in {"pending", "running", "paused"}:
                    job.cancel_requested = True
                    if job.review_rerate.get("status") in {"pending", "running", "paused"}:
                        job.review_rerate["cancel_requested"] = True
                        if not job.worker_active:
                            job.review_rerate["status"] = "cancelled"
                    if job.request_control is not None:
                        job.request_control.cancel()
                    job.status = "cancelled"
                    job.label = "正在停止并清空任务…" if job.worker_active else "已取消"
                    job.finished_at = time.time()
            waiting = sorted(jid for jid in ids if JOBS[jid].worker_active)
            if waiting:
                save_jobs_registry(force=True)
                return jsonify({"ok": True, "pending": waiting, "deleted": []}), 202
        else:
            for jid in ids:
                _repair_terminal_job(JOBS[jid])
            if any(not _job_can_delete(JOBS[jid]) for jid in ids):
                return jsonify({"error": "运行中、暂停或待复核任务保留；请等待后台处理结束"}), 409
        removed = {jid: JOBS.pop(jid) for jid in ids}
        try:
            save_jobs_registry(force=True, strict=True)
        except Exception:
            JOBS.update(removed)
            logger.warning("删除任务记录保存失败", exc_info=True)
            return jsonify({"error": "保存失败，任务记录已保留，请重试"}), 500
        active_deleted = ACTIVE_JOB in ids or bool(set(getattr(_task_view("SESSION", SESSION), "_part_sessions", {})) & ids)
        if active_deleted:
            _invalidate_switches()
            ACTIVE_JOB = JOB = SESSION = LAST_INFOS = None
        for jid in ids:
            SESSIONS.pop(jid, None)
            INFOS_BY_JOB.pop(jid, None)
            _PART_GROUPINGS.pop(jid, None)
            _MERGE_CHECKS.pop(jid, None)
            _close_job_log(jid)
        response = {"ok": True, "deleted": sorted(ids), "active_deleted": active_deleted}
        _task_list_undo = None
        if reversible:
            token = uuid.uuid4().hex
            _task_list_undo = (token, _jobs_registry_path(), time.monotonic() + _TASK_LIST_UNDO_TTL, removed)
            expiry = threading.Timer(_TASK_LIST_UNDO_TTL, _expire_task_list_undo, args=(token,))
            expiry.daemon = True
            expiry.start()
            response.update(undo_token=token, undo_seconds=_TASK_LIST_UNDO_TTL)
    return jsonify(response)


@app.route("/api/restore_task_list", methods=["POST"])
def api_restore_task_list():
    """Restore the most recently removed records without starting any task."""
    global _task_list_undo
    data = request.get_json(silent=True)
    token = data.get("undo_token") if isinstance(data, dict) else None
    with _state_lock():
        if _task_list_undo is None or token != _task_list_undo[0]:
            return jsonify(error="这次删除已无法撤销"), 410
        _, registry, expires, removed = _task_list_undo
        if registry != _jobs_registry_path() or time.monotonic() >= expires:
            return jsonify(error="这次删除已无法撤销"), 410
        if any(jid in JOBS for jid in removed):
            return jsonify(error="出现同编号任务，未覆盖任何记录"), 409
        JOBS.update(removed)
        try:
            save_jobs_registry(force=True, strict=True)
        except Exception:
            for jid in removed:
                JOBS.pop(jid, None)
            logger.warning("恢复任务记录保存失败", exc_info=True)
            return jsonify(error="任务列表保存失败，请检查空间和权限"), 500
        _task_list_undo = None
        return jsonify(ok=True, restored=sorted(removed))


@app.route("/api/jobs")
def api_jobs():
    """全部任务列表（新→旧）。前端任务面板用。"""
    for job in list(JOBS.values()):
        _repair_terminal_job(job)
    save_jobs_registry()
    items = []
    for jid, job in sorted(JOBS.items(),
                           key=lambda kv: kv[1].created_at or 0.0,
                           reverse=True):
        items.append({
            "job_id": jid,
            "project_id": job.project_id, "part_index": job.part_index,
            "part_count": job.part_count, "part_size": job.part_size, "part_hold": job.part_hold,
            "project_merged": job.project_merged,
            "photo_count": len(job.input_manifest if job.input_manifest is not None else job.input_candidates or []),
            "preparation_pending": not job.pairing_complete,
            "preparation_progress": job.preparation_progress,
            "skipped_count": len(job.skipped),
            "previews": _part_previews(job.folder, job.input_manifest or job.input_candidates or [],
                                       3 if job.project_id else 4, jid),
            "start_request_id": job.start_request_id,
            "session_phase": job.session_phase,
            "folder": job.folder,
            "engine": job.engine,
            "file_check_mode": job.file_check_mode,
            "selection_config": job.selection_config,
            "mode": job.mode,
            "status": job.status,
            "done": job.done,
            "total": job.total,
            "scan_done": job.scan_done,
            "scan_total": job.scan_total,
            "display_progress": _processing_progress(job),
            "ai_stage": job.ai_stage,
            "scoring_progress": job.scoring_progress,
            "source_offline": job.source_offline, "pending_sources": list(job.pending_sources),
            "ai_done": job.ai_done,
            "ai_total": job.ai_total,
            "ai_batch_done": job.ai_batch_done,
        "ai_batch_total": job.ai_batch_total,
        "thumb_done": job.thumb_done,
        "thumb_total": job.thumb_total,
        "thumb_failed": job.thumb_failed,
        "score_granularity": job.score_granularity,
            "score_scope": job.score_scope,
            "score_image_side": job.score_image_side,
            "performance_profile": job.performance_profile,
            "group_strictness": job.group_strictness,
            "score_profile": job.score_profile,
            "raw_relax": job.raw_relax,
            "genre_hint": job.genre_hint,
            "recursive": job.recursive,
            "autosave_status": job.autosave_status,
            "autosave_at": job.autosave_at,
            "checkpoint_stage": job.checkpoint_stage,
            "checkpoint_completed": job.checkpoint_completed,
            "checkpoint_unit": job.checkpoint_unit,
            "retry_status": job.request_control.retry_status() if job.request_control else {},
            "pause_reason": job.pause_reason,
            "paused_at": job.paused_at,
            "rate_limit_retries": job.rate_limit_retries,
            "api_error": job.api_error,
            "worker_active": job.worker_active,
            "resume_history": job.resume_history,
            "deletable": _job_can_delete(job),
            "failure_summary": getattr(job.request_control, "failure_summary", {}) if job.request_control else {},
            "error_kind": getattr(job.request_control, "error_kind", "") or job.api_error_kind,
            "api_popup": _api_account_popup(job),
            "can_skip_content": bool(job.request_control and job.request_control.paused and
                                     getattr(job.request_control, "error_kind", "") == "content_rejected"),
            "label": job.label,
            "error": job.error,
            "llm_model": job.llm_model,
            "llm_provider": job.llm_provider,
            "llm_base_url": job.llm_base_url,
            "llm_pool": job.llm_pool,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "active": jid == ACTIVE_JOB,
            "has_session": jid in SESSIONS or _session_memory_path(job.folder, jid).is_file(),
        })
    projects = {pid: _project_results(pid)[0] for pid in {j.project_id for j in list(JOBS.values()) if j.project_id}}
    for pid, project in projects.items():
        if project["merged"]:
            project["task"] = _merged_task_summary(pid, items, project)
    return jsonify({"jobs": items, "active_job": ACTIVE_JOB, "projects": projects})


def _merged_task_summary(project_id, items, project):
    """One display record; physical parts remain the only durable result owners."""
    children = [j for j in items if j["project_id"] == project_id]
    complete = project["ready"] and all(j["status"] == "done" and j["session_phase"] == "complete"
                                          and not j["worker_active"] for j in children)
    pending = next((j for j in children if j["status"] != "done" or j["session_phase"] != "complete"), children[0])
    task = dict(pending, job_id="project:" + project_id, merged=True, part_index=0,
                child_job_ids=[j["job_id"] for j in children], part_count=project["total"],
                photo_count=sum(j["photo_count"] for j in children),
                active=ACTIVE_JOB == "project:" + project_id or any(j["active"] for j in children),
                has_session=all(j["has_session"] for j in children),
                worker_active=any(j["worker_active"] for j in children),
                deletable=all(j["deletable"] for j in children),
                created_at=max(j["created_at"] for j in children),
                finished_at=max(j["finished_at"] for j in children),
                done=sum(j["done"] for j in children), total=sum(j["total"] for j in children))
    if complete:
        task.update(status="done", session_phase="complete", label="任务完成", error=None)
    elif not project["ready"]:
        task.update(status="error", session_phase="verify", label="合并任务需要检查",
                    error="；".join(project["problems"]))
    return task


_SWITCH_EPOCH = uuid.uuid4().hex
_SWITCH_LOCK = threading.RLock()
_SWITCH_SEQ = 0
_SWITCH_GENERATION = 0
_ACTIVATION_ID = ""
_SWITCH_REQUESTS = {}
_TASK_LOCKS = {}
_TASK_READERS = {}
_TASK_OPERATIONS = {}
archive_paths.data_root = lambda: DATA


def _task_view(name, fallback):
    if has_request_context() and hasattr(g, "task_view"):
        return g.task_view.get(name, fallback)
    return fallback


def _state_lock():
    if has_request_context() and hasattr(g, "task_lock"):
        return g.task_lock
    job = getattr(_THREAD_JOB, "job", None)
    if job is not None:
        return _task_lock_for(job.job_id)
    return LOCK


def _task_lock_for(jid):
    with _SWITCH_LOCK:
        return _TASK_LOCKS.setdefault(jid, threading.RLock())


def _task_scope_ids(jid):
    ids = {jid}
    if jid and jid.startswith("project:"):
        ids.update(j.job_id for j in list(JOBS.values()) if j.project_id == jid.removeprefix("project:"))
    return ids


def _register_task_operation(jid, operation):
    token = uuid.uuid4().hex
    with _SWITCH_LOCK:
        _TASK_OPERATIONS[token] = dict(ids=_task_scope_ids(jid), operation=operation,
                                       endpoint=request.endpoint, started=time.monotonic())
    return token


def _release_task_operation(token):
    with _SWITCH_LOCK:
        operation = _TASK_OPERATIONS.pop(token, None)
    if operation:
        logger.info("task operation=%s endpoint=%s state=released elapsed_ms=%.1f", operation["operation"],
                    operation["endpoint"], (time.monotonic()-operation["started"])*1000)


def _task_busy_details(jid):
    with _SWITCH_LOCK:
        ids = _task_scope_ids(jid)
        return dict(busy_reason="target_task_lock", busy_operations=[
            dict(operation=op["operation"], endpoint=op["endpoint"],
                 elapsed_ms=round((time.monotonic()-op["started"])*1000))
            for op in _TASK_OPERATIONS.values() if op["ids"] & ids])


_RERATE_CONTROL_PATHS = {"/api/ai_review/rerate", "/api/ai_review/rerate/cancel"}


def _rerate_control_request(job, jid):
    """CP16：补评自身会设置 job.worker_active；对同一任务进行中／排队／暂停的补评，放行重复提交（由路由返回 duplicate）
    与取消请求，其余写操作仍按「任务仍在处理」阻挡。返回 allow／mismatch／None。"""
    if request.path not in _RERATE_CONTROL_PATHS:
        return None
    if (getattr(job, "review_rerate", None) or {}).get("status") not in {"pending", "running", "paused"}:
        return None
    body = request.get_json(silent=True) or {}
    if (body.get("job_id") or jid) != jid:
        return "mismatch"
    return "allow"


_IMAGE_READ_ENDPOINTS = {"api_image", "api_image_original"}
_IMAGE_READ_PATHS = {"/api/image", "/api/image_original"}
_WRITE_INTENT: dict = {}  # 任务 id → 正在等待图片读取让出任务锁的写请求数（写者优先）


def _await_image_readers(jid, timeout=3.0, writer=False):
    """任务锁只被图片读取（缩略图／预览）占用时，短暂等待后再取锁（CP8 水印启动、CP10 推广到全部任务请求）。

    - 只要持锁者里出现写入、归档、激活或其他非图片读取，立即放弃并按「目标任务正忙」返回（写操作互斥不变）；
    - 超过 timeout 仍未取到同样返回忙，由界面按原方式提示与重试；
    - writer=True 时登记写意图：等待期间新到的图片读取先让写请求取锁，避免缩略图连续加载时写请求一直抢不到。
    """
    if writer:
        with _SWITCH_LOCK:
            for key in _task_scope_ids(jid):
                _WRITE_INTENT[key] = _WRITE_INTENT.get(key, 0) + 1
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            holders = _task_busy_details(jid)["busy_operations"]
            if any(op["operation"] != "read" or op["endpoint"] not in _IMAGE_READ_ENDPOINTS for op in holders):
                return None
            time.sleep(0.02)
            locks = _acquire_task_locks(jid)
            if locks is not None:
                return locks
        return None
    finally:
        if writer:
            with _SWITCH_LOCK:
                for key in _task_scope_ids(jid):
                    left = _WRITE_INTENT.get(key, 0) - 1
                    if left > 0:
                        _WRITE_INTENT[key] = left
                    else:
                        _WRITE_INTENT.pop(key, None)


def _yield_to_waiting_writer(jid, timeout=3.0):
    """图片读取遇到正在等待的写请求时先让行（有上限），之后照常取锁。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _SWITCH_LOCK:
            if not any(_WRITE_INTENT.get(key) for key in _task_scope_ids(jid)):
                return
        time.sleep(0.02)


def _acquire_task_locks(jid):
    ids = _task_scope_ids(jid)
    acquired = []
    for key in sorted(ids, key=lambda v: v or ""):
        lock = _task_lock_for(key)
        if not lock.acquire(blocking=False):
            for held in reversed(acquired):
                held.release()
            return None
        acquired.append(lock)
    return acquired


def _scoped_task_route():
    if request.path == "/api/start":
        data = request.get_json(silent=True)
        return isinstance(data, dict) and bool(data.get("redo_job_id"))
    return request.path.startswith("/api/ai_review") or request.path in {
        "/api/job", "/api/status", "/api/group", "/api/winners", "/api/auto_rejected",
        "/api/choose", "/api/kick", "/api/undo", "/api/skip_group", "/api/reopen_group",
        "/api/restore_rejected", "/api/confirm_prescreen", "/api/regroup", "/api/llm_suggest",
        "/api/image", "/api/image_original", "/api/skipped", "/api/preview_groups",
        "/api/grouping_progress", "/api/open_folder", "/api/watermark/preview", "/api/watermark/start",
        "/api/watermark/status", "/api/watermark/cancel", "/api/watermark/open_out_dir"}


def _bind_request_task():
    if not _scoped_task_route():
        return
    if request.path in {"/api/ai_review/scores/accept/status", "/api/ai_review/apply/status"}:
        return  # The operation ledger has its own short lock, never a task lock.
    if request.path == "/api/ai_review/rerate" and request.method == "GET":
        expected = request.headers.get("X-Task-ID") or request.args.get("job_id") or ACTIVE_JOB or ""
        if expected.startswith("project:"):
            return  # A merged view cannot run rerating; its idle status needs no write lock.
    if request.path == "/api/ai_review/scores/accept" and request.method == "POST":
        replay = _accept_replay()
        if replay is not None:
            return replay
    if request.path == "/api/ai_review/apply" and request.method == "POST":
        replay = _archive_replay()
        if replay is not None:
            return replay
    expected = request.headers.get("X-Task-ID") or request.args.get("job_id")
    if request.path in {"/api/watermark/status", "/api/watermark/cancel"}:
        # 水印导出状态由 _WATERMARK_LOCK 保护；查询与取消只需任务身份，不占任务锁，
        # 完成页缩略图（/api/image）读取期间也能查询进度、停止导出（CP8 锁竞争修复）。
        with _SWITCH_LOCK:
            jid = expected or ACTIVE_JOB
            if request.method == "POST" and expected and jid != ACTIVE_JOB:
                return jsonify(error="当前任务已切换，请刷新后再操作", code="TASK_MISMATCH", job_id=jid), 409
        g.task_id = jid
        return
    with _SWITCH_LOCK:
        jid = expected or ACTIVE_JOB
        if jid and jid.startswith("project:"):
            job = JOB if ACTIVE_JOB == jid else _PROJECT_VIEWS.get(jid, (None, None))[0]
            state = SESSION if ACTIVE_JOB == jid else _PROJECT_VIEWS.get(jid, (None, None))[1]
        else:
            job = JOBS.get(jid) if jid else JOB
            state = SESSIONS.get(jid) if jid else SESSION
            if jid == ACTIVE_JOB:
                state = SESSION
        if request.method == "POST" and expected and jid != ACTIVE_JOB:
            return jsonify(error="当前任务已切换，请刷新后再操作", code="TASK_MISMATCH", job_id=jid), 409
        if expected and job is None:
            return jsonify(error="任务不存在", code="TASK_NOT_FOUND", job_id=jid), 404
        snapshot = getattr(state, "_review_image_snapshot", None) or getattr(job, "_review_image_snapshot", None)
        if request.path == "/api/image" and snapshot is not None:
            if (snapshot[0] != (jid or "")
                    or any(JOBS.get(key) is not child for key, child in snapshot[1])):
                return jsonify(error="任务部分已变化，请重新打开", code="TASK_MISMATCH", job_id=jid), 409
            g.task_id = jid
            g.task_view = dict(JOB=job, SESSION=state)
            g.review_image_snapshot = snapshot
            return
        task_lock = _task_lock_for(jid)
    image_read = request.method == "GET" and request.path in _IMAGE_READ_PATHS
    if image_read:
        _yield_to_waiting_writer(jid)
    task_locks = _acquire_task_locks(jid)
    if task_locks is None:
        # 持锁者只有图片读取时短暂等待（初筛确认、接受、写入、水印开始等都适用）；真正的写冲突仍立即返回忙。
        task_locks = _await_image_readers(jid, writer=request.method == "POST")
    if task_locks is None:
        return jsonify(error="目标任务正在保存或处理，请等待当前操作完成后重试", code="TASK_BUSY", job_id=jid,
                       **_task_busy_details(jid)), 409
    with _SWITCH_LOCK:
        if request.method == "POST" and jid != ACTIVE_JOB:
            for held in reversed(task_locks):
                held.release()
            return jsonify(error="当前任务已切换，请刷新后再操作", code="TASK_MISMATCH", job_id=jid), 409
        if request.method == "POST" and job and job.worker_active:
            rerate_control = _rerate_control_request(job, jid)
            if rerate_control == "mismatch":
                for held in reversed(task_locks):
                    held.release()
                return jsonify(error="补评请求与当前任务不一致，请刷新后再操作", code="TASK_MISMATCH", job_id=jid), 409
            if rerate_control != "allow":
                for held in reversed(task_locks):
                    held.release()
                return jsonify(error="该任务仍在处理，请稍后操作", code="TASK_BUSY", job_id=jid), 409
        if jid and not jid.startswith("project:"):
            state = SESSION if jid == ACTIVE_JOB else SESSIONS.get(jid)
        g.task_lock = task_lock
        g.task_locks = task_locks
        g.task_id = jid
        g.task_operation = _register_task_operation(jid, "write" if request.method == "POST" else "read")
        g.task_view = dict(JOB=job, SESSION=state, LAST_INFOS=INFOS_BY_JOB.get(jid) if jid != ACTIVE_JOB else LAST_INFOS)
        g.source_roots_token = source_relocation.bind(state)
        _TASK_READERS[jid] = _TASK_READERS.get(jid, 0) + 1
    if state is not None and (state.tycoon_ai or state.pipeline_version):
        _refresh_merged_groups(state)
        _publish_review_images(state)
        if request.path == "/api/image":
            g.review_image_snapshot = state._review_image_snapshot
    if getattr(state, "_part_sessions", None):
        if not set(state._part_sessions) <= JOBS.keys():
            return jsonify(error="任务部分已变化，请重新打开", code="TASK_MISMATCH"), 409
        if request.path in {"/api/regroup", "/api/ai_review/rerate", "/api/llm_suggest"}:
            return jsonify(error="需要重新分析时，请进入所属部分操作"), 409


@app.after_request
def _task_response(response):
    if response.is_json:
        payload = response.get_json(silent=True)
        if isinstance(payload, dict):
            if hasattr(g, "task_id"):
                if request.path != "/api/start" or not payload.get("ok"):
                    payload["job_id"] = g.task_id
                state = _task_view("SESSION", globals().get("SESSION"))
                job = _task_view("JOB", globals().get("JOB"))
                if "file_check_mode" in payload and (state is not None or job is not None):
                    modes = _operation_modes(state or job)
                    payload["operation_check_mode"] = next(iter(modes)) if len(modes) == 1 else "mixed"
            if request.path == "/api/start" and payload.get("job_id") in JOBS:
                job = JOBS[payload["job_id"]]
                payload.update(archive_root=job.archive_root, archive_parent=job.archive_parent,
                               archive_layout=job.archive_layout)
            response.set_data(app.json.dumps(payload))
    return response


@app.teardown_request
def _unbind_request_task(error):
    roots = g.pop("source_roots_token", None)
    if roots is not None:
        source_relocation.reset(roots)
    task_lock = g.pop("task_lock", None)
    if task_lock:
        with _SWITCH_LOCK:
            jid = g.task_id
            _TASK_READERS[jid] -= 1
        for held in reversed(g.pop("task_locks", [task_lock])):
            held.release()
        _release_task_operation(g.pop("task_operation", None))


_PROJECT_VIEWS = {}


def _invalidate_switches():
    global _SWITCH_GENERATION
    with _SWITCH_LOCK:
        _SWITCH_GENERATION += 1
        for record in _SWITCH_REQUESTS.values():
            if record["state"] == "pending":
                record.update(state="superseded", code="SWITCH_SUPERSEDED", error="任务已重新选择", http_status=409)


def _switch_reply(record):
    with _SWITCH_LOCK:
        return dict(record, switch_epoch=_SWITCH_EPOCH, current_job_id=ACTIVE_JOB,
                    current_activation_id=_ACTIVATION_ID, latest_seq=_SWITCH_SEQ)


def _prepare_activation(jid):
    if jid.startswith("project:"):
        job, state = _merged_result_job(jid.removeprefix("project:"))
        infos = [info for child in state._part_sessions.values() for info in _infos_from_state(child)]
        return job, state, infos
    job = JOBS.get(jid)
    if job is None:
        raise KeyError(jid)
    state = SESSIONS.get(jid)
    infos = INFOS_BY_JOB.get(jid)
    if state is None and not job.worker_active and job.status not in _RUNNING_STATUSES and job.status not in {"queued", "part-paused"}:
        memory = _load_session_memory(job)
        if memory:
            state, infos = memory
        else:
            path = state_path(job.folder, jid)
            state = load_state(job.folder, jid)
            if state is None and path.is_file():
                raise ValueError("任务快照损坏")
            if state is not None and state.job_id and state.job_id != jid:
                state = None
            if state:
                infos = _infos_from_state(state)
                # Rebuild phase outside the switch lock; publish fields only with the commit.
                recovered = copy.copy(job)
                recovered.pipeline_version = state.pipeline_version
                _inherit_archive(recovered, state)
                recovered.status = "done"
                recovered.done = recovered.total = sum(len(group.images) for group in state.groups)
                recovered.scan_done = recovered.scan_total = recovered.total
                recovered.finished_at, recovered.error = time.time(), None
                _sync_session_phase(recovered, state)
                state._activation_job_fields = {name: getattr(recovered, name) for name in (
                    "pipeline_version", "selection_config", "operation_check_mode", "archive_parent", "archive_owner", "archive_root", "archive_layout",
                    "status", "session_phase", "label", "done", "total", "scan_done", "scan_total", "finished_at", "error")}
        if state is None and job.status.startswith("done"):
            raise ValueError("任务结果尚未可读取")
    return job, state, infos


@app.route("/api/activate", methods=["GET", "POST"])
def api_activate():
    global SESSION, JOB, ACTIVE_JOB, LAST_INFOS, _SWITCH_SEQ, _SWITCH_GENERATION, _ACTIVATION_ID
    if request.method == "GET":
        rid = request.args.get("request_id")
        epoch = request.args.get("switch_epoch")
        with _SWITCH_LOCK:
            if epoch and epoch != _SWITCH_EPOCH:
                return jsonify(state="unknown", code="SWITCH_EPOCH_MISMATCH", switch_epoch=_SWITCH_EPOCH,
                               job_id=ACTIVE_JOB, latest_seq=_SWITCH_SEQ), 409
            if not rid:
                return jsonify(switch_epoch=_SWITCH_EPOCH, job_id=ACTIVE_JOB,
                               activation_id=_ACTIVATION_ID, latest_seq=_SWITCH_SEQ)
            return jsonify(_switch_reply(_SWITCH_REQUESTS.get(rid, dict(state="unknown", request_id=rid))))
    data = request.get_json(silent=True) or {}
    jid = data.get("job_id")
    if not isinstance(jid, str) or not jid.strip():
        return jsonify(state="failed", code="TASK_NOT_FOUND", error="任务不存在"), 404
    jid = jid.strip()
    modern = any(k in data for k in ("switch_epoch", "switch_seq", "request_id"))
    rid, seq = data.get("request_id"), data.get("switch_seq")
    with _SWITCH_LOCK:
        if modern and data.get("switch_epoch") != _SWITCH_EPOCH:
            return jsonify(state="failed", code="SWITCH_EPOCH_MISMATCH", error="后端已重启，请重新核对任务",
                           switch_epoch=_SWITCH_EPOCH, latest_seq=_SWITCH_SEQ), 409
        if modern and (not isinstance(rid, str) or not 0 < len(rid) <= 160 or type(seq) is not int or seq <= 0):
            return jsonify(state="failed", code="INVALID_SWITCH", error="切换参数无效"), 400
        if not modern:
            rid, seq = uuid.uuid4().hex, _SWITCH_SEQ + 1
        existing = _SWITCH_REQUESTS.get(rid)
        if existing:
            if existing["job_id"] != jid or existing["switch_seq"] != seq:
                return jsonify(state="failed", code="REQUEST_ID_CONFLICT", error="请求标识与原参数不匹配"), 409
            return jsonify(_switch_reply(existing)), (202 if existing["state"] == "pending" else existing["http_status"])
        record = dict(job_id=jid, request_id=rid, switch_seq=seq, state="pending", http_status=202)
        _SWITCH_REQUESTS[rid] = record
        if seq <= _SWITCH_SEQ:
            record.update(state="superseded", code="SWITCH_SUPERSEDED", error="已有更新的任务选择", http_status=409)
            return jsonify(_switch_reply(record)), 409
        _SWITCH_SEQ = seq
        _SWITCH_GENERATION += 1
        generation = _SWITCH_GENERATION
        for old in _SWITCH_REQUESTS.values():
            if old is not record and old["state"] == "pending":
                old.update(state="superseded", code="SWITCH_SUPERSEDED", error="已有更新的任务选择", http_status=409)
    started = time.monotonic()
    acquired = _acquire_task_locks(jid)
    operation = _register_task_operation(jid, "activate") if acquired else None
    busy = {}
    try:
        if not acquired:
            busy = _task_busy_details(jid)
            raise BlockingIOError("目标任务正忙")
        job, state, infos = _prepare_activation(jid)
        # Never wait for the legacy global lock while holding the intent lock.
        if not LOCK.acquire(blocking=False):
            busy = dict(busy_reason="global_commit_lock", busy_operations=[])
            raise BlockingIOError("任务状态正忙")
        try:
            with _SWITCH_LOCK:
                if generation != _SWITCH_GENERATION:
                    record.update(state="superseded", code="SWITCH_SUPERSEDED", error="已有更新的任务选择", http_status=409)
                elif not jid.startswith("project:") and JOBS.get(jid) is not job:
                    record.update(state="failed", code="TASK_NOT_FOUND", error="任务记录已变化", http_status=404)
                else:
                    if jid.startswith("project:"):
                        parts = list(state._part_sessions)
                        previous = {key: JOBS[key].project_merged for key in parts}
                        try:
                            for key in parts:
                                JOBS[key].project_merged = True
                            save_jobs_registry(force=True, strict=True)
                        except Exception:
                            for key, value in previous.items():
                                JOBS[key].project_merged = value
                            raise
                    if state is not None:
                        for name, value in getattr(state, "_activation_job_fields", {}).items():
                            setattr(job, name, value)
                        state.__dict__.pop("_activation_job_fields", None)
                        SESSIONS[jid] = state
                        if infos is not None:
                            INFOS_BY_JOB[jid] = infos
                    if jid.startswith("project:"):
                        _PROJECT_VIEWS[jid] = (job, state)
                    JOB, SESSION, LAST_INFOS, ACTIVE_JOB = job, state, infos, jid
                    _ACTIVATION_ID = uuid.uuid4().hex
                    record.update(ok=True, state="committed", activation_id=_ACTIVATION_ID, http_status=200)
        finally:
            LOCK.release()
        # Advisory queue priority must not wait behind directory/network I/O.
        if record["state"] == "committed":
            PART_QUEUE.prioritize(jid)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        with _SWITCH_LOCK:
            if record["state"] == "pending":
                code = "TASK_BUSY" if busy else "TASK_NOT_FOUND" if isinstance(exc, KeyError) else "SNAPSHOT_UNAVAILABLE"
                record.update(state="failed", code=code, error="任务正忙，请稍后重试" if code == "TASK_BUSY" else "任务记录暂时无法读取，已保留原数据，请重试",
                              http_status=404 if code == "TASK_NOT_FOUND" else 409)
                if code == "TASK_BUSY" and busy:
                    record.update(busy, error=("目标任务正在保存或处理，请等待当前操作完成后重新打开合并结果"
                                  if busy["busy_reason"] == "target_task_lock" else
                                  "正在提交其他任务状态，请稍后重新打开任务"))
    finally:
        if acquired:
            for held in reversed(acquired):
                held.release()
        _release_task_operation(operation)
        logger.info("activate request=%s seq=%s state=%s busy_reason=%s busy_operations=%s elapsed_ms=%.1f", rid, seq, record["state"],
                    record.get("busy_reason", ""), record.get("busy_operations", []), (time.monotonic()-started)*1000)
    return jsonify(_switch_reply(record)), record["http_status"]


def _processing_progress(job):
    """显示进度与业务状态分离，缓存阶段不能复用已完成的扫描计数。"""
    stage, label, done, total, unit, path = "scan", "扫描照片", job.scan_done or job.done, job.scan_total or job.total, "张", ""
    if not job.pairing_complete:
        prep = job.preparation_progress
        stage, label, done, total, unit, path = ("preparation", "第一步 · 准备照片",
            prep.get("done", 0), len(job.input_candidates or []), "组", prep.get("path", ""))
        label = f"{prep.get('label', label)} · 已缓存 {prep.get('cached', 0)} 张"
        if prep.get('failures'):
            label += f" · {len(prep['failures'])} 张暂无法读取"
    elif job.cache_active:
        stage, label = "cache", "缓存照片"
        done, total, path = job.thumb_done + job.thumb_failed, job.thumb_total, job.cache_current
    elif job.ai_stage and job.ai_total:
        stage = job.ai_stage
        label = {"grouping": "识别相似照片与连拍", "picking": "组内选优", "scoring": "照片评级"}.get(stage, "分析照片")
        done, total = job.ai_done, job.ai_total
        unit = "组" if stage == "picking" else "张"
        local = job.local_grouping_progress or {}
        if stage == "grouping" and local.get("phase"):
            label, done, total = local.get("label", label), local.get("done", 0), local.get("total", 0)
            unit, path = local.get("unit", "项"), local.get("path", "")
    elif job.photo_items and job.status in ("hashing", "grouping"):
        stage, label = "local", job.label or "本地分析"
        # 只有逐张测量确有计数；聚类/加载等阶段不能冒用扫描的100%。
        done, total = (job.done, job.total) if job.label == "本地技术与推荐测量" else (0, 0)
    if job.status.startswith("done"):
        stage, label, done, total = "done", "当前任务处理完成", 1, 1
    elif job.status == "queued":
        stage, label, done = "queued", job.label or "等待电脑资源", 0
    return {"stage": stage, "label": label, "done": max(0, done or 0), "total": max(0, total or 0),
            "unit": unit, "path": path,
            "paused": job.status in ("paused", "part-paused", "cancelled", "interrupted", "error", "queued"),
            "failed": job.status == "error", "halt_reason": job.preparation_progress.get("halt_reason", ""),
            "part_index": job.part_index, "part_count": job.part_count}


@app.route("/api/job/photos")
def api_job_photos():
    JOB = _task_view("JOB", globals()["JOB"])
    job_id = request.args.get("job_id", "")
    job = JOBS.get(job_id) if job_id else JOB
    if job is None:
        return jsonify({"error": "任务不存在"}), 404
    try:
        offset = max(0, int(request.args.get("offset", 0)))
        limit = max(1, min(200, int(request.args.get("limit", 100))))
    except (ValueError, TypeError):
        return jsonify({"error": "无效分页参数"}), 400
    items = job.photo_items or job.input_manifest or job.input_candidates or []
    # 引用变化时更新索引；普通轮询/翻页不再遍历全部照片和分组。
    cache = getattr(job, "_display_index", None)
    if cache is None or cache[0] is not items or cache[1] != len(items):
        cache = (items, len(items), {item["path"]: i for i, item in enumerate(items)})
        job._display_index = cache
    target = request.args.get("path", "")
    position = cache[2].get(target) if target else None
    if position is not None:
        offset = position // limit * limit
    groups = getattr(job, "_display_groups", None)
    if groups is None or groups[0] is not job.wall_groups:
        mapped = {}
        for group in job.wall_groups.values():
            paths = group.get("paths", [])
            selected = [p for p in (group.get("selected") or []) if p in paths]
            best = group.get("best") if group.get("best") in paths else next(iter(selected), None)
            runner = group.get("runner_up")
            if runner not in paths or runner == best:
                runner = next((p for p in selected if p != best), None)
            for path in group.get("paths", []):
                mapped[path] = {"id": group.get("id"), "number": group.get("number"),
                                "count": len(group.get("paths", [])),
                                "rank": (1 if path == best else 2 if path == runner else None),
                                "recommended": path in (group.get("selected") or [group.get("best")])}
        groups = (job.wall_groups, mapped)
        job._display_groups = groups
    page = []
    preparation_failures = dict(job.preparation_progress.get("failures", []))
    for index in range(offset, min(len(items), offset + limit)):
        item = dict(items[index])
        item["index"] = index
        item.setdefault("name", Path(item["path"]).name)
        failure = preparation_failures.get(item["path"])
        if failure:
            item["thumb_error"] = failure
        if not job.photo_items and job.input_candidates is not None:
            prepared = photo_cache.lookup(item["path"], file_check_mode=job.file_check_mode)
            if prepared:
                item.update(thumb_ready=True, thumb_url=_img_url(item["path"], 384),
                            metadata=(prepared.get("source_metadata") or {}).get("exif_summary") or {})
        if "metadata" not in item:
            record = (photo_cache.lookup(item["path"], file_check_mode=job.file_check_mode) or {}) if job.photo_items else {}
            item["metadata"] = (record.get("source_metadata") or {}).get("exif_summary") or {}
            if job.photo_items:
                items[index]["metadata"] = item["metadata"]
        item["group"] = groups[1].get(item["path"])
        item["event"] = job.score_events.get(item["path"])
        page.append(item)
    return jsonify({"job_id": job.job_id, "offset": offset, "total": len(items), "position": position, "items": page})


@app.route("/api/job")
def api_job():
    JOB = _task_view("JOB", globals()["JOB"])
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if JOB is not None:
        with _state_lock():
            _repair_terminal_job(JOB)
        if JOB.job_id in JOBS:
            task_statistics.heartbeat(JOB)
    if JOB is None:
        return jsonify({"status": "idle"})
    if request.args.get("ratings_only") == "1":
        # A running task has no editable review session yet.
        completed = []
        for event in list(JOB.score_events.values()):
            score = event.get("ai")
            if not isinstance(score, dict) or score.get("score_status") == "analyzing" or _score_requires_review(score):
                continue
            completed.append({"path": event["path"], "name": event.get("name"), "score": score})
        return jsonify(job_id=JOB.job_id, status=JOB.status, ratings=completed)
    # 前端可传 since=N 拉增量；默认给最近 30 条
    try:
        since = int(request.args.get("since", "0"))
    except ValueError:
        since = 0
    pending_events = [e for e in JOB.recent_events if e.get("seq", 0) > since]
    events = pending_events[-30:]
    # 环形日志只保存最近事件；首次打开或落后时补齐每张照片的最新评分。
    compact = request.args.get("compact") == "1"
    snapshots = list(JOB.score_events.values()) if not compact and (since <= 0 or len(pending_events) > 30 or
        (JOB.event_seq > since and (not events or events[0]["seq"] > since + 1))) else []
    rejected_total = sum(1 for e in JOB.recent_events if e.get("reject"))
    return jsonify({
        "status": JOB.status,
        "project_id": JOB.project_id, "part_index": JOB.part_index, "part_count": JOB.part_count,
        "merged": bool(getattr(SESSION, "_part_sessions", None)),
        "session_phase": JOB.session_phase,
        "folder": JOB.folder,
        "source_offline": JOB.source_offline, "pending_sources": list(JOB.pending_sources),
        "dry_run": JOB.dry_run,
        "mode": JOB.mode,
        "engine": JOB.engine,
        "prescreen_enabled": JOB.prescreen_enabled,
        "prescreen_strength": JOB.prescreen_strength,
        "file_types": list(JOB.file_types or ["jpg", "hif", "raw"]),
        "prefer_preview": bool(JOB.prefer_preview),
        "done": JOB.done,
        "total": JOB.total,
        "scan_done": JOB.scan_done,
        "scan_total": JOB.scan_total,
        "ai_stage": JOB.ai_stage,
        "scoring_progress": JOB.scoring_progress,
        "wall_groups": [] if compact else list(JOB.wall_groups.values()),
        "display_progress": _processing_progress(JOB),
        "photo_count": len(JOB.photo_items or JOB.input_manifest or JOB.input_candidates or []),
        "preparation_pending": not JOB.pairing_complete,
        "preparation_progress": JOB.preparation_progress,
        "local_grouping_progress": JOB.local_grouping_progress,
        "ai_done": JOB.ai_done,
        "ai_total": JOB.ai_total,
        "ai_run_done": max(0, JOB.ai_done - JOB.ai_run_baseline),
        "scoring_snapshot_id": JOB.scoring_snapshot_id,
        "scoring_snapshot_seq": JOB.scoring_snapshot_seq,
        "ai_batch_done": JOB.ai_batch_done,
        "ai_batch_total": JOB.ai_batch_total,
        "score_granularity": JOB.score_granularity,
        "score_scope": JOB.score_scope,
        "score_image_side": JOB.score_image_side,
        "pipeline_version": JOB.pipeline_version,
        "selection_config": JOB.selection_config,
        "file_check_mode": JOB.file_check_mode,
        "archive_parent": JOB.archive_parent,
        "archive_root": JOB.archive_root,
        "archive_layout": JOB.archive_layout,
        "performance_profile": JOB.performance_profile,
        "group_strictness": JOB.group_strictness,
        "score_profile": JOB.score_profile,
        "raw_relax": JOB.raw_relax,
        "genre_hint": JOB.genre_hint,
        "recursive": JOB.recursive,
        "autosave_status": JOB.autosave_status,
        "autosave_at": JOB.autosave_at,
        "checkpoint_stage": JOB.checkpoint_stage,
        "checkpoint_completed": JOB.checkpoint_completed,
        "checkpoint_unit": JOB.checkpoint_unit,
        "retry_status": JOB.request_control.retry_status() if JOB.request_control else {},
        "pause_reason": JOB.pause_reason,
        "error_kind": getattr(JOB.request_control, "error_kind", "") or JOB.api_error_kind,
        "api_popup": _api_account_popup(JOB),
        "can_skip_content": bool(JOB.request_control and JOB.request_control.paused and
                                 getattr(JOB.request_control, "error_kind", "") == "content_rejected"),
        "failure_summary": getattr(JOB.request_control, "failure_summary", {}),
        "llm_provider": JOB.llm_provider,
        "llm_base_url": JOB.llm_base_url,
        "llm_pool": JOB.llm_pool,
        "paused_at": JOB.paused_at,
        "rate_limit_retries": JOB.rate_limit_retries,
        "api_error": JOB.api_error,
        "job_id": JOB.job_id,
        "worker_active": JOB.worker_active,
        "llm_model": JOB.llm_model,
        "photo_items": [] if compact else list(JOB.photo_items or []),
        "thumb_done": JOB.thumb_done,
        "thumb_total": JOB.thumb_total,
        "thumb_failed": JOB.thumb_failed,
        "ai_elapsed": (
            round((time.time() - JOB.ai_stage_started), 1)
            if JOB.ai_stage_started and JOB.status == "grouping" else 0
        ),
        "label": JOB.label,
        "error": JOB.error,
        "skipped_count": len(JOB.skipped),
        "skipped_sample": _skipped_sample(JOB.skipped[:8]),
        "elapsed": (JOB.finished_at or time.time()) - (JOB.started_at or time.time()),
        "events": events,
        "score_events": snapshots,
        "event_seq": JOB.event_seq,
        "rejected_running": rejected_total,
        "work_dir": str(work_dir(JOB.folder)),
        "original_writable": str(work_dir(JOB.folder)) == JOB.folder,
    })


@app.route("/api/status")
def api_status():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"ready": False})
    finished = sum(1 for g in SESSION.groups if g.finished)
    applied = sum(1 for g in SESSION.groups if g.applied)
    winners = sum((1 if g.winner else 0) + len(g.extra_winners) for g in SESSION.groups)
    losers = sum(len(g.losers) for g in SESSION.groups)
    levels_layout = SESSION.tycoon_ai and SESSION.selection_config.get("archive_layout") == "levels_0123"
    if levels_layout:
        from pic_selecter.rating_decisions_v2 import archive_level
        levels = [archive_level(g, p) for g in SESSION.groups for p in g.images]
        winners = sum(level is not None and level > 0 for level in levels)
        losers = sum(level == 0 for level in levels)
        finished = sum(g.finished or g.applied for g in SESSION.groups)
    image_count = sum(len(g.images) for g in SESSION.groups)
    if image_count == 0 and (SESSION.prescreen_rejected or not SESSION.prescreen_reviewed):
        image_count = len(_infos_from_memory_or_cache(SESSION.folder))
    auto_rejected = (
        len(SESSION.prescreen_rejected) or
        sum(len(g.auto_rejected) for g in SESSION.groups)
    )
    auto_restored = (
        len(SESSION.prescreen_restored) or
        sum(len(g.manual_restored) for g in SESSION.groups)
    )
    multi = sum(1 for g in SESSION.groups if len(g.images) > 1)
    finished_multi = sum(1 for g in SESSION.groups
                         if (g.finished or (levels_layout and g.applied)) and len(g.images) > 1)
    unfinished = len(SESSION.groups) - finished
    selection_started = (
        SESSION.current_group > 0 or
        any(g.finished and len(g.images) > 1 and not g.auto_selected for g in SESSION.groups)
    )
    # A1.1 新增状态
    ai_confirmed = sum(1 for g in SESSION.groups if getattr(g, "review_status", "") == "confirmed"
                       or (levels_layout and g.applied))
    ai_pending_confirm = sum(1 for g in SESSION.groups
                             if getattr(g, "ai_picked", False)
                             and getattr(g, "review_status", "") != "confirmed"
                             and not (levels_layout and g.applied))
    completed = [group.finished for group in SESSION.groups]
    if levels_layout:
        from pic_selecter.rating_decisions_v2 import progress as rating_progress
        records = [rating_progress(SESSION, g) for g in SESSION.groups]
        completed = [group.finished or record["confirmed"] for group, record in zip(SESSION.groups, records)]
        finished = sum(g.finished or record["confirmed"] for g, record in zip(SESSION.groups, records))
        applied = sum(record["complete"] for record in records)
        unfinished = len(SESSION.groups) - finished
        finished_multi = sum((g.finished or record["confirmed"]) and len(g.images) > 1
                             for g, record in zip(SESSION.groups, records))
        ai_confirmed = sum(record["confirmed"] for record in records)
        ai_pending_confirm = len(SESSION.groups) - ai_confirmed
    ai_applied_groups = applied
    first_unfinished = next(({"index": i, "size": len(group.images)}
                             for i, (group, is_done) in enumerate(zip(SESSION.groups, completed), 1)
                             if not is_done), None)
    return jsonify({
        "ready": True,
        "folder": SESSION.folder,
        "dry_run": SESSION.dry_run,
        "mode": SESSION.mode,
        "engine": SESSION.engine,
        "total_groups": len(SESSION.groups),
        "image_count": image_count,
        "multi_groups": multi,
        "finished_groups": finished,
        "finished_multi_groups": finished_multi,
        "applied_groups": applied,
        "winner_count": winners,
        "loser_count": losers,
        "current_group": SESSION.current_group,
        "unfinished_groups": unfinished,
        "first_unfinished_group": first_unfinished,
        "result_directory": str(_result_directory(SESSION)),
        "has_archive_results": SESSION.mode in {"copy", "move"} and any(
            group.move_log or group.applied for group in SESSION.groups),
        "archive_result_files": sum(entry.get("undo_status") != "restored"
                                    for group in SESSION.groups for entry in group.move_log),
        "archive_photos": _archive_photo_progress(SESSION),
        "archive_target": _archive_target_state(SESSION),
        "arena_write_pending": not SESSION.tycoon_ai and any(
            item.finished and not item.applied and item.decision_source == "manual_arena" for item in SESSION.groups),
        "threshold_near": SESSION.threshold_near,
        "threshold_far": SESSION.threshold_far,
        "near_seconds": SESSION.near_seconds,
        "prescreen_enabled": SESSION.prescreen_enabled,
        "prescreen_strength": SESSION.prescreen_strength,
        "prescreen_reviewed": SESSION.prescreen_reviewed,
        "prescreen_auto_rejected_count": auto_rejected,
        "prescreen_restored_count": auto_restored,
        "prescreen_pending_count": max(0, auto_rejected - auto_restored),
        "selection_started": selection_started,
        "work_dir": str(work_dir(SESSION.folder)),
        "original_writable": str(work_dir(SESSION.folder)) == SESSION.folder,
        "llm_model": SESSION.llm_model or "",
        "photo_items": list(SESSION.photo_items or []),
        "tycoon_ai": bool(getattr(SESSION, "tycoon_ai", False)),
        "pipeline_version": SESSION.pipeline_version,
        "selection_config": SESSION.selection_config,
        "file_check_mode": SESSION.file_check_mode,
        "archive_parent": SESSION.archive_parent,
        "archive_root": SESSION.archive_root,
        "archive_layout": SESSION.archive_layout,
        "ai_reviewed": bool(getattr(SESSION, "ai_reviewed", False)),
        "ai_pending_groups": ai_pending_confirm,
        "ai_confirmed_groups": ai_confirmed,
        "ai_applied_groups": ai_applied_groups,
        "preferences": {
            "decisions": SESSION.pref_decisions,
            "aesthetic_chosen": SESSION.pref_aesthetic_chosen,
            "aesthetic_passed": SESSION.pref_aesthetic_passed,
            "sharper_chosen": SESSION.pref_sharper_chosen,
            "sharper_passed": SESSION.pref_sharper_passed,
            "brighter_chosen": SESSION.pref_brighter_chosen,
            "brighter_passed": SESSION.pref_brighter_passed,
        },
    })


def _img_url(path: str, w: int = 600) -> str:
    from urllib.parse import quote
    state = _task_view("SESSION", globals()["SESSION"])
    jid = getattr(g, "task_id", None) if has_request_context() else None
    jid = jid or getattr(state, "job_id", "") or ACTIVE_JOB or ""
    return f"/api/image?w={w}&path={quote(path)}&job_id={quote(jid)}"


def _serialize_ai_score(sc) -> Optional[dict]:
    """精简评分详情给前端复核页（含「修」标记）。"""
    if not sc:
        return None
    from pic_selecter.scoring_pipeline_v42 import genre_fields
    genre = genre_fields(sc.get("profile") or sc)
    return {
        **genre,
        "genre": genre.get("genre") or sc.get("genre", ""),
        "total_score": sc.get("total_score"),
        "stars": sc.get("stars"),
        "star_mapping": sc.get("star_mapping", "123"),
        "verdict": sc.get("verdict", ""),
        "reason": sc.get("reason", ""),
        "reason_zh": sc.get("reason_zh", ""),
        "flaws": sc.get("flaws", ""),
        "fixable": sc.get("fixable", ""),
        "adjustable": sc.get("adjustable", []) or [],
        "raw_available": sc.get("raw_available", False),
        "skeleton_hits": sc.get("skeleton_hits", []) or [],
        "scores": sc.get("scores", {}) or {},
        "local_technical": sc.get("local_technical"),
        "technical_score": sc.get("technical_score"),
        "art_score": sc.get("art_score"),
        "dimension_sources": sc.get("dimension_sources", {}),
        "dimension_evidence": sc.get("dimension_evidence", {}) or {},
        "highlights": sc.get("highlights", []) or [],
        "score_status": sc.get("score_status", "scored" if sc.get("total_score") is not None else "needs_review"),
        "review_required": _score_requires_review(sc),
        "rubric_version": sc.get("rubric_version", "legacy"),
        "raw_total_score": sc.get("raw_total_score"),
        "score_band": sc.get("score_band", ""),
        "calibration": sc.get("calibration", ""),
        "missing_dims": sc.get("missing_dims", []) or [],
        "decision_reason": sc.get("decision_reason", ""),
        "pass_line": sc.get("pass_line"),
        "score_profile": sc.get("score_profile", ""),
        "raw_relax": bool(sc.get("raw_relax")),
        "fallback": bool(sc.get("fallback")),
        "local_reject": bool(sc.get("local_reject")),
        **{k: sc[k] for k in ("image_side", "local_technical", "request_meta", "cache_hit", "model", "review_reasons",
                              "photo_id", "evaluation_id", "status", "provisional_score", "review_status", "calibration_status",
                              "primary", "secondary", "profile_id", "raw_score", "current_score", "tolerance_credit",
                              "effective_issue_penalties", "rounds", "candidate_memberships", "score_range", "ranking_scope", "art_assessments", "scoring_protocol", "problem_records",
                              "classification_status", "dimension_progress", "partial_observations", "dimension_active", "request_failed", "error_kind", "grouping_pending",
                              "ordinal_result", "prediction", "confidence", "aesthetic_level", "experiment_id", "prompt_hash", "original_stars", "connection_id", "connection_name",
                              "rating_origin", "same_tier_alternate", "local_rank") if k in sc},
    }


@app.route("/api/ai_review")
def api_ai_review():
    """土豪模式 v2：返回完整照片网格及 AI 分组/选最佳/评分状态。"""
    JOB = _task_view("JOB", globals()["JOB"])
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"ready": False}), 400
    if not getattr(SESSION, "tycoon_ai", False):
        return jsonify({"ready": False, "tycoon_ai": False}), 400
    _refresh_merged_groups(SESSION)
    from pic_selecter.grouper import RAW_EXTS
    from pic_selecter.rating_decisions_v2 import (view as rating_view, archive_level,
        progress as rating_progress, archive_status as ratings_archive_status)
    from pic_selecter.scoring_v42 import memberships
    from pic_selecter.rating_decisions_v2 import saved_photo_id
    from pic_selecter.scoring_pipeline_v42 import genre_fields
    try:
        saved_stages = _read_job_checkpoint(SESSION.folder, SESSION.job_id).get("checkpoint", {}).get("v42_stages", {})
    except (OSError, ValueError, TypeError):
        saved_stages = {}
    for group in SESSION.groups:
        for path in group.images:
            score = group.ai_scores.get(path)
            stage = saved_stages.get(path) or {}
            if (isinstance(score, dict) and not score.get("primary") and stage.get("profile")
                    and (not score.get("evaluation_id") or score.get("evaluation_id") == stage.get("evaluation_id"))):
                score.update(genre_fields(stage["profile"]))
    all_scores = [sc for group in SESSION.groups for p, sc in group.ai_scores.items() if isinstance(sc, dict) and sc.get("photo_id")]
    memberships(all_scores, len({p for group in SESSION.groups for p in group.images}))
    groups_out = []
    levels_layout = SESSION.selection_config.get("archive_layout") == "levels_0123"
    photo_source = getattr(SESSION, "photo_items", None) or getattr(JOB, "photo_items", []) or []
    if not photo_source:
        # 兼容 20261014c 之前生成的旧 state：从 session 分组顺序恢复完整照片清单。
        seen = set()
        recovered = []
        for group in SESSION.groups:
            for path in group.images:
                if path in seen:
                    continue
                seen.add(path)
                recovered.append({
                    "index": len(recovered),
                    "path": path,
                    "name": Path(path).name,
                    "thumb_url": _img_url(path, 512),
                    "thumb_ready": False,
                })
        photo_source = recovered
    photo_by_path = {x.get("path"): x for x in photo_source if x.get("path")}
    grid_index = {}
    for i, (p, x) in enumerate(photo_by_path.items()):
        try:
            grid_index[p] = int(x.get("index", i))
        except (TypeError, ValueError):
            grid_index[p] = i
    apply_blockers = {}
    for problem in _apply_precheck(SESSION):
        apply_blockers.setdefault(problem["group_index"], []).append(problem["reason"])
    for idx, g in enumerate(SESSION.groups):
        owner = _group_owner(SESSION, g)
        winner_sc = (g.ai_scores or {}).get(g.winner) if g.winner else None
        suggested_sc = (g.ai_scores or {}).get(g.ai_suggested_winner) if g.ai_suggested_winner else None
        accept_problem = _ai_group_accept_problem(g) if not g.finished and not g.applied else ""
        apply_problem = apply_blockers.get(idx, [])
        images = []
        for p in g.images:
            sc = (g.ai_scores or {}).get(p)
            is_winner = (p == g.winner or p in g.extra_winners)
            is_suggested = (p == g.ai_suggested_winner)
            is_loser = p in (g.losers or [])
            needs_review = _ai_candidate_needs_review(g, p, sc)
            images.append({
                **rating_view(g, p, owner),
                "archive_status": ratings_archive_status(owner, g, p) if SESSION.mode != "rate" else None,
                "applied": ratings_archive_status(owner, g, p) == "completed" if SESSION.mode != "rate" else bool(g.applied),
                "archive_level": archive_level(g, p) if levels_layout else None,
                "path": p,
                "name": Path(p).name,
                "index": grid_index.get(p, -1),
                "url": _img_url(p, 512),
                "thumb_url": _img_url(p, 512),
                "is_winner": is_winner,
                "is_loser": is_loser,
                "is_suggested": is_suggested,
                "is_runner_up": p == g.ai_suggested_runner_up,
                "needs_review": needs_review,
                "score_status": "not_requested" if p in g.ai_unscored_paths else (sc or {}).get("score_status", "needs_review"),
                "status": ("review" if needs_review else ("winner" if is_winner else ("loser" if is_loser else "pending"))),
                "loser_reason": (g.loser_reasons or {}).get(p, ""),
                "stars": sc.get("stars") if sc else None,
                "score": _serialize_ai_score(sc),
                "raw": Path(p).suffix.lower() in RAW_EXTS,
            })
        photo_progress = rating_progress(SESSION, g) if levels_layout else {}
        completed = bool(g.applied or photo_progress.get("complete"))
        confirmed = bool(g.finished and g.review_status == "confirmed" or photo_progress.get("confirmed"))
        decided = confirmed
        groups_out.append({
            "index": idx,
            "id": g.id,
            "is_multi": len(g.images) > 1,
            "images": images,
            "winner": g.winner,
            "winner_url": _img_url(g.winner, 500) if g.winner else None,
            "winner_score": _serialize_ai_score(winner_sc),
            "winner_stars": g.rating_decisions.get(g.winner, {}).get("effective_stars", winner_sc.get("stars") if winner_sc else None),
            "ai_suggested_winner": g.ai_suggested_winner,
            "ai_suggested_runner_up": g.ai_suggested_runner_up,
            "recommendation_status": g.recommendation_status,
            "ai_review_reasons": list(g.ai_review_reasons or []),
            "pick_reason": g.ai_pick_reason or "",
            "ai_picked": bool(g.ai_picked),
            "finished": bool(g.finished or confirmed),
            "review_status": "confirmed" if confirmed else g.review_status,
            "decision_source": g.decision_source,
            "decided_at": g.decided_at,
            "version": int(g.version or 1),
            "review_resolutions": dict(g.review_resolutions or {}),
            "decided": decided,
            "applied": completed,
            "has_move_log": bool(g.move_log),
            "can_accept_ai": not g.finished and not g.applied and not g.move_log and accept_problem is None,
            "accept_skip_reason": accept_problem or "",
            "can_apply": bool(photo_progress.get("confirmed") and not completed) if photo_progress else bool(
                g.finished and g.review_status == "confirmed" and not g.applied and not apply_problem),
            "apply_skip_reasons": [] if photo_progress else apply_problem,
            "can_redo": not completed and not _arena_skip(g),
        })
    group_indexes = {}
    for index, group in enumerate(SESSION.groups):
        for path in group.images:
            group_indexes.setdefault(path, index)
    photo_items = []
    for item in photo_source:
        path = item.get("path")
        group_index = group_indexes.get(path, -1)
        group = SESSION.groups[group_index] if group_index >= 0 else None
        sc = (group.ai_scores or {}).get(path) if group else None
        is_winner = bool(group and (path == group.winner or path in group.extra_winners))
        is_loser = bool(group and path in (group.losers or []))
        photo_items.append({
            **item,
            **(rating_view(group, path, _group_owner(SESSION, group)) if group else {"photo_id": saved_photo_id(item),
                "photo_id_known": saved_photo_id(item) is not None,
                "original_stars": None, "original_stars_known": False}),
            "archive_level": archive_level(group, path) if levels_layout and group else None,
            "index": (int(item.get("index", len(photo_items)))
                      if str(item.get("index", "")).lstrip("-").isdigit()
                      else len(photo_items)),
            "url": _img_url(path, 512),
            "thumb_url": _img_url(path, 512),
            "group_index": group_index,
            "batch_index": (sc or {}).get("batch") if sc else None,
            "status": ("review" if _ai_candidate_needs_review(group, path, sc) else ("winner" if is_winner else ("loser" if is_loser else "pending"))),
            "is_winner": is_winner,
            "is_loser": is_loser,
            "needs_review": _ai_candidate_needs_review(group, path, sc),
            "score_status": "not_requested" if group and path in group.ai_unscored_paths else (sc or {}).get("score_status", "needs_review"),
            "score": _serialize_ai_score(sc),
            "stars": sc.get("stars") if sc else None,
            "loser_reason": (group.loser_reasons or {}).get(path, "") if group else "",
            "archive_status": ratings_archive_status(_group_owner(SESSION, group), group, path) if group and SESSION.mode != "rate" else None,
            "applied": (ratings_archive_status(_group_owner(SESSION, group), group, path) == "completed"
                        if group and SESSION.mode != "rate" else bool(group and group.applied)),
            "can_supplement": bool(group and _can_supplement(group, path)),
        })
    return jsonify({
        "ready": True,
        "edition": "2.3",
        "pipeline_version": SESSION.pipeline_version,
        "selection_config": SESSION.selection_config,
        "file_check_mode": SESSION.file_check_mode,
        "operation_check_mode": SESSION.operation_check_mode,
        "archive_parent": SESSION.archive_parent,
        "archive_root": SESSION.archive_root,
        "archive_layout": SESSION.archive_layout,
        "calibration_status": "uncalibrated",
        "tycoon_ai": True,
        "job_id": SESSION.job_id or ACTIVE_JOB or "",
        "mode": SESSION.mode,
        "last_operation": _last_photo_operation(SESSION),
        "source_location_available": bool(SESSION.pipeline_version),
        "merged": bool(getattr(SESSION, "_part_sessions", None)),
        "photo_items": photo_items,
        "ai_reviewed": bool(SESSION.ai_reviewed),
        "mode": SESSION.mode,
        "dry_run": SESSION.dry_run,
        "engine": SESSION.engine,
        "groups": groups_out,
        "content_pending": sum(bool(im.get("score") and im["score"].get("error_kind") == "content_rejected") for im in photo_items),
        "score_review_pending": _group_score_review_items(SESSION),
    })


@app.route("/api/ai_review/operation_check_mode", methods=["POST"])
def api_operation_check_mode():
    data = request.get_json(silent=True) or {}
    with _state_lock():
        try:
            state = _task_view("SESSION", globals()["SESSION"])
            if not isinstance(data, dict) or state is None or data.get("job_id") != state.job_id:
                return jsonify(error="任务已切换，请刷新后操作", code="TASK_MISMATCH"), 409
            policy = file_checks.mode(data.get("operation_check_mode"))
            ids = _task_scope_ids(state.job_id)
            children = list(getattr(state, "_part_sessions", {}).values()) or [state]
            jobs = [JOBS[jid] for jid in ids if jid in JOBS]
            if any(job.worker_active or job.status in _RUNNING_STATUSES | {"queued"}
                   or job.review_rerate.get("status") in {"pending", "running", "paused"} for job in jobs):
                return jsonify(error="任务仍在运行，请结束处理后应用检查方式", code="OPERATION_CHECK_BUSY"), 409
            records = _ARCHIVE_OPERATIONS.for_jobs(ids)
            if any(record["status"] == "running" for record in records):
                return jsonify(error="原归档仍在运行，请等待结束后应用检查方式", code="OPERATION_CHECK_BUSY"), 409
            recovery = any(record.get("recovery_required") for record in records)
            if data.get("operation_id") and not any(r["operation_id"] == data["operation_id"] for r in records):
                return jsonify(error="原归档状态未知，请先查询并核对", code="ARCHIVE_OPERATION_UNKNOWN"), 409
            baselines = {}
            if policy == "filename":
                with file_checks.attribute_scope():
                    for child in children:
                        proofs = dict(child.operation_identities)
                        for group in child.groups:
                            for path in group.images:
                                originals = [path, *child.companions.get(path, [])]
                                if path in proofs and child.operation_check_mode == "filename":
                                    continue
                                if all(Path(p).is_file() for p in originals):
                                    proofs[path] = file_checks.weak_identity(path, child.companions.get(path, []))
                        baselines[child.job_id] = proofs
            previous = [(child, child.operation_check_mode, child.operation_identities) for child in children]
            old_mode, old_proofs = state.operation_check_mode, state.operation_identities
            old_digests = copy.deepcopy(getattr(state, "_part_digests", None))
            previous_jobs = [(job, job.operation_check_mode) for job in jobs]
            snapshots = {}
            for child in children:
                path = state_path(child.folder, child.job_id)
                snapshots[path] = json.loads(path.read_text()) if path.exists() else dict(schema=STATE_SCHEMA, **asdict(child))
                memory = _session_memory_path(child.folder, child.job_id)
                if memory.exists() or getattr(state, "_part_sessions", None):
                    snapshots[memory] = json.loads(memory.read_text()) if memory.exists() else json.loads(json.dumps(
                        dict(schema=1, session=child, infos=INFOS_BY_JOB.get(child.job_id, [])), default=_memory_json))
            registry = _jobs_registry_path()
            snapshots[registry] = json.loads(registry.read_text()) if registry.exists() else dict(
                schema=JOBS_REGISTRY_SCHEMA, jobs=[_job_to_registry(job) for job in JOBS.values()])
            try:
                state.operation_check_mode = policy
                state.operation_identities = {p: proof for proofs in baselines.values() for p, proof in proofs.items()}
                for child in children:
                    child.operation_check_mode = policy
                    child.operation_identities = baselines.get(child.job_id, {})
                save_state(state)
                for job in jobs:
                    job.operation_check_mode = policy
                save_jobs_registry(force=True, strict=True)
            except (OSError, ValueError):
                state.operation_check_mode, state.operation_identities = old_mode, old_proofs
                for child, old, proofs in previous:
                    child.operation_check_mode, child.operation_identities = old, proofs
                for job, old in previous_jobs:
                    job.operation_check_mode = old
                if old_digests is not None:
                    state._part_digests = old_digests
                for path, payload in snapshots.items():
                    _atomic_json_write(path, payload, default=_memory_json)
                raise
            return jsonify(ok=True, job_id=state.job_id, file_check_mode=state.file_check_mode,
                           operation_check_mode=policy, recovery_required=recovery,
                           requires_recovery=recovery, applied_to_parts=len(children))
        except (OSError, ValueError, KeyError) as exc:
            return jsonify(error=str(exc), code="OPERATION_CHECK_CONFLICT"), 409


def _last_photo_operation(state):
    candidates = []
    for group in state.groups:
        for decision in group.rating_decisions.values():
            if decision.get("operation_id"):
                candidates.append(dict(operation_id=decision["operation_id"], kind="accept",
                                       at=decision.get("operation_at", ""), can_undo=True, mode=state.mode))
        for record in group.rating_writes.values():
            changed = any(item.get("after_hash") is not None and item.get("after_hash") != item.get("before_hash")
                          for item in record.get("rating_fields", []))
            if record.get("operation_id") and (record.get("status") == "written" or changed and record.get("status") in {"failed", "writing"}):
                candidates.append(dict(operation_id=record["operation_id"], kind="write",
                                       at=record.get("at", ""), can_undo=True, mode=state.mode))
        for entry in group.move_log:
            if entry.get("kind") == "score" and entry.get("operation_id"):
                candidates.append(dict(operation_id=entry["operation_id"], kind="archive",
                                       at=entry.get("operation_at", ""), can_undo=True, mode=state.mode))
    latest = max(candidates, key=lambda value: value["at"], default=None)
    if not any(candidate["kind"] == "archive" for candidate in candidates) and any(entry.get("kind") == "score" and not entry.get("operation_id") for group in state.groups for entry in group.move_log):
        return dict(operation_id="legacy:scope-unverified", kind="archive", at="", mode=state.mode,
                    can_undo=False, reason="旧归档缺少可证明的单次操作范围；已保留原归档撤销接口，请先核对归档范围")
    return next((value for value in candidates if latest and value["operation_id"] == latest["operation_id"]
                 and value["kind"] == "archive"), latest)


@app.post("/api/ai_review/operation/configure")
def api_configure_photo_operation():
    data = request.get_json(silent=True) or {}
    with _state_lock():
        try:
            state = _rating_session(data)
            mode, strategy = data.get("mode"), data.get("check_strategy", "continue")
            if mode not in {"rate", "copy", "move"} or strategy not in {"continue", "restart"}:
                raise ValueError("操作模式或检查方式无效")
            scope = _task_scope_ids(state.job_id)
            if any(job.worker_active or job.status in _RUNNING_STATUSES | {"queued"}
                   or job.review_rerate.get("status") in {"pending", "running", "paused"}
                   for jid, job in JOBS.items() if jid in scope):
                return jsonify(ok=False, code="TASK_BUSY", error="任务仍在处理，请等待当前操作完成"), 409
            receipts = _ARCHIVE_OPERATIONS.for_jobs(scope)
            if any(record.get("status") == "running" for record in receipts):
                return jsonify(ok=False, code="TASK_BUSY", error="归档正在执行，请等待本次操作完成"), 409
            with _ACCEPT_OPERATION_LOCK:
                if any(record.get("status") == "running" and record.get("job_id") in scope
                       for record in _ACCEPT_OPERATIONS.values()):
                    return jsonify(ok=False, code="TASK_BUSY", error="正在接受评级，请等待本次操作完成"), 409
            parent = state.archive_parent or state.archive_root
            if mode != "rate":
                parent = _validate_archive_root(state.folder, data.get("archive_parent") or parent)
            changed = mode != state.mode or mode != "rate" and parent != (state.archive_parent or state.archive_root)
            if changed and any(record.get("recovery_required") for record in receipts):
                raise ValueError("存在中断的归档，请先核对原操作后再更改模式或目标目录")
            if changed and any(group.move_log or any(record.get("status") in {"written", "writing", "failed"}
                    for record in group.rating_writes.values()) for group in state.groups):
                raise ValueError("已有归档或写星记录，请先撤销对应操作再更改模式或目标目录")
            if changed:
                children = list(getattr(state, "_part_sessions", {}).values()) or [state]
                root, layout, owner = state.archive_root, state.archive_layout, state.archive_owner
                if mode != "rate":
                    layout = "task_root_v2" if archive_paths.overlaps(state.folder, parent) else "selected_root_v1"
                    owner = uuid.uuid4().hex if layout == "task_root_v2" else ""
                    root = archive_paths.create(state.folder, parent, owner) if owner else parent
                fields = ("mode", "archive_parent", "archive_root", "archive_layout", "archive_owner")
                objects = [state, *[child for child in children if child is not state]]
                jobs = [JOBS[child.job_id] for child in children if child.job_id in JOBS]
                view_job = _task_view("JOB", globals()["JOB"])
                if view_job is not None and all(view_job is not job for job in jobs):
                    jobs.append(view_job)
                snapshots = [(obj, {field: getattr(obj, field) for field in fields}) for obj in [*objects, *jobs]]
                disk = {}
                for child in children:
                    for path in (state_path(child.folder, child.job_id), _session_memory_path(child.folder, child.job_id)):
                        if path.is_file():
                            disk[path] = json.loads(path.read_text())
                registry = _jobs_registry_path()
                if registry.is_file():
                    disk[registry] = json.loads(registry.read_text())
                try:
                    for child in [*objects, *jobs]:
                        child.mode, child.archive_parent, child.archive_root = mode, parent, root
                        child.archive_layout, child.archive_owner = layout, owner
                    for child in children:
                        job = JOBS.get(child.job_id)
                        if job:
                            job.mode = mode
                            job.archive_parent = source_relocation.translate(parent, child.folder, source_relocation.home(child))
                            job.archive_root = source_relocation.translate(root, child.folder, source_relocation.home(child))
                            job.archive_layout, job.archive_owner = layout, owner
                        save_state(child)
                    save_jobs_registry(force=True, strict=True)
                except (OSError, ValueError):
                    for obj, values in snapshots:
                        for field, value in values.items():
                            setattr(obj, field, value)
                    for path, payload in disk.items():
                        _atomic_json_write(path, payload)
                    raise
            if strategy == "restart" and state.mode != "rate":
                from pic_selecter import archive_recovery, rating_decisions_v2 as ratings
                def target(owner, group, path):
                    return _archive_target_dir(owner.folder, path, _score_archive_dir(owner, ratings.archive_level(group, path),
                                               group.rating_decisions[path]["effective_stars"]))
                result = archive_recovery.reconcile(state, owner_for=_group_owner, target_for=target,
                                                   save=save_state, report=lambda *_: None)
                if not result["ok"]:
                    return jsonify(job_id=state.job_id, **result), 409
            elif strategy == "restart":
                from pic_selecter import rating_decisions_v2 as ratings
                for group in state.groups:
                    owner = _group_owner(state, group)
                    for path, decision in group.rating_decisions.items():
                        written = group.rating_writes.get(path, {})
                        overrides = {item["path"]: item["after_hash"] for item in written.get("rating_fields", [])
                                     if written.get("status") == "written" and "after_hash" in item}
                        ratings.verified_identities(owner, path, decision, overrides)
            return jsonify(ok=True, job_id=state.job_id, review=app.make_response(api_ai_review()).get_json())
        except (ValueError, OSError) as exc:
            return jsonify(ok=False, error=str(exc)), 409


@app.post("/api/ai_review/operation/undo")
def api_undo_photo_operation():
    data = request.get_json(silent=True) or {}
    with _state_lock():
        try:
            state = _rating_session(data)
            latest = _last_photo_operation(state)
            if not latest or not latest.get("can_undo") or data.get("operation_id") != latest["operation_id"]:
                raise ValueError("最近一次操作已变化，请刷新后再撤销")
            if latest["kind"] == "archive":
                return api_undo_score_archive()
            if latest["kind"] == "write":
                return api_undo_ratings_v2()
            restored = []
            decisions = [(group, path, decision) for group in state.groups
                         for path, decision in group.rating_decisions.items()
                         if decision.get("operation_id") == latest["operation_id"]]
            if any(group.move_log or group.rating_writes.get(path, {}).get("status") in {"written", "failed", "writing"}
                   for group, path, decision in decisions):
                raise ValueError("该决定已有写星或归档，请先撤销文件操作")
            for group in state.groups:
                for path, decision in list(group.rating_decisions.items()):
                    if decision.get("operation_id") != latest["operation_id"]:
                        continue
                    if group.move_log or group.rating_writes.get(path, {}).get("status") in {"written", "failed", "writing"}:
                        raise ValueError("该决定已有写星或归档，请先撤销文件操作")
                    previous = copy.deepcopy(decision.get("previous") or {})
                    if previous:
                        group.rating_decisions[path] = previous
                    else:
                        group.rating_decisions.pop(path, None)
                    restored.append(decision.get("photo_id"))
            save_state(state)
            return jsonify(ok=True, job_id=state.job_id, operation_id=latest["operation_id"], restored=restored, failed=[])
        except (ValueError, OSError) as exc:
            return jsonify(ok=False, error=str(exc)), 409


def _rating_session(data):
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None or not SESSION.tycoon_ai:
        raise ValueError("当前没有AI任务")
    if data.get("job_id") != (SESSION.job_id or ACTIVE_JOB or ""):
        raise ValueError("任务已切换，请刷新后操作")
    if getattr(SESSION, "_part_sessions", None):
        SESSION.groups = [next((owned for owned in _group_owner(SESSION, group).groups if owned.id == group.id), group)
                          for group in SESSION.groups]
        for name in ("companions", "meta", "operation_identities"):
            setattr(SESSION, name, {p: value for child in SESSION._part_sessions.values()
                                   for p, value in getattr(child, name).items()})
    return SESSION


_ACCEPT_OPERATIONS = {}
_ACCEPT_OPERATION_LOCK = threading.Lock()


def _accept_input(data):
    selected = data.get("selected_photo_ids", [])
    if isinstance(selected, list) and all(isinstance(pid, str) for pid in selected):
        selected = sorted(set(selected))
    return (data.get("job_id"), data.get("policy", "preserve_manual"),
            json.dumps(selected, sort_keys=True))


def _accept_operation_payload(record):
    public = {key: copy.deepcopy(value) for key, value in record.items()
              if key not in {"input", "started", "ended", "http_status"}}
    public["elapsed_ms"] = round(((record.get("ended") or time.monotonic()) - record["started"]) * 1000)
    return public


def _accept_reply(record, *, legacy=False, query=False):
    payload = _accept_operation_payload(record)
    if legacy and record["status"] == "completed":
        payload.update(record["result"])
    elif record["status"] == "completed":
        payload["ok"] = True
    status = 200 if query or record["status"] == "completed" else (
        202 if record["status"] == "running" else record["http_status"])
    return jsonify(payload), status


def _accept_replay():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error="接受请求需要 JSON 对象", code="INVALID_OPERATION_ID"), 400
    operation_id = data.get("operation_id")
    if "operation_id" not in data:
        return None
    if (not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 128
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-" for c in operation_id)):
        return jsonify(error="operation_id 无效", code="INVALID_OPERATION_ID"), 400
    with _ACCEPT_OPERATION_LOCK:
        record = _ACCEPT_OPERATIONS.get(operation_id)
        if record is not None:
            denied = _security_check()
            if denied is not None:
                return denied
            expected = request.headers.get("X-Task-ID") or request.args.get("job_id")
            if record["input"] != _accept_input(data) or expected and expected != record["job_id"]:
                return jsonify(error="operation_id 已用于其他接受请求", code="OPERATION_CONFLICT",
                               operation_id=operation_id), 409
            return _accept_reply(record)


@app.route("/api/ai_review/scores/accept/status")
def api_accept_scores_status():
    jid, operation_id = request.args.get("job_id"), request.args.get("operation_id")
    if not jid or not operation_id:
        return jsonify(error="缺少 job_id 或 operation_id", code="INVALID_OPERATION_ID"), 400
    with _ACCEPT_OPERATION_LOCK:
        record = _ACCEPT_OPERATIONS.get(operation_id)
        if record is None or record["job_id"] != jid:
            return jsonify(job_id=jid, operation_id=operation_id, status="unknown",
                           code="OPERATION_NOT_FOUND", error="未找到接受操作，请先核对已保存决定"), 404
        return _accept_reply(record, query=True)


@app.route("/api/ai_review/scores/accept", methods=["POST"])
def api_accept_scores_v2():
    from pic_selecter.rating_decisions_v2 import accept
    data = request.get_json(silent=True) or {}
    with _state_lock():
        state = None
        snapshot = None
        record = None
        try:
            state = _rating_session(data)
            operation_id = data.get("operation_id") or uuid.uuid4().hex
            with _ACCEPT_OPERATION_LOCK:
                existing = _ACCEPT_OPERATIONS.get(operation_id)
                if existing:
                    if existing["input"] != _accept_input(data):
                        return jsonify(error="operation_id 已用于其他接受请求", code="OPERATION_CONFLICT"), 409
                    return _accept_reply(existing)
                record = dict(job_id=state.job_id, operation_id=operation_id, input=_accept_input(data),
                              status="running", stage="validating", processed=0, total=0,
                              accepted=0, skipped=0, unchanged=0, result=None, code=None, error=None,
                              started=time.monotonic(), ended=None, http_status=200)
                _ACCEPT_OPERATIONS[operation_id] = record
            def progress(**values):
                with _ACCEPT_OPERATION_LOCK:
                    record.update(values)
            snapshot = copy.deepcopy([g.rating_decisions for g in state.groups])
            for owner in list(getattr(state, "_part_sessions", {}).values()) or [state]:
                owner._accept_operation_id = operation_id
            result = accept(state, data.get("policy", "preserve_manual"), data.get("selected_photo_ids", []), progress=progress)
            progress(stage="committing")
            save_state(state)
            with _ACCEPT_OPERATION_LOCK:
                record.update(status="completed", stage="completed", ended=time.monotonic(),
                              result=dict(ok=True, job_id=state.job_id, **result))
                return _accept_reply(record, legacy="operation_id" not in data)
        except Exception as exc:
            if snapshot is not None:
                for group, previous in zip(state.groups, snapshot):
                    group.rating_decisions = previous
            http_status = 409 if isinstance(exc, (ValueError, OSError)) else 500
            if http_status == 500:
                logger.exception("accept scores failed")
            error = str(exc) if http_status == 409 else "接受评级失败，请核对已保存决定后重试"
            if record is None:
                return jsonify(error=error, code="ACCEPT_FAILED"), http_status
            with _ACCEPT_OPERATION_LOCK:
                record.update(status="failed", stage="failed", ended=time.monotonic(),
                              http_status=http_status, code="ACCEPT_FAILED", error=error)
                return _accept_reply(record)


@app.route("/api/ai_review/ratings/protection", methods=["POST"])
def api_rating_protection():
    from pic_selecter.rating_decisions_v2 import set_protection
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error="保留原星级请求无效，请刷新后再操作"), 409
    with _state_lock():
        state = None
        snapshot = None
        try:
            state = _rating_session(data)
            snapshot = copy.deepcopy([group.rating_decisions for group in state.groups])
            result = set_protection(state, data.get("photo_id"), data.get("preserve_original"),
                                    photo_path=data.get("photo_path"))
            save_state(state)
            return jsonify(ok=True, job_id=state.job_id, **result)
        except (ValueError, OSError) as exc:
            if snapshot is not None:
                for group, previous in zip(state.groups, snapshot):
                    group.rating_decisions = previous
            return jsonify(error=str(exc)), 409


@app.route("/api/ai_review/ratings/write", methods=["POST"])
def api_write_ratings_v2():
    from pic_selecter.rating_decisions_v2 import write
    data = request.get_json(silent=True) or {}
    with _state_lock():
        try:
            state = _rating_session(data)
            versions = data.get("versions")
            if not isinstance(versions, dict):
                raise ValueError("缺少星级决定版本，请刷新")
            state._rating_operation_id = data.get("operation_id") or uuid.uuid4().hex
            result = write(state, save_state, versions)
            return jsonify({"ok": True, "job_id": state.job_id, **result})
        except (ValueError, OSError) as exc:
            return jsonify({"error": str(exc)}), 409


@app.post("/api/ai_review/ratings/source")
def api_rating_source_status():
    from pic_selecter.rating_decisions_v2 import write_source_status
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(ok=False, error="重查请求无效"), 400
    with _state_lock():
        try:
            state = _rating_session(data)
            return jsonify(ok=True, job_id=state.job_id, **write_source_status(state, data.get("folder")))
        except (ValueError, OSError) as exc:
            return jsonify(ok=False, error=str(exc)), 409


@app.post("/api/ai_review/source_location")
def api_source_location():
    from pic_selecter.rating_decisions_v2 import _folder_issue, write_source_status
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="原片位置请求无效"), 400
    with _state_lock():
        try:
            state = _rating_session(data)
            if not state.pipeline_version:
                raise ValueError("此任务没有可用于定位的原片清单")
            scope = _task_scope_ids(state.job_id)
            if any(job.worker_active or job.status in _RUNNING_STATUSES | {"queued"}
                   or job.review_rerate.get("status") in {"pending", "running", "paused"}
                   for jid, job in JOBS.items() if jid in scope):
                raise ValueError("任务正在处理，结束后再定位原片")
            if any(r.get("status") == "running" or r.get("recovery_required")
                   for r in _ARCHIVE_OPERATIONS.for_jobs(scope)):
                raise ValueError("请先结束或核对未完成的归档操作")
            current, raw_destination = data.get("source"), data.get("folder")
            members = list(getattr(state, "_part_sessions", {}).values()) or [state]
            children = [child for child in members if child.folder == current]
            if (not children or not _folder_issue(current) or not isinstance(raw_destination, str)
                    or not Path(raw_destination).is_absolute()):
                raise ValueError("旧位置已经可用或所选目录无效，请重新检查原片")
            destination = str(Path(raw_destination).resolve(strict=True))
            storage = str(DATA.resolve())
            other_roots = {p for c in members if c not in children for p in (c.folder, source_relocation.home(c))}
            if (not Path(destination).is_dir() or not os.access(destination, os.R_OK | os.X_OK)
                    or any(source_relocation.overlaps(destination, p) for p in {storage, current, *other_roots})):
                raise ValueError("请选择不同的、可以读取的原片文件夹")
            for child in children:
                if any(record.get("status") in {"writing", "failed"}
                       for group in child.groups for record in group.rating_writes.values()) or any(
                       e.get("companion_failed") or e.get("verification_error") or e.get("undo_status")
                       or e.get("rating_status") == "pending" for group in child.groups for e in group.move_log):
                    raise ValueError("原任务存在未完成的文件操作，请先核对对应操作")
                if child.archive_root and not Path(child.archive_root).is_relative_to(current) and source_relocation.overlaps(destination, child.archive_root):
                    raise ValueError("所选位置与归档目标重叠，不能用作原片位置")
            previews = [_project_source(child, destination) for child in children]
            for child in previews:
                if child.archive_layout == "task_root_v2":
                    roots = source_relocation.bind(child)
                    try:
                        _validate_session_archive(child)
                    finally:
                        source_relocation.reset(roots)
            result = source_relocation.match(children, JOBS, current, destination, previews)
            if "confirmation" not in data:
                return jsonify(ok=True, job_id=state.job_id, folder=destination, **result)
            if not result["can_use"] or data["confirmation"] != result["token"]:
                raise ValueError("所选位置未通过核对或文件已变化，请重新选择")

            # A single local commit covers every matching part. Neither the originals
            # nor the existing task checkpoints and operation receipts are rewritten.
            with _STATE_LOCK:
                locations = _source_locations()
                locations.update({c.job_id: dict(home=source_relocation.home(c), folder=destination) for c in children})
                _atomic_json_write(_source_location_file(), locations)
            for child, preview in zip(children, previews):
                child.__dict__.update(preview.__dict__)
                infos = INFOS_BY_JOB.get(child.job_id)
                if infos is not None:
                    for info in infos:
                        vars(info).update(source_relocation.project(vars(info), current, destination))
                _MERGE_CHECKS.pop(child.job_id, None)
                _publish_review_images(child)
            if getattr(state, "_part_sessions", None):
                first = next(iter(state._part_sessions.values()))
                for attr in ("folder", "archive_root", "archive_parent"):
                    setattr(state, attr, getattr(first, attr))
                state._source_home = source_relocation.home(first)
                state.groups = [group for child in members for group in child.groups]
                state.photo_items = [dict(item, index=i) for i, item in enumerate(
                    item for child in members for item in child.photo_items)]
                for attr in ("companions", "meta", "operation_identities", "prescreen_reject_reasons"):
                    setattr(state, attr, {p: v for c in members for p, v in getattr(c, attr).items()})
                for attr in ("prescreen_rejected", "prescreen_restored"):
                    setattr(state, attr, list(dict.fromkeys(p for c in members for p in getattr(c, attr))))
                state._part_digests = {c.job_id: _part_digest(c) for c in members}
                _publish_review_images(state)
            return jsonify(ok=True, job_id=state.job_id, folder=destination, **write_source_status(state))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return jsonify(ok=False, error=str(exc)), 409


@app.route("/api/ai_review/ratings/undo", methods=["POST"])
def api_undo_ratings_v2():
    from pic_selecter.rating_decisions_v2 import undo
    data = request.get_json(silent=True) or {}
    with _state_lock():
        try:
            state = _rating_session(data)
            selected = None
            if data.get("operation_id"):
                from pic_selecter.rating_decisions_v2 import photo_id
                selected = [photo_id(path) for group in state.groups for path, record in group.rating_writes.items()
                            if record.get("operation_id") == data["operation_id"]]
            return jsonify({"ok": True, "job_id": state.job_id, "operation_id": data.get("operation_id"),
                            **undo(state, save_state, selected)})
        except (ValueError, OSError) as exc:
            return jsonify({"error": str(exc)}), 409


@app.route("/api/ai_review/archive/undo", methods=["POST"])
def api_undo_score_archive():
    """Reuse the existing transfer reversal, retaining accepted photo decisions."""
    from pic_selecter import rating_decisions_v2 as ratings, archive_undo
    data = request.get_json(silent=True) or {}
    with _state_lock():
        try:
            state = _rating_session(data)
            if state.mode not in {"copy", "move"}:
                raise ValueError("当前任务没有复制或移动归档")
            results = []
            operation_id = data.get("operation_id") or archive_undo.latest(state)
            for child in list(getattr(state, "_part_sessions", {}).values()) or [state]:
                results.append(archive_undo.undo(child, save=save_state, transfer=_do_transfer,
                                               operation_id=operation_id))
            if getattr(state, "_part_sessions", None):
                for name in ("companions", "meta", "operation_identities"):
                    setattr(state, name, {p: value for child in state._part_sessions.values()
                                          for p, value in getattr(child, name).items()})
            restored = [p for result in results for p in result["restored"]]
            failed = [p for result in results for p in result["failed"]]
            ratings_restored = [p for result in results for p in result["ratings_restored"]]
            if state.mode == "move" and not any(group.move_log for group in state.groups):
                undone = ratings.undo(state, save_state)
                failed.extend(undone["failed"])
                ratings_restored.extend(undone["restored"])
            save_state(state)
            _sync_terminal_status_locked()
            return jsonify(ok=not failed, job_id=state.job_id, operation_id=operation_id,
                           restored=restored, ratings_restored=ratings_restored, failed=failed)
        except (ValueError, OSError) as exc:
            return jsonify(error=str(exc)), 409


@app.route("/api/ai_review/rerate", methods=["POST"])
def api_ai_review_rerate():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    data = request.get_json(silent=True) or {}
    job_id = data.get("job_id") or (SESSION.job_id if SESSION else ACTIVE_JOB)
    job = JOBS.get(job_id) if job_id else None
    state = (SESSION if SESSION and SESSION.job_id == job_id
             else SESSIONS.get(job_id)) if job_id else None
    if job is not None and state is None:
        with _state_lock():
            try:
                memory = _load_session_memory(job)
            except (OSError, ValueError, TypeError, KeyError):
                return jsonify({"error": "任务记录暂时无法读取，已保留原数据，请重试"}), 409
            if memory:
                state, infos = memory
                SESSIONS[job_id], INFOS_BY_JOB[job_id] = state, infos
    if job is None or state is None or not getattr(state, "tycoon_ai", False):
        return jsonify({"error": "任务不可用"}), 409
    with _state_lock():
        state = SESSION if SESSION and SESSION.job_id == job_id else SESSIONS.get(job_id, state)
        pending = job.review_rerate or {}
        if pending.get("status") in {"pending", "running", "paused"}:
            return jsonify({"ok": True, "task": pending, "duplicate": True}), 202
        if job.worker_active or job.status in _RUNNING_STATUSES:
            return jsonify({"error": "原任务仍在运行或保存，请稍后补评"}), 409
        paths = []
        genre_only = []
        owners = {}
        selected = data.get("selected_photo_ids", [])
        from pic_selecter.scoring_v42 import photo_id
        valid_ids = {photo_id(p) for g in state.groups for p in g.images}
        if not isinstance(selected, list) or any(not isinstance(p, str) for p in selected) or not set(selected) <= valid_ids:
            return jsonify({"error": "所选照片不属于当前任务"}), 400
        selected_ids = set(selected)
        previous_evaluations = {}
        original_scores = {}
        for index, group in enumerate(state.groups):
            for path in group.images:
                if _can_supplement(group, path) and (not selected_ids or photo_id(path) in selected_ids):
                    paths.append(path)
                    if not _score_requires_review(group.ai_scores.get(path)):
                        genre_only.append(path)
                    owners[path] = index
                    previous_evaluations[path] = (group.ai_scores.get(path) or {}).get("evaluation_id")
                    original_scores[path] = copy.deepcopy(group.ai_scores.get(path))
        if not paths:
            return jsonify({"ok": True, "task": {"status": "done", "done": 0, "total": 0}})
        infos = list(INFOS_BY_JOB.get(job_id) or _infos_from_state(state))
        available = {info.path for info in infos}
        if any(path not in available for path in paths):
            return jsonify({"error": "任务照片信息不可用，无法重新评分"}), 409
        task_id = uuid.uuid4().hex
        job.review_rerate = {"id": task_id, "status": "pending", "done": 0, "cancel_requested": False,
                             "total": len(paths), "failed": [], "started_at": time.time(),
                             "original_status": job.status}
        snapshot = state
        settings = {"model": snapshot.llm_model or job.llm_model,
                    "strength": snapshot.score_profile or "standard",
                    "raw_relax": bool(snapshot.raw_relax),
                    "genre_hint": snapshot.genre_hint or "",
                    "score_image_side": snapshot.score_image_side,
                    "score_granularity": snapshot.score_granularity or "single"}
        if not infos:
            return jsonify({"error": "任务照片信息不可用，无法重新评分"}), 409
        try:
            saved = _read_job_checkpoint(job.folder, job_id)
        except (OSError, ValueError, TypeError):
            saved = {}
        checkpoint = copy.deepcopy(saved.get("checkpoint") or {})
        checkpoint["resume_successful_stages"] = True
        # 用户主动补评才重新提交审核拒绝项；普通断点恢复沿用“继续其余任务”的选择。
        for path in paths:
            stage = checkpoint.get("v42_stages", {}).get(path, {})
            if snapshot.selection_config.get("scoring_protocol") == "paper-giaa-single-v1":
                stage["attempts"] = {}
                stage.pop("single_only", None)
                stage.pop("retry_at", None)
                stage.pop("result", None)
            if stage.get("result", {}).get("error_kind") == "content_rejected":
                stage.pop("result", None)
        original_status = job.status
        original_label = job.label
        from pic_selecter.llm_runtime import TaskControl
        def paused(reason):
            job.review_rerate.update(status="paused", error=reason)
            job.api_error_kind = control.error_kind
            job.status, job.api_error, job.pause_reason = "paused", True, reason
            job.paused_at = time.time()
            job.llm_model = control.model
            job.label = "补评请求未完成，进度已保存，请选择重试、模型或取消补评"
            save_jobs_registry(force=True)
        control = TaskControl(settings["model"], on_pause=paused,
                              cancel_check=lambda: job.review_rerate.get("cancel_requested", False))
        control.rate_limit_retries = job.rate_limit_retries
        job.request_control = control
        job.worker_active = True
        job.review_rerate["status"] = "running"

    completed = set()
    written = {}   # CP21：本任务最后写入的记录对象；收尾只处理仍是同一对象的记录，不覆盖之后的写入

    def run_rerate():
        from pic_selecter import llm_judge
        task_statistics.begin(job, "supplement")
        task_statistics.attach(control, job)
        task_statistics.activity(control.statistics_run, phase="scoring")
        for statistics_group in snapshot.groups:
            for statistics_path, statistics_result in (statistics_group.ai_scores or {}).items():
                task_statistics.photo(job_id, statistics_path, statistics_result, baseline=True)
        _bind_thread_job(job)
        config_token = llm_judge.set_task_config(_llm_config_for_job(job))
        try:
            from pic_selecter.tycoon_pipeline import rerate_paths
            checkpoint_lock = threading.RLock()
            def save_progress(stage, value):
                with checkpoint_lock:
                    checkpoint[stage] = copy.deepcopy(value)
                    save_ai_checkpoint(job.folder, _checkpoint_config_for_job(job), infos, checkpoint,
                        job_id=job_id, stage="scoring", status="补评中")
                    job.autosave_at, job.autosave_status = time.time(), "已保存"
            def save_batch(values):
                with checkpoint_lock:
                    checkpoint.update(copy.deepcopy(values))
                    save_ai_checkpoint(job.folder, _checkpoint_config_for_job(job), infos, checkpoint,
                        job_id=job_id, stage="scoring", status="补评中")
                    job.autosave_at, job.autosave_status = time.time(), "已保存"
            save_progress.batch = save_batch
            def on_score(done, total, path, result):
                task_statistics.photo(job_id, path, result)
                with _state_lock():
                    if job.review_rerate.get("id") != task_id:
                        return
                    index = owners[path]
                    group = snapshot.groups[index]
                    if (not _can_supplement(group, path, in_progress=True)
                            or path not in group.images
                            or (group.ai_scores.get(path) or {}).get("evaluation_id") != previous_evaluations[path]):
                        return
                    score = ({**(group.ai_scores.get(path) or {}), **result} if result.get("dimension_active") or
                             "total_score" not in result else dict(result))
                    score.pop("path", None)
                    score.pop("name", None)
                    if not result.get("dimension_active"):
                        score.pop("dimension_active", None)
                    old_rank = (group.ai_scores.get(path) or {}).get("local_rank")
                    if old_rank in (1, 2):
                        score["local_rank"] = old_rank
                    group.ai_scores[path] = score
                    written[path] = score
                    previous_evaluations[path] = score.get("evaluation_id")
                    stars = _clamp_rating(score.get("stars"), None)
                    if stars is not None and not _score_requires_review(score):
                        group.ai_ratings[path] = stars
                    else:
                        group.ai_ratings.pop(path, None)
                    if (snapshot.selection_config.get("star_mapping") == star_rules.MAIN_ALT
                            and not any(d.get("accepted_evaluation_id") or d.get("manual_stars") is not None
                                        for d in group.rating_decisions.values())):
                        ordered = sorted((p for p in group.images if (group.ai_scores.get(p) or {}).get("local_rank") in (1, 2)),
                                         key=lambda p: group.ai_scores[p]["local_rank"])
                        if len(ordered) == 2:
                            group.ai_suggested_winner, group.ai_suggested_runner_up = star_rules.rank_group(group.ai_scores, ordered)
                            for p in ordered:
                                if not _score_requires_review(group.ai_scores[p]):
                                    group.ai_ratings[p] = group.ai_scores[p]["stars"]
                    group.ai_unscored_paths = [p for p in group.ai_unscored_paths if p != path]
                    if result.get("genre_only") or (score.get("score_status") in {"scored", "failed", "unresolved", "disputed"} and not score.get("dimension_active")):
                        completed.add(path)
                    failed = set(job.review_rerate["failed"])
                    if (_score_requires_review(score) or result.get("genre_error") or score.get("classification_status") == "unresolved") and path in completed:
                        failed.add(path)
                    else:
                        failed.discard(path)
                    job.review_rerate.update(done=len(completed), total=len(paths), failed=sorted(failed),
                        dimension_progress=result.get("dimension_progress"), current_photo=Path(path).name)
                    if not control.paused:
                        job.review_rerate["status"] = "running"
                        job.status = original_status
                    snapshot.llm_model = control.model
                    save_state(snapshot)
            if snapshot.pipeline_version:
                from pic_selecter import hybrid_pipeline, selection, vision
                from pic_selecter.llm_runtime import TaskStopped
                cancelled = lambda: job.review_rerate.get("cancel_requested", False)
                # G6：缺本地测量的照片先在本地视觉进程补测，之后才会发评分请求。这一阶段公开进度并可取消。
                local = [info for info in infos if info.path in paths and not (info.quality or {}).get("local_measurement")]
                with _state_lock():
                    if job.review_rerate.get("id") == task_id:
                        job.review_rerate.update(phase="local", local_done=0, local_total=len(local))
                with vision.model_session():
                    for count, info in enumerate(local, 1):
                        if cancelled():
                            raise TaskStopped("补评已取消，进度已保存")
                        selection.enrich(info, snapshot.selection_config, cancel_check=cancelled)
                        with _state_lock():
                            if job.review_rerate.get("id") == task_id:
                                job.review_rerate.update(local_done=count, current_photo=Path(info.path).name)
                with _state_lock():
                    if job.review_rerate.get("id") == task_id:
                        job.review_rerate["phase"] = "scoring"
                def hybrid_progress(stage, done, total, label, detail):
                    if detail and detail.get("path"):
                        on_score(done, total, detail["path"], detail)
                hybrid_pipeline.score_paths(infos, paths, settings["model"], config=snapshot.selection_config,
                    granularity=settings["score_granularity"], image_side=settings["score_image_side"],
                    control=control, cancel_check=lambda: job.review_rerate.get("cancel_requested", False),
                    checkpoint=checkpoint, checkpoint_cb=save_progress, progress_cb=hybrid_progress)
            else:
                rerate_paths(infos, paths, settings["model"], strength=settings["strength"],
                         raw_relax=settings["raw_relax"], genre_hint=settings["genre_hint"],
                         score_image_side=settings["score_image_side"],
                         score_granularity=settings["score_granularity"],
                         control=control, cancel_check=lambda: job.review_rerate.get("cancel_requested", False),
                         progress_cb=on_score, checkpoint=checkpoint, checkpoint_cb=save_progress, genre_only_paths=genre_only)
            with _state_lock():
                if job.review_rerate.get("id") == task_id:
                    job.review_rerate.update(status="cancelled" if job.review_rerate.get("cancel_requested") or control.stopped else "done",
                                            finished_at=time.time())
        except Exception as exc:
            with _state_lock():
                if job.review_rerate.get("id") == task_id:
                    job.review_rerate.update(status="cancelled" if job.review_rerate.get("cancel_requested") or (control.stopped and not control.fatal_error) else "error",
                                            error=llm_judge.safe_error(exc), finished_at=time.time())
        finally:
            llm_judge.reset_task_config(config_token)
            task_statistics.activity(control.statistics_run, False, end=True)
            _bind_thread_job(None)
            with _state_lock():
                job.worker_active = False
                _release_job_control(job)
                job.status, job.api_error, job.pause_reason = original_status, False, ""
                job.paused_at = 0.0
                job.label = original_label
                settled = _settle_rerate_leftovers(snapshot.groups, owners, paths, completed, written, original_scores)
                if job.review_rerate.get("id") == task_id:
                    job.review_rerate["unfinished"] = len(settled)
                model_changed = snapshot.llm_model != control.model
                if settled or model_changed:
                    snapshot.llm_model = control.model
                    try:
                        save_state(snapshot)
                    except OSError as exc:
                        if model_changed:
                            job.review_rerate.update(status="error", error="模型选择保存失败：" + llm_judge.safe_error(exc))
                        else:  # 内存已收尾；磁盘上残留的进度记录在下次读取时同样按中断收尾。
                            logger.warning("补评收尾状态保存失败：%s", job_id, exc_info=True)
                save_jobs_registry(force=True)
            _release_idle_memory()

    try:
        threading.Thread(target=run_rerate, daemon=True, name=f"rerate-{task_id[:8]}").start()
    except RuntimeError:
        with _state_lock():
            job.worker_active = False
            job.review_rerate.update(status="error", error="补评线程无法启动，请重试")
        return jsonify({"error": "补评线程无法启动，请重试"}), 503
    return jsonify({"ok": True, "task": dict(job.review_rerate)}), 202


@app.route("/api/ai_review/rerate", methods=["GET"])
def api_ai_review_rerate_status():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    job_id = request.args.get("job_id") or (SESSION.job_id if SESSION else None)
    if job_id and job_id.startswith("project:") and any(j.project_id == job_id[8:] for j in list(JOBS.values())):
        return jsonify(task={"status": "idle", "done": 0, "total": 0}, merged=True)
    job = JOBS.get(job_id) if job_id else None
    if not job:
        return jsonify({"error": "任务不可用"}), 404
    return jsonify({"task": dict(job.review_rerate or {"status": "idle", "done": 0, "total": 0})})


@app.route("/api/ai_review/rerate/cancel", methods=["POST"])
def api_ai_review_rerate_cancel():
    data = request.get_json(silent=True) or {}
    job = JOBS.get(data.get("job_id"))
    if not job:
        return jsonify({"error": "任务不存在"}), 404
    with _state_lock():
        if job.review_rerate.get("status") in {"pending", "running", "paused"}:
            job.review_rerate["cancel_requested"] = True
            if job.request_control:
                job.request_control.cancel()
    return jsonify({"ok": True, "task": dict(job.review_rerate)})


@app.route("/api/ai_review/accept", methods=["POST"])
def api_ai_review_accept():
    """复核页：保存有效 AI 建议的人工确认，不写盘；有效独照也可确认保留。

    已被手动推翻、已确认、已写入或存在写入记录的组不在此处理。
    实际写入由 /api/ai_review/apply 执行。
    """
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    if not getattr(SESSION, "tycoon_ai", False):
        return jsonify({"error": "当前任务不使用深度选片复核，请从对应模式继续处理。"}), 400
    data = request.get_json(silent=True) or {}
    try:
        excluded = {int(index) for index in (data.get("exclude_indexes") or [])}
    except (TypeError, ValueError):
        return jsonify({"error": "重选组列表无效，请刷新任务后重新选择。"}), 400
    now = datetime.now().isoformat()
    with _state_lock():
        if data.get("job_id") and data["job_id"] != SESSION.job_id:
            return jsonify({"error": "当前任务已切换，请重新打开要处理的任务"}), 409
        confirmed = []
        skipped = []
        for idx, g in enumerate(SESSION.groups):
            if g.applied or g.finished or g.move_log or g.review_status == "confirmed":
                continue
            if idx in excluded:
                skipped.append({"group_index": idx, "reason": "已标记重选，保持待复核"})
                continue
            reason = _ai_group_accept_problem(g)
            if reason:
                skipped.append({"group_index": idx, "reason": reason})
                continue
            if len(g.images) > 1:
                winner = g.ai_suggested_winner
                g.winner = winner
                g.losers = [p for p in g.images if p != winner]
                g.finished = True
                g.review_status = "confirmed"
                g.decision_source = "manual_confirm"
                g.decided_at = now
                g.version = (g.version or 0) + 1
                g.review_resolutions = {
                    winner: "接受 AI 建议，人工确认保留",
                    **{p: "人工确认淘汰" for p in g.losers},
                }
                confirmed.append({"group_index": idx, "winner": winner, "kind": "multi"})
            else:
                path = g.images[0]
                score = (g.ai_scores or {}).get(path) or {}
                rejected = score.get("verdict") == "reject" or _clamp_rating(score.get("stars")) == 0
                g.winner = None if rejected else path
                g.losers = [path] if rejected else []
                g.finished = True
                g.review_status = "confirmed"
                g.decision_source = "manual_confirm"
                g.decided_at = now
                g.version = (g.version or 0) + 1
                g.review_resolutions = {path: "独照评分有效，人工确认淘汰" if rejected
                                        else "独照评分有效，人工确认保留"}
                item = {"group_index": idx, "winner": g.winner, "kind": "solo"}
                if rejected:
                    item["decision"] = "reject"
                confirmed.append(item)
        save_state(SESSION)
        n_manual = sum(1 for g in SESSION.groups
                       if not getattr(g, "ai_picked", False) and not g.finished)
        # 随保存响应返回同一任务快照，避免后续刷新失败被误报成保存失败。
        review = api_ai_review().get_json()
    logger.info(f"[tycoon] AI 复核确认：{len(confirmed)} 组确认，{len(skipped)} 组需人工，"
                f"{n_manual} 组待擂台")
    return jsonify({"ok": True, "accepted": len(confirmed), "confirmed": confirmed,
                    "skipped": skipped, "manual_pending": n_manual,
                    "requires_apply": True, "review": review})


def _arena_skip(group):
    if len(group.images) < 2:
        return "独照"
    if group.applied or group.move_log or any(w.get("status") in {"written", "writing", "failed"} for w in group.rating_writes.values()):
        return "已写入或正核对文件操作"
    if not group.ai_picked and not group.finished and (group.left or group.right or group.pending):
        return "已在擂台"
    if any(d.get("preserve_original_override") is True for d in group.rating_decisions.values()):
        return "组内有照片明确保留原星级"
    if group.finished and group.decision_source == "manual_arena":
        return "已完成擂台"
    return ""


def _queue_arena_group(group):
    revision = group.version
    reset_group_for_manual(group)
    group.version = revision + 1
    # An accepted decision remains available to undo, but cannot be applied while the duel is pending.
    for decision in group.rating_decisions.values():
        decision["arena_pending"] = True


@app.route("/api/ai_review/enter_arena", methods=["POST"])
def api_ai_review_enter_arena():
    """把勾选且尚未写入的重复组转人工擂台，允许已确认组重新裁决。
    其余组保留原状态，独照与已应用组不参与重选；人工裁决可覆盖 AI 评分缺失或失败项。
    """
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    if not getattr(SESSION, "tycoon_ai", False):
        return jsonify({"error": "当前任务不使用深度选片复核，请从对应模式继续处理。"}), 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("scope") not in (None, "all"):
        return jsonify(error="无法识别擂台范围"), 400
    all_groups = data.get("scope") == "all"
    try:
        indexes = [int(x) for x in (data.get("indexes") or [])]
    except (TypeError, ValueError):
        return jsonify({"error": "bad indexes"}), 400
    with _state_lock():
        _refresh_merged_groups(SESSION)
        if any((JOBS[jid].review_rerate or {}).get("status") in {"pending", "running"}
               for jid in _task_scope_ids(SESSION.job_id) if jid in JOBS):
            return jsonify(error="补评正在进行，请完成或暂停后再进入擂台", code="TASK_BUSY"), 409
        n = len(SESSION.groups)
        current = SESSION.current_group
        continuing = 0 <= current < n and _arena_skip(SESSION.groups[current]) == "已在擂台"
        candidates = range(n) if all_groups else dict.fromkeys(i for i in indexes if 0 <= i < n)
        reasons = {}
        valid = []
        for i in candidates:
            reason = _arena_skip(SESSION.groups[i])
            if reason:
                reasons[reason] = reasons.get(reason, 0) + 1
            else:
                valid.append(i)
        if all_groups:
            versioned = [(g.id, g.version, _arena_skip(g), g.review_status,
                          [(p, d.get("version"), d.get("accepted_evaluation_id")) for p, d in g.rating_decisions.items()])
                         for g in SESSION.groups]
            token = hashlib.sha256(json.dumps([SESSION.job_id, versioned], sort_keys=True).encode()).hexdigest()
            accepted_pending = sum(SESSION.groups[i].finished or any(d.get("accepted_evaluation_id")
                                   for d in SESSION.groups[i].rating_decisions.values()) for i in valid)
            preview = dict(ok=True, count=len(valid), skipped=reasons, token=token, accepted_pending=accepted_pending)
            if data.get("preview") is True:
                return jsonify(preview)
            if data.get("token") != token:
                return jsonify(**{**preview, "ok": False}, code="ARENA_SCOPE_CHANGED", error="分组状态已变化，请重新确认"), 409
        if not valid:
            return jsonify({"error": "请选择尚未写入的重复组", "redo": 0}), 409
        # 人工擂台本身就是评分失败项的人工复核；原始 AI 评分由 reset_group_for_manual 保留。
        for i in valid:
            _queue_arena_group(SESSION.groups[i])
        # 未勾选的组保持原决定；擂台跳过 AI 建议与已确认组。
        SESSION.ai_reviewed = False
        SESSION.current_group = current if continuing else min(valid)
        save_state(SESSION)
        n_manual = sum(1 for g in SESSION.groups
                       if not g.finished and not g.ai_picked and len(g.images) > 1)
        n_accepted = sum(1 for g in SESSION.groups if g.finished)
    logger.info(f"[tycoon] 进入人工擂台：重选 {len(valid)} 组，已落定 {n_accepted} 组，待裁决 {n_manual} 组")
    return jsonify({"ok": True, "redo": len(valid), "accepted": n_accepted,
                    "manual_pending": n_manual})


@app.route("/api/ai_review/override", methods=["POST"])
def api_ai_review_override():
    """复核页：推翻某组的 AI 选择，重置为擂台初始态交回人工 PK。"""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    data = request.get_json(force=True) or {}
    gid = data.get("id")
    idx = data.get("index")
    with _state_lock():
        target = None
        for i, g in enumerate(SESSION.groups):
            if (gid is not None and g.id == gid) or (
                    idx is not None and i == int(idx)):
                target = g
                break
        if target is None:
            return jsonify({"error": "未找到此照片组，请刷新任务后重试。"}), 404
        reason = _arena_skip(target)
        if reason:
            return jsonify({"error": reason}), 409
        _queue_arena_group(target)
        SESSION.current_group = SESSION.groups.index(target)
        SESSION.ai_reviewed = False
        _validate_current_pair_locked()
        save_state(SESSION)
        gi = SESSION.current_group
    return jsonify({"ok": True, "group_index": gi})


@app.route("/api/ai_review/solo_decision", methods=["POST"])
def api_ai_review_solo_decision():
    """保存独照的人工保留/淘汰决定（规格 05 R18/R34–R37），不在此接口写盘。

    独照不能进入普通「重选组」流程，因为那条流程会把单张自动视为人工胜者。
    评级失败或待复核的独照沿用原规则；已评分独照仅在尚未接受、尚未写入时可改由人工决定，
    已接受的须先撤销接受，避免人工淘汰与已接受的星级决定并存。
    这里要求显式 decision；实际写入由 /api/ai_review/apply 在单独确认后执行。
    """
    from pic_selecter.rating_decisions_v2 import view as rating_view

    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    if not getattr(SESSION, "tycoon_ai", False):
        return jsonify({"error": "当前任务不使用深度选片复核，请从对应模式继续处理。"}), 400
    data = request.get_json(force=True) or {}
    decision = data.get("decision")
    if decision not in ("keep", "reject"):
        return jsonify({"error": "请选择保留或淘汰，再提交人工决定。"}), 400
    try:
        index = int(data.get("index"))
    except (TypeError, ValueError):
        return jsonify({"error": "bad index"}), 400

    with _state_lock():
        if index < 0 or index >= len(SESSION.groups):
            return jsonify({"error": "未找到此照片组，请刷新任务后重试。"}), 404
        group = SESSION.groups[index]
        if len(group.images) != 1:
            return jsonify({"error": "此操作仅用于独照；相似组请进入擂台比较。"}), 400
        if group.finished and group.applied:
            return jsonify({"error": "此组结果已处理，请先核对归档或写星记录。"}), 409
        path = group.images[0]
        if rating_view(group, path, SESSION)["preserve_original"]:
            return jsonify(error="请先取消保留原星级，再人工确认独照。"), 409
        score = (group.ai_scores or {}).get(path)
        if not _score_requires_review(score):
            # 已评分独照：只允许尚未决定、未接受、未写入的照片改由人工确认。
            shown = rating_view(group, path, SESSION)
            write = (group.rating_writes or {}).get(path) or {}
            if group.finished or group.review_status == "confirmed":
                return jsonify({"error": "此照片已有决定，请刷新任务结果。"}), 409
            if shown["score_accepted"] or (group.rating_decisions or {}).get(path, {}).get("accepted_evaluation_id"):
                return jsonify(error="这张已接受 AI 评级，请先撤销接受，再人工确认独照。"), 409
            if write.get("status") in {"written", "writing", "failed"} or group.move_log:
                return jsonify(error="这张已写入或正在核对文件操作，不能改为人工确认。"), 409

        # 保存人工决定（A1.1）：保留原始评分，写入独立人工决定字段。
        now = datetime.now().isoformat()
        group.review_status = "confirmed"
        group.decision_source = "manual_confirm" if decision == "keep" else "manual_reject"
        group.decided_at = now
        group.version = (group.version or 0) + 1
        group.review_resolutions = {path: f"人工{solo_decision_label(decision)}"}
        group.ai_picked = False
        if decision == "keep":
            group.winner = path
            group.losers = []
            group.ai_pick_reason = "人工复核保留"
        else:
            group.winner = None
            group.losers = [path]
            group.loser_reasons = {path: "人工复核淘汰"}
            group.auto_rejected = [path]
            group.auto_reject_reasons = {path: "人工复核淘汰"}
        group.finished = True
        save_state(SESSION)
        return jsonify({
            "ok": True,
            "decision": decision,
            "group_index": index,
            "path": path,
            "requires_apply": True,
            "applied": False,
            "all_finished": bool(SESSION.groups and all(g.finished for g in SESSION.groups)),
        })


def solo_decision_label(decision: str) -> str:
    return "保留" if decision == "keep" else "淘汰"


@app.route("/api/ai_review/confirm", methods=["POST"])
def api_ai_review_confirm():
    """A1.1 人工决定保存接口：保存用户对 AI 建议的最终保留/淘汰选择。

    请求体：
      - decisions：{group_index: {"winner": path}} 或 [{group_index, winner}, ...]
      - version：可选，用于冲突检测
    仅保存决定；不搬文件、不打星。通过 /api/ai_review/apply 再执行归档。
    """
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    if not getattr(SESSION, "tycoon_ai", False):
        return jsonify({"error": "当前任务不使用深度选片复核，请从对应模式继续处理。"}), 400
    data = request.get_json(force=True) or {}

    # 解析 decisions：支持对象 {group_index: {winner: path}} 或数组 [{group_index, winner}]
    raw = data.get("decisions") or {}
    items: list[dict] = []
    if isinstance(raw, dict):
        for idx_str, body in raw.items():
            try:
                items.append({"group_index": int(idx_str), "winner": str(body.get("winner", ""))})
            except (TypeError, ValueError):
                return jsonify({"error": "bad decision item", "item": idx_str}), 400
    elif isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                return jsonify({"error": "decision item must be object"}), 400
            try:
                items.append({"group_index": int(entry.get("group_index")),
                              "winner": str(entry.get("winner", ""))})
            except (TypeError, ValueError):
                return jsonify({"error": "bad decision item", "item": entry}), 400
    else:
        return jsonify({"error": "decisions must be object or array"}), 400

    # 冲突预检：任一已确认组 version 不匹配 → 409
    client_version = data.get("version")
    if client_version is not None:
        for it in items:
            idx = it["group_index"]
            if 0 <= idx < len(SESSION.groups):
                g = SESSION.groups[idx]
                if int(client_version) != int(g.version or 0):
                    return jsonify({"error": "version conflict",
                                    "group_index": idx,
                                    "server_version": g.version,
                                    "client_version": client_version}), 409

    now = datetime.now().isoformat()
    confirmed = []
    with _state_lock():
        for it in items:
            idx = it["group_index"]
            winner = it["winner"]
            if idx < 0 or idx >= len(SESSION.groups):
                return jsonify({"error": "未找到此照片组，请刷新任务后重试。", "group_index": idx}), 404
            g = SESSION.groups[idx]
            if g.applied:
                confirmed.append({"group_index": idx, "winner": g.winner, "already": True})
                continue
            if winner not in g.images:
                return jsonify({"error": "所选照片不属于此组，请刷新后重新选择。", "group_index": idx, "winner": winner}), 400
            g.winner = winner
            g.losers = [p for p in g.images if p != winner]
            g.finished = True
            g.review_status = "confirmed"
            g.decision_source = "manual_confirm"
            g.decided_at = now
            g.version = (g.version or 0) + 1
            g.review_resolutions = {
                winner: "人工确认保留",
                **{p: "人工确认淘汰" for p in g.losers}
            }
            confirmed.append({"group_index": idx, "winner": winner})
        save_state(SESSION)
    return jsonify({
        "ok": True,
        "confirmed": len(confirmed),
        "groups": confirmed,
        "requires_apply": True,
    })


@app.route("/api/ai_review/accept_reviewed", methods=["POST"])
def api_ai_review_accept_reviewed():
    """A1.1 兼容旧接口：对多图组评分失败的 AI 候选执行批量人工确认。

    仅处理多图组（重组组），不直接 apply；前端需调用 /api/ai_review/apply 执行归档。
    评分失败的独照不在此处理，走 solo_decision。
    """
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    if not getattr(SESSION, "tycoon_ai", False):
        return jsonify({"error": "当前任务不使用深度选片复核，请从对应模式继续处理。"}), 400
    with _state_lock():
        confirmed = []
        for index, group in enumerate(SESSION.groups):
            if getattr(group, "finished", False) or not getattr(group, "ai_picked", False):
                continue
            if len(group.images) <= 1:
                continue  # 独照不参与，走 solo_decision
            path = group.winner
            if not path:
                continue
            score = (group.ai_scores or {}).get(path)
            if not (_score_requires_review(score)
                    or score.get("verdict") == "reject"):
                continue  # 评分正常的组由「全部接受」处理
            if group.review_status == "confirmed":
                confirmed.append(index)
                continue
            group.review_status = "confirmed"
            group.decision_source = "manual_confirm"
            group.decided_at = datetime.now().isoformat()
            group.version = (group.version or 0) + 1
            group.review_resolutions = {**(group.review_resolutions or {}), path: "人工复核保留"}
            confirmed.append(index)
        if confirmed:
            save_state(SESSION)
        remaining = _group_score_review_items(SESSION)
        logger.info(f"[tycoon] 批量确认待复核：{len(confirmed)} 组，剩余待复核 {len(remaining)}")
        return jsonify({
            "ok": True,
            "accepted": len(confirmed),
            "confirmed_indexes": confirmed,
            "remaining_review": len(remaining),
            "requires_apply": True,
        })


def _apply_precheck(state: SessionState,
                    group_indexes: Optional[set[int]] = None) -> list[dict]:
    """逐组预检将要写入的确认结果；未选择的组保持不动。"""
    problems = []
    for idx, g in enumerate(state.groups):
        if group_indexes is not None and idx not in group_indexes:
            continue
        if g.applied:
            continue
        if not g.finished:
            problems.append({
                "group_index": idx, "id": g.id, "reason": "尚未保存人工决定",
                "kind": "not_decided",
                "images": list(g.images),
            })
            continue
        if getattr(g, "review_status", "") != "confirmed":
            problems.append({
                "group_index": idx, "id": g.id, "reason": "决定未确认",
                "kind": "not_confirmed",
                "images": list(g.images),
            })
            continue
        # 已确认的 AI 决定逐张检查未处理风险；人工决定不受旧 AI 评分缺失阻拦。
        if getattr(g, "ai_picked", False):
            for p in g.images:
                sc = (g.ai_scores or {}).get(p)
                unresolved = _ai_candidate_needs_review(g, p, sc)
                if len(g.images) > 1 and p == g.winner and isinstance(sc, dict) \
                        and sc.get("verdict") == "reject":
                    unresolved = True
                if unresolved and p not in (g.review_resolutions or {}):
                    problems.append({
                        "group_index": idx, "id": g.id,
                        "reason": "存在未处理的评分/技术风险", "kind": "unresolved_risk",
                        "path": p, "images": list(g.images),
                    })
                    break
    return problems


_ARCHIVE_OPERATIONS = archive_progress.Operations(root=DATA / "archive_operations")


def _archive_reply(record, *, query=False):
    payload = _ARCHIVE_OPERATIONS.payload(record)
    status = 200 if query else (202 if record["status"] == "running" else record["http_status"])
    return jsonify(payload), status


def _archive_replay():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error="归档请求需要 JSON 对象", code="INVALID_OPERATION_ID"), 400
    if "operation_id" not in data:
        return None
    operation_id, jid = data.get("operation_id"), data.get("job_id")
    if (not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 128
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-" for c in operation_id)
            or not isinstance(jid, str) or not jid):
        return jsonify(error="缺少 job_id 或 operation_id 无效", code="INVALID_OPERATION_ID"), 400
    denied = _security_check()
    if denied is not None:
        return denied
    expected = request.headers.get("X-Task-ID") or request.args.get("job_id")
    if expected and expected != jid:
        return jsonify(error="任务标识不一致", code="OPERATION_CONFLICT"), 409
    with _ARCHIVE_OPERATIONS.lock:
        try:
            record = _ARCHIVE_OPERATIONS.get(operation_id)
        except (OSError, ValueError) as exc:
            return jsonify(error=str(exc), code="ARCHIVE_RECEIPT_UNREADABLE"), 409
        if record is not None:
            if record["job_id"] != jid:
                return jsonify(error="operation_id 已用于其他归档任务", code="OPERATION_CONFLICT"), 409
            return _archive_reply(record)


@app.route("/api/ai_review/apply/status")
def api_ai_review_apply_status():
    denied = _security_check()
    if denied is not None:
        return denied
    jid, operation_id = request.args.get("job_id"), request.args.get("operation_id")
    if not jid or not operation_id:
        return jsonify(error="缺少 job_id 或 operation_id", code="INVALID_OPERATION_ID"), 400
    if request.headers.get("X-Task-ID", jid) != jid:
        return jsonify(error="任务标识不一致", code="OPERATION_CONFLICT"), 409
    with _ARCHIVE_OPERATIONS.lock:
        try:
            record = _ARCHIVE_OPERATIONS.get(operation_id)
        except (OSError, ValueError) as exc:
            return jsonify(error=str(exc), code="ARCHIVE_RECEIPT_UNREADABLE"), 409
        if record is None or record["job_id"] != jid:
            return jsonify(job_id=jid, operation_id=operation_id, status="unknown", code="OPERATION_NOT_FOUND",
                           error="未找到归档操作，请核对归档结果，勿自动重新提交"), 404
        return _archive_reply(record, query=True)


@app.route("/api/ai_review/apply/recover", methods=["POST"])
def api_ai_review_apply_recover():
    """Recover a lost receipt from files; never resubmit the old archive work."""
    from pic_selecter import archive_recovery
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error="归档核对需要 JSON 对象", code="INVALID_OPERATION_ID"), 400
    operation_id, jid = data.get("operation_id"), data.get("job_id")
    if (not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 128
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-" for c in operation_id)):
        return jsonify(error="归档操作号无效", code="INVALID_OPERATION_ID"), 400
    record = None
    with _state_lock():
        try:
            state = _rating_session(data)
            if not state.pipeline_version or state.mode not in {"copy", "move"} or not state.archive_root:
                raise ValueError("当前任务不支持自动核对旧归档，请保留记录并检查")
            with _ARCHIVE_OPERATIONS.lock:
                old = _ARCHIVE_OPERATIONS.get(operation_id)
                if old and old["job_id"] != jid:
                    return jsonify(error="归档操作号属于其他任务", code="OPERATION_CONFLICT"), 409
                if old and not old.get("recovery_required"):
                    return _archive_reply(old, query=True)
            record, _ = _ARCHIVE_OPERATIONS.begin(jid, operation_id)
            with _ARCHIVE_OPERATIONS.lock:
                record.update(status="running", stage="recovering", ended=None, recovery_required=True)
                _ARCHIVE_OPERATIONS._persist(record)
            from pic_selecter import rating_decisions_v2 as ratings
            paths = [p for group in state.groups for p in group.images
                     if ratings.valid_decision(group.rating_decisions.get(p, {}), group.ai_scores.get(p))]
            _ARCHIVE_OPERATIONS.prepare(record, paths, stage="recovering")
            def target(owner, group, path):
                level = ratings.archive_level(group, path)
                if owner.selection_config.get("archive_layout") == "levels_0123" and level is None:
                    raise ValueError("照片缺少有效归档等级")
                stars = group.rating_decisions[path]["effective_stars"]
                return _archive_target_dir(owner.folder, path, _score_archive_dir(owner, level, stars))
            result = archive_recovery.reconcile(state, owner_for=_group_owner, target_for=target,
                save=save_state, report=lambda p, outcome: _ARCHIVE_OPERATIONS.report(record, p, outcome))
            result["job_id"] = jid
            _ARCHIVE_OPERATIONS.finish(record, result, 200)
            with _ARCHIVE_OPERATIONS.lock:
                return _archive_reply(record, query=True)
        except (OSError, ValueError) as exc:
            if record is not None:
                try:
                    _ARCHIVE_OPERATIONS.finish(record, dict(ok=False, recovery_required=True,
                        error=str(exc), failed=[dict(reason=str(exc))]), 409)
                except OSError:
                    logger.exception("无法持久化归档核对失败回执")
            return jsonify(error=str(exc), code="ARCHIVE_RECOVERY_FAILED", recovery_required=True), 409


def _archive_batch_progress(state, before, result, report):
    """Legacy archive/rating commits stay batched; never add a save for progress."""
    if state.mode == "rate" and state.pipeline_version:
        from pic_selecter.rating_decisions_v2 import photo_id
        written = set(result.get("written", []))
        failed = {f.get("photo_id") for f in result.get("failed", [])}
        for group, paths, applied, aliases in before:
            for path in paths:
                pid = photo_id(path)
                report(path, "completed" if pid in written else "failed" if pid in failed else "skipped")
        return
    results = {r["group_index"]: r for r in result.get("results", [])}
    for idx, (group, paths, applied, aliases) in enumerate(before):
        entry = results.get(idx, {})
        failures = entry.get("failed", [])
        failed_paths = {aliases.get(f.get("path")) for f in failures}
        successes = [entry.get("winner"), *entry.get("extra_winners", []), *entry.get("losers", [])]
        success_paths = {e["from"] for e in successes if e}
        for path in paths:
            outcome = ("failed" if path in failed_paths or None in failed_paths else
                       "completed" if path in success_paths and not applied and not state.dry_run else "skipped")
            report(path, outcome)


@app.route("/api/ai_review/apply", methods=["POST"])
def api_ai_review_apply():
    data = request.get_json(silent=True) or {}
    if "operation_id" not in data:
        return _execute_ai_review_apply()
    state = _task_view("SESSION", globals()["SESSION"])
    if state is None or data["job_id"] != (state.job_id or getattr(g, "task_id", None) or ACTIVE_JOB or ""):
        return jsonify(error="任务已切换，请刷新后操作", code="TASK_MISMATCH"), 409
    with _state_lock():
        # Recheck after acquiring the business lock, in addition to the early replay path.
        replay = _archive_replay()
        if replay is not None:
            return replay
        try:
            record, created = _ARCHIVE_OPERATIONS.begin(data["job_id"], data["operation_id"])
        except ValueError as exc:
            return jsonify(error=str(exc), code="OPERATION_CAPACITY"), 503
        if not created:
            with _ARCHIVE_OPERATIONS.lock:
                if record["job_id"] != data["job_id"]:
                    return jsonify(error="operation_id 已用于其他归档任务", code="OPERATION_CONFLICT"), 409
                return _archive_reply(record)
        def report(path, outcome):
            if outcome == "processing" and _ARCHIVE_OPERATIONS.cancelled(record):
                return False
            _ARCHIVE_OPERATIONS.report(record, path, outcome)
            return True
        try:
            before = []
            pipeline_transfer = bool(state.pipeline_version) and state.mode != "rate"
            from pic_selecter import rating_decisions_v2 as ratings
            check_total = sum(len(set(group.images)) for group in state.groups)
            _ARCHIVE_OPERATIONS.check(record, total=check_total)
            checked, archive_paths = 0, []
            for group in state.groups:
                paths = list(dict.fromkeys(group.images))
                aliases = {}
                for path in paths:
                    _ARCHIVE_OPERATIONS.check(record, done=checked, path=path)
                    if pipeline_transfer:
                        if (ratings.valid_decision(group.rating_decisions.get(path, {}), group.ai_scores.get(path))
                                and (state.selection_config.get("archive_layout") != "levels_0123"
                                     or ratings.archive_level(group, path) is not None)):
                            archive_paths.append(path)
                    else:
                        aliases.update({related: path for related in
                                        [path, *state.companions.get(path, []),
                                         *[str(sidecar_path(p)) for p in [path, *state.companions.get(path, [])]]]})
                        archive_paths.append(path)
                    checked += 1
                    _ARCHIVE_OPERATIONS.check(record, done=checked, path=path)
                before.append((group, paths, group.applied, aliases))
            _ARCHIVE_OPERATIONS.prepare(record, archive_paths)
            response = app.make_response(_execute_ai_review_apply(report))
            result = response.get_json()
            result.setdefault("job_id", data["job_id"])
            if response.status_code < 400 and (not state.pipeline_version or state.mode == "rate"):
                _archive_batch_progress(state, before, result, report)
            _ARCHIVE_OPERATIONS.finish(record, result, response.status_code)
        except file_transfers.OwnershipError as exc:
            _ARCHIVE_OPERATIONS.finish(record, dict(ok=False, error=str(exc), code="TRANSFER_OWNER_CONFLICT"), 409)
        except Exception:
            logger.exception("archive apply failed")
            _ARCHIVE_OPERATIONS.finish(record, dict(ok=False, error="归档未完成，请核对已保存结果后重试",
                                                   code="ARCHIVE_FAILED"), 500)
        with _ARCHIVE_OPERATIONS.lock:
            return _archive_reply(record)


def _execute_ai_review_apply(progress=None):
    """全部照片确认且通过安全预检后，逐组写入结果。

    - 任一组尚未确认或仍有未处理风险，返回 409，保留所有照片。
    - 逐文件记录成功，失败不置 applied，可安全重试（重试依赖 move_log 去重）。
    """
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    if not getattr(SESSION, "tycoon_ai", False):
        return jsonify({"error": "当前任务不使用深度选片复核，请从对应模式继续处理。"}), 400
    with _state_lock():
        if "filename" in _operation_modes(SESSION) and any(r.get("recovery_required")
                for r in _ARCHIVE_OPERATIONS.for_jobs(_task_scope_ids(SESSION.job_id))):
            return jsonify(ok=False, error="请先核对原归档后再继续", code="ARCHIVE_RECOVERY_REQUIRED",
                           recovery_required=True), 409
        if SESSION.pipeline_version:
            from pic_selecter.edition import assert_no_legacy_conflict
            try:
                assert_no_legacy_conflict(SESSION.folder)
            except ValueError as exc:
                return jsonify({"error":str(exc)}),409
            action_id = (request.get_json(silent=True) or {}).get("operation_id") or uuid.uuid4().hex
            for child in list(getattr(SESSION, "_part_sessions", {}).values()) or [SESSION]:
                child._archive_operation_id = action_id
                child._rating_operation_id = action_id
            if SESSION.mode == "rate":
                from pic_selecter import rating_decisions_v2 as ratings
                versions={ratings.photo_id(p):d["version"] for g in SESSION.groups for p,d in g.rating_decisions.items() if "version" in d}
                result=ratings.write(SESSION,save_state,versions)
                return jsonify(ok=not (result["failed"] or result["blocked"]),**result)
            results=[dict(group_index=idx,**_apply_scored_group(g,SESSION,progress)) for idx,g in enumerate(SESSION.groups)]
            save_state(SESSION)
            failures=[f for r in results for f in r.get("failed",[])]
            return jsonify(ok=not failures,results=results,failed=failures,
                applied_groups=sum(g.applied for g in SESSION.groups),
                pending_groups=[i for i,g in enumerate(SESSION.groups) if not g.applied])
        problems = _apply_precheck(SESSION)
        if problems:
            return jsonify({
                "ok": False, "blocked": True,
                "error": "请先完成全部照片的确认或人工裁决，再执行写入",
                "problems": problems,
                "score_review_pending": _group_score_review_items(SESSION),
            }), 409
        confirmed = {idx for idx, group in enumerate(SESSION.groups)
                     if not group.applied and group.finished
                     and group.review_status == "confirmed"}
        if not confirmed:
            problems = _apply_precheck(SESSION)
            return jsonify({
                "ok": False, "blocked": True,
                "error": "尚无已确认且待写入的组",
                "problems": problems,
                "score_review_pending": _group_score_review_items(SESSION),
            }), 409
        problems = _apply_precheck(SESSION, confirmed)
        blocked_indexes = {problem["group_index"] for problem in problems}
        candidates = confirmed - blocked_indexes
        if not candidates:
            return jsonify({
                "ok": False, "blocked": True,
                "error": "已确认组均存在未处理风险，已阻止写入",
                "problems": problems,
                "score_review_pending": _group_score_review_items(SESSION),
            }), 409
        results = []
        total_failed = []
        applied_groups = 0
        for idx, g in enumerate(SESSION.groups):
            if idx not in candidates:
                continue
            res = apply_group(g, SESSION.folder, SESSION.dry_run, SESSION.mode, SESSION)
            results.append({"group_index": idx, **res})
            if g.applied:
                applied_groups += 1
            for f in (res.get("failed") or []):
                total_failed.append({"group_index": idx, **f})
        SESSION.ai_reviewed = bool(
            SESSION.groups and all(g.applied for g in SESSION.groups)
        )
        save_state(SESSION)
        _sync_terminal_status_locked()
        all_applied = bool(SESSION.groups and all(g.applied for g in SESSION.groups))
        pending_groups = [i for i, g in enumerate(SESSION.groups) if not g.applied]
    logger.info(f"[tycoon] 归档执行：成功 {applied_groups} 组，失败文件 {len(total_failed)}，"
                f"未归档组 {len(pending_groups)}")
    return jsonify({
        "ok": not total_failed,
        "applied_groups": applied_groups,
        "failed": total_failed,
        "results": results,
        "skipped": [{
            "group_index": idx,
            "reason": "; ".join(problem["reason"] for problem in problems
                                if problem["group_index"] == idx),
        } for idx in sorted(blocked_indexes)],
        "problems": problems,
        "pending_groups": pending_groups,
        "all_applied": all_applied,
    })


def _skip_finished_locked() -> None:
    # 擂台视角：finished 组跳过；土豪模式 v2 中 ai_picked 组（AI 已选、等复核）
    # 也不进擂台——它们只由复核页「全部接受 / 重选」处理。
    SESSION = _task_view("SESSION", globals()["SESSION"])
    _refresh_merged_groups(SESSION)
    while SESSION.current_group < len(SESSION.groups):
        g = SESSION.groups[SESSION.current_group]
        if g.finished or getattr(g, "ai_picked", False):
            SESSION.current_group += 1
        else:
            break
    if SESSION.tycoon_ai and SESSION.current_group >= len(SESSION.groups):
        # Newly queued groups before the resumed duel still need their turn.
        SESSION.current_group = next((i for i, g in enumerate(SESSION.groups)
                                      if not g.finished and not g.ai_picked and (g.left or g.right or g.pending)),
                                     len(SESSION.groups))


def _validate_current_pair_locked() -> None:
    """派发前预检 left/right：解码失败的自动入 losers，从 pending 补一张。"""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return
    if SESSION.tycoon_ai and SESSION.pipeline_version:
        # A missing preview is not a vote. Await explicit manual choice or reconnection.
        return
    while SESSION.current_group < len(SESSION.groups):
        g = SESSION.groups[SESSION.current_group]
        if g.finished:
            SESSION.current_group += 1
            continue
        changed = False
        for side in ("left", "right"):
            p = getattr(g, side)
            if not p:
                continue
            if not _decode_ok(p):
                _record_skipped(SESSION.folder, [(p, "decode_error_at_dispatch")])
                g.losers.append(p)
                setattr(g, side, None)
                changed = True
        if changed:
            if g.pending and g.left is None:
                g.left = g.pending.pop(0)
            if g.pending and g.right is None:
                g.right = g.pending.pop(0)
            if not g.pending:
                if g.left and not g.right:
                    g.winner = g.left
                    g.finished = True
                elif g.right and not g.left:
                    g.winner = g.right
                    g.finished = True
                elif not g.left and not g.right:
                    g.finished = True
            if g.finished:
                apply_group(g, SESSION.folder, SESSION.dry_run, SESSION.mode, SESSION)
                SESSION.current_group += 1
                save_state(SESSION)
                continue
            save_state(SESSION)
        break


def _decode_ok(path: str) -> bool:
    image = _safe_open_image(Path(path))
    if image is None:
        return False
    image.close()
    return True


def _explicit_arena() -> bool:
    return has_request_context() and request.headers.get("X-LumeSift-Arena") == "2.4"


def _arena_mismatch(group, payload):
    if not _explicit_arena():
        return False
    return payload.get("expected") != {"id": group.id, "left": group.left, "right": group.right,
                                       "remaining": len(group.pending) + bool(group.left) + bool(group.right)}


def _arena_stale():
    return jsonify(error="当前对局已更新，请重新核对照片后再选择。", code="ARENA_STALE"), 409


def _arena_completed(response, group, number):
    if not _explicit_arena() or not group.finished or not hasattr(response, "get_json"):
        return response
    return jsonify({**response.get_json(), "resolved": {"number": number,
                    "kept": len(group.extra_winners) + bool(group.winner), "dropped": len(group.losers)}})


@app.route("/api/group")
def api_group():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    with _state_lock():
        _skip_finished_locked()
        if not _explicit_arena():
            _validate_current_pair_locked()
        if SESSION.current_group >= len(SESSION.groups):
            pending = [i for i, group in enumerate(SESSION.groups) if group.finished and not group.applied]
            awaiting_write = pending and all(SESSION.groups[i].decision_source == "manual_arena" for i in pending)
            if pending and not SESSION.dry_run and not SESSION.tycoon_ai and not (_explicit_arena() and awaiting_write):
                return jsonify(error="归档未完成，任务记录已保留，请检查目标目录后重试",
                               code="ARCHIVE_INCOMPLETE", done=False, pending_groups=pending), 409
            return jsonify({"done": True, **({"awaiting_write": True} if awaiting_write else {})})
        g = SESSION.groups[SESSION.current_group]
        payload = {"done": False, "group": _serialize_group(g, SESSION.current_group)}
        if _explicit_arena() and request.method == "GET":
            payload["queue"] = [{"id": group.id, "number": group.arena_number or i + 1}
                                for i, group in enumerate(SESSION.groups)
                                if not group.finished and not group.ai_picked]
        return jsonify(payload)


def _push_undo_locked() -> None:
    SESSION = _task_view("SESSION", globals()["SESSION"])
    g = SESSION.groups[SESSION.current_group]
    SESSION.undo_stack.append({
        "group_index": SESSION.current_group,
        "snapshot": asdict(g),
    })
    if len(SESSION.undo_stack) > 50:
        SESSION.undo_stack = SESSION.undo_stack[-50:]


def _finalize_group_locked() -> Optional[dict]:
    SESSION = _task_view("SESSION", globals()["SESSION"])
    g = SESSION.groups[SESSION.current_group]
    if g.finished:
        if SESSION.tycoon_ai:
            # AI 复核中的擂台只保存裁决，写盘统一由独立写入按钮触发。
            g.review_status = "confirmed"
            g.decision_source = "manual_arena"
            g.decided_at = datetime.now().isoformat()
            g.version = (g.version or 0) + 1
            kept = set(g.extra_winners or []) | ({g.winner} if g.winner else set())
            g.review_resolutions = {
                path: "擂台人工确认保留" if path in kept else "擂台人工确认淘汰"
                for path in g.images
            }
            if SESSION.pipeline_version:
                from pic_selecter import rating_decisions_v2 as ratings
                owner = _group_owner(SESSION, g)
                owner._accept_operation_id = uuid.uuid4().hex
                try:
                    result = ratings.accept(owner, owner.selection_config.get("rating_policy", "preserve_manual"), [],
                                            only_ids={ratings.photo_id(path) for path in g.images})
                    if result["skipped"]:
                        raise ValueError("；".join(item["reason"] for item in result["skipped"]))
                except (OSError, ValueError) as exc:
                    # Keep the pre-choice group and decisions together when identity checks fail.
                    g.__dict__.update(_group_from_dict(SESSION.undo_stack.pop()["snapshot"]).__dict__)
                    save_state(SESSION)
                    return {"error": str(exc), "code": "ARENA_DECISION_CONFLICT"}
        elif _explicit_arena() and not SESSION.dry_run:
            g.decision_source = "manual_arena"
            g.review_status = "confirmed"
            g.decided_at = datetime.now().isoformat()
        else:
            result = apply_group(g, SESSION.folder, SESSION.dry_run, SESSION.mode, SESSION)
            if result.get("failed"):
                for f in result["failed"]:
                    logger.warning(f"apply 失败 {f['path']}: {f['reason']}")
        finished_idx = SESSION.current_group
        SESSION.current_group += 1
        SESSION.undo_stack = [u for u in SESSION.undo_stack
                              if u["group_index"] != finished_idx]
    save_state(SESSION)
    # 土豪流程：最后一组擂台打完后，任务状态从「待复核」转为 done
    _sync_terminal_status_locked()


def _record_preference(left_path: Optional[str], right_path: Optional[str],
                        loser_side: str) -> None:
    """擂台每决一次，记一次用户在三维度上的倾向。"""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return
    if loser_side not in ("left", "right"):
        return  # "both" / "neither" 不是双图择一，不计偏好
    if not left_path or not right_path:
        return
    lm = SESSION.meta.get(left_path) or {}
    rm = SESSION.meta.get(right_path) or {}
    winner_meta = rm if loser_side == "left" else lm
    loser_meta = lm if loser_side == "left" else rm

    def _f(d, k):
        v = d.get(k)
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    SESSION.pref_decisions += 1
    # 美学分
    wa, la = _f(winner_meta, "aesthetic_score"), _f(loser_meta, "aesthetic_score")
    if wa is not None and la is not None and abs(wa - la) > 0.2:
        if wa > la:
            SESSION.pref_aesthetic_chosen += 1
        else:
            SESSION.pref_aesthetic_passed += 1
    # 主体锐度（脸 > 显著区 > 整图）
    def _sharp(m):
        return (_f(m, "face_sharpness") or _f(m, "salient_sharpness") or
                _f(m, "blur_score") or 0.0)
    ws, ls = _sharp(winner_meta), _sharp(loser_meta)
    if abs(ws - ls) > 5:
        if ws > ls:
            SESSION.pref_sharper_chosen += 1
        else:
            SESSION.pref_sharper_passed += 1
    # 亮度
    wb, lb = _f(winner_meta, "brightness_mean"), _f(loser_meta, "brightness_mean")
    if wb is not None and lb is not None and abs(wb - lb) > 5:
        if wb > lb:
            SESSION.pref_brighter_chosen += 1
        else:
            SESSION.pref_brighter_passed += 1


@app.route("/api/choose", methods=["POST"])
def api_choose():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    data = request.get_json(force=True)
    side = data.get("loser")
    if side not in ("left", "right", "both", "neither"):
        return jsonify({"error": "无法识别要淘汰的照片，请刷新当前组后重试。"}), 400
    with _state_lock():
        _skip_finished_locked()
        if SESSION.current_group >= len(SESSION.groups):
            return jsonify({"done": True})
        g = SESSION.groups[SESSION.current_group]
        if _arena_mismatch(g, data):
            return _arena_stale()
        number = g.arena_number or SESSION.current_group + 1
        _push_undo_locked()
        # 在 advance 之前记下 left/right（advance 后会改）
        left_before = g.left
        right_before = g.right
        advance(g, side, arena=_explicit_arena())
        _record_preference(left_before, right_before, side)
        problem = _finalize_group_locked()
        if problem:
            return jsonify(problem), 409
    return _arena_completed(api_group(), g, number)


@app.route("/api/kick", methods=["POST"])
def api_kick():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    data = request.get_json(force=True)
    side = data.get("side")
    if side not in ("left", "right"):
        return jsonify({"error": "请选择左侧或右侧照片后重试。"}), 400
    with _state_lock():
        _skip_finished_locked()
        if SESSION.current_group >= len(SESSION.groups):
            return jsonify({"done": True})
        g = SESSION.groups[SESSION.current_group]
        if _arena_mismatch(g, data):
            return _arena_stale()
        number = g.arena_number or SESSION.current_group + 1
        _push_undo_locked()
        if not kick_side(g, side, arena=_explicit_arena()):
            SESSION.undo_stack.pop()
            return jsonify({"error": "no image on side"}), 400
        problem = _finalize_group_locked()
        if problem:
            return jsonify(problem), 409
    return _arena_completed(api_group(), g, number)


@app.route("/api/undo", methods=["POST"])
def api_undo():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    with _state_lock():
        if _explicit_arena() and (SESSION.current_group >= len(SESSION.groups) or
                _arena_mismatch(SESSION.groups[SESSION.current_group], request.get_json(silent=True) or {})):
            return _arena_stale()
        if not SESSION.undo_stack:
            return jsonify({"undone": False, **_payload_group()})
        last = SESSION.undo_stack[-1]
        if last["group_index"] != SESSION.current_group:
            return jsonify({"undone": False, **_payload_group()})
        SESSION.undo_stack.pop()
        snap = last["snapshot"]
        restored = _group_from_dict(snap)
        owner = _group_owner(SESSION, SESSION.groups[SESSION.current_group])
        if owner is not SESSION:
            owner.groups = [restored if group.id == restored.id else group for group in owner.groups]
        SESSION.groups[SESSION.current_group] = restored
        save_state(SESSION)
    return jsonify({"undone": True, **_payload_group()})


def _payload_group():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return {"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}
    _skip_finished_locked()
    if not _explicit_arena():
        _validate_current_pair_locked()
    if SESSION.current_group >= len(SESSION.groups):
        return {"done": True}
    g = SESSION.groups[SESSION.current_group]
    return {"done": False, "group": _serialize_group(g, SESSION.current_group)}


@app.route("/api/skip_group", methods=["POST"])
def api_skip_group():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    with _state_lock():
        if SESSION.current_group < len(SESSION.groups):
            if _arena_mismatch(SESSION.groups[SESSION.current_group], request.get_json(silent=True) or {}):
                return _arena_stale()
            if _explicit_arena() and sum(not group.finished and not group.ai_picked for group in SESSION.groups) <= 1:
                return jsonify({"last_group": True, **_payload_group()})
            if _explicit_arena():
                for index, group in enumerate(SESSION.groups, 1):
                    group.arena_number = group.arena_number or index
            g = SESSION.groups.pop(SESSION.current_group)
            SESSION.groups.append(g)
        SESSION.undo_stack = []
        save_state(SESSION)
    return api_group()


@app.route("/api/reopen_group", methods=["POST"])
def api_reopen_group():
    """跨组反悔：按 group_id 找到一个已 finished 的组，把它的 winners/losers
    物理还原回根目录，重置决策状态，把用户带回擂台从头挑这一组。"""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    data = request.get_json(force=True) or {}
    gid = data.get("group_id") or ""
    if not gid:
        return jsonify({"error": "缺少 group_id"}), 400
    with _state_lock():
        idx = next((i for i, g in enumerate(SESSION.groups) if g.id == gid), -1)
        if idx < 0:
            return jsonify({"error": "找不到该组"}), 404
        g = SESSION.groups[idx]
        if not g.finished:
            return jsonify({"error": "该组还没决定，无需反悔"}), 400
        result = reopen_group(g, SESSION.folder, SESSION.mode, SESSION)
        # 跳到这组重新挑；undo_stack 整体作废（snapshot 引用的是旧状态）
        SESSION.current_group = idx
        SESSION.undo_stack = []
        save_state(SESSION)
        if result["failed"]:
            for f in result["failed"]:
                logger.warning(f"reopen 还原失败 {f['path']}: {f['reason']}")
    payload = api_group().get_json()
    payload["reopened"] = True
    payload["failed"] = result["failed"]
    return jsonify(payload)


@app.route("/api/llm_suggest", methods=["POST"])
def api_llm_suggest():
    """土豪模式下，AI 对当前擂台两张图给出构图建议。

    请求体：{"left": <path>, "right": <path>, "model": <model_id>}
    返回：{"winner": "left"|"right"|"tie", "reason": "..."}
    """
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    if SESSION.engine != "tycoon" and not _explicit_arena():
        return jsonify({"error": "仅深度选片模式可用 AI 建议"}), 400

    data = request.get_json(force=True) or {}
    left = data.get("left") or ""
    right = data.get("right") or ""
    model = (data.get("model") or "").strip()
    if not left or not right:
        return jsonify({"error": "缺少 left / right"}), 400
    if not model and not _explicit_arena():
        return jsonify({"error": "缺少 model"}), 400

    with _state_lock():
        if _explicit_arena():
            if SESSION.current_group >= len(SESSION.groups):
                return _arena_stale()
            group = SESSION.groups[SESSION.current_group]
            if (left, right) != (group.left, group.right):
                return _arena_stale()
        if not Path(left).exists():
            return jsonify({"error": f"文件不存在: {left}"}), 400
        if not Path(right).exists():
            return jsonify({"error": f"文件不存在: {right}"}), 400

        try:
            from pic_selecter import llm_judge
            from pic_selecter.grouper import _load_image_for_analysis
            if _explicit_arena() and not model:
                model = str(SESSION.llm_model or llm_judge.active_config().get("model") or "")
            if not model:
                return jsonify(error="当前任务未配置模型，无法请求 AI 建议。"), 400
            companions = SESSION.companions or {}
            left_comp = companions.get(left, [])
            right_comp = companions.get(right, [])
            pil_left = _load_image_for_analysis(left, left_comp)
            pil_right = _load_image_for_analysis(right, right_comp)
            job = JOBS.get(SESSION.job_id) or JobState(
                folder=SESSION.folder, dry_run=SESSION.dry_run, engine="tycoon",
                llm_model=SESSION.llm_model or model,
                llm_provider=SESSION.llm_provider, llm_base_url=SESSION.llm_base_url, llm_pool=SESSION.llm_pool,
            )
            config_token = llm_judge.set_thread_config(_llm_config_for_job(job))
            try:
                result = llm_judge.compare_images_with_fallback(pil_left, pil_right, model)
            finally:
                llm_judge.reset_thread_config(config_token)
            return jsonify(result)
        except llm_judge.RateLimitError as e:
            return jsonify({"error": f"AI 接口限流：{e}"}), 429
        except llm_judge.LLMJudgeError as e:
            return jsonify({"error": f"AI 判断失败：{e}"}), 500
        except Exception as e:
            logger.exception("llm_suggest failed")
            return jsonify({"error": f"内部错误：{type(e).__name__}: {e}"}), 500
    return jsonify(payload)


# ---------------- 图片接口 ----------------

def _placeholder_response(status=200) -> Response:
    resp = Response(_BROKEN_PLACEHOLDER_SVG, status=status, mimetype="image/svg+xml")
    resp.headers["X-Image-Status"] = "failed"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _validate_path_under_folder(raw: str) -> Optional[Path]:
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return None
    p = Path(raw).resolve()
    base = Path(SESSION.folder).resolve()
    if not p.is_relative_to(base) or not p.exists():
        for group in SESSION.groups:
            owner = _group_owner(SESSION, group)
            root = (_archive_base(owner) if not owner.tycoon_ai else _score_archive_base(owner)).resolve()
            for entry in group.move_log:
                if entry.get("kind") not in {"winner", "loser", "score", "restored"}:
                    continue
                target = Path(entry.get("dst", "")).resolve()
                source = Path(entry.get("src", "")).resolve()
                if (target == p or source == p and SESSION.mode == "move") and target.is_relative_to(root) and target.is_file():
                    return target
        return None
    return p


def _publish_review_images(state):
    """Publish immutable grants while holding the caller's task lock (or before load)."""
    if not (state.tycoon_ai or state.pipeline_version):
        return
    from types import MappingProxyType
    items = {item.get("path"): item.get("thumb") for item in state.photo_items}
    grants = {}
    for group in state.groups:
        owner = _group_owner(state, group)
        policy = file_checks.saved(owner)
        for path in group.images + group.auto_rejected:
            grants[path] = (source_relocation.translate(path, owner.folder, source_relocation.home(owner)),
                            policy, items.get(path), owner.job_id)
        for entry in group.move_log:
            if entry.get("src") in grants and entry.get("dst"):
                grants[entry["dst"]] = grants[entry["src"]]
    for path in [*state.prescreen_rejected, *items]:
        if path not in grants:
            owners = [child for child in getattr(state, "_part_sessions", {}).values()
                      if path in child.prescreen_rejected or any(item.get("path") == path for item in child.photo_items)]
            owner = owners[0] if len(owners) == 1 else state
            if not getattr(state, "_part_sessions", None) or len(owners) == 1:
                grants[path] = (source_relocation.translate(path, owner.folder, source_relocation.home(owner)),
                                file_checks.saved(owner), items.get(path), owner.job_id)
    snapshot = (state.job_id, tuple((jid, JOBS.get(jid)) for jid in getattr(state, "_part_sessions", {})), MappingProxyType(grants))
    with _SWITCH_LOCK:
        state._review_image_snapshot = snapshot
        job = JOBS.get(state.job_id)
        if job is not None:
            job._review_image_snapshot = snapshot


_PREVIEW_REBUILD_REASONS = {
    "offline": "原片目录未连接，连接后再重试。",
    "changed": "原片在分析后已改动，不能用它补建预览；请重新分析这个任务。",
    "unverified": "缺少分析时的原片身份记录，无法安全补建预览。",
    "unreadable": "原片无法读取，未能补建预览。",
}


def _preview_rebuild_identity(raw, source, policy, owner_id):
    """补建前核对原片仍是分析时那一张。返回 (companions, folder, 失败原因)。

    依据优先取预览缓存索引（逐文件大小、修改时间与内容指纹）；索引也丢失时取任务清单
    （分析时记录的大小、修改时间；文件名检查方式另核对弱身份）。任何一项缺失或不符都拒绝补建。
    """
    owner_state = SESSIONS.get(owner_id) or (SESSION if getattr(SESSION, "job_id", None) == owner_id else None)
    owner_job = JOBS.get(owner_id)
    folder = source_relocation.home(owner_state) if owner_state is not None else str(Path(source).parent)
    try:
        if not Path(source).is_file():
            return None, folder, "offline"
        index = photo_cache.ROOT / (photo_cache.key(source, policy) + ".json")
        record = None
        if index.is_file() and not index.is_symlink():
            record = json.loads(index.read_text())
            if not (isinstance(record, dict) and record.get("version") == 1 and record.get("path") == source
                    and record.get("file_check_mode", "content") == policy and isinstance(record.get("sources"), list)):
                record = None
        if record is not None:
            companions = list(record.get("companions") or [])
            if [photo_cache.source_record(p) for p in (source, *companions)] != record["sources"]:
                return None, folder, "changed"
            if policy == "filename":
                if record.get("weak_identity") != file_checks.weak_identity(source, companions):
                    return None, folder, "changed"
            elif photo_cache._source_hashes(source, companions)[0] != record.get("fingerprint"):
                return None, folder, "changed"
            return companions, record.get("folder") or folder, None
        saved = next((r for r in (getattr(owner_job, "input_manifest", None) or []) if r.get("path") in (raw, source)), None)
        if not saved or saved.get("size") is None or saved.get("mtime_ns") is None:
            return None, folder, "unverified"
        companions = list(saved.get("companions") or [])
        current = Path(source).stat()
        if (current.st_size, current.st_mtime_ns) != (saved["size"], saved["mtime_ns"]):
            return None, folder, "changed"
        for companion, stats in zip(companions, saved.get("companion_stats") or []):
            st = Path(companion).stat()
            if (st.st_size, st.st_mtime_ns) != (stats.get("size"), stats.get("mtime_ns")):
                return None, folder, "changed"
        if policy == "filename" and saved.get("weak_identity") != file_checks.weak_identity(source, companions):
            return None, folder, "changed"
        return companions, folder, None
    except FileNotFoundError:
        return None, folder, "offline"
    except (OSError, ValueError, TypeError, KeyError):
        return None, folder, "unreadable"


def _rebuild_review_preview(raw, source, policy, owner_id):
    """用户在擂台/选片点「重试」且受控缓存都已丢失时，从原片安全补建分析预览。

    只读原片；预览按 photo_cache 的原子流程写入本机数据目录；不改原片、不重新评级。
    """
    companions, folder, reason = _preview_rebuild_identity(raw, source, policy, owner_id)
    if reason is None:
        try:
            record = photo_cache.ensure(source, companions, folder=folder, file_check_mode=policy)
            response = send_file(record["image_path"], mimetype="image/jpeg", max_age=0, conditional=False)
            response.headers["X-Image-Rebuilt"] = "1"
            logger.info(f"预览缓存缺失，已核对原片身份后补建：{Path(source).name}")
            return response
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning(f"补建预览失败 {Path(source).name}: {exc}")
            reason = "changed" if "变化" in str(exc) else "unreadable"
    response = _placeholder_response()
    response.headers["X-Image-Reason"] = reason
    return response


def _saved_review_image(snapshot, raw, rebuild=False):
    """Read only controlled local artifacts from a fixed member/owner grant."""
    grant = snapshot[2].get(raw)
    if grant is None:
        return _placeholder_response()
    source, policy, thumb, owner = grant
    try:
        index = photo_cache.ROOT / (photo_cache.key(source, policy) + ".json")
        if not index.resolve().is_relative_to(photo_cache.ROOT.resolve()):
            return _placeholder_response()
        record = json.loads(index.read_text())
        if not isinstance(record, dict):
            return _placeholder_response()
        image = photo_cache.ROOT / record["image"]
        if (record.get("version") == 1 and record.get("path") == source
                and record.get("file_check_mode", "content") == policy
                and image.parent == photo_cache.ROOT and image.suffix == ".jpg"
                and image.resolve().is_relative_to(photo_cache.ROOT.resolve())
                and photo_cache.preview_matches(image, record.get("preview_stat"))):
            return send_file(image, mimetype="image/jpeg", max_age=0, conditional=True)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    if thumb:
        try:
            image = Path(thumb)
            if (image.suffix.lower() in {".jpg", ".jpeg"} and image.is_relative_to(DATA / "work")
                    and image.resolve().is_relative_to((DATA / "work").resolve())):
                return send_file(image, mimetype="image/jpeg", max_age=0, conditional=True)
        except (OSError, ValueError):
            pass
    if rebuild:
        return _rebuild_review_preview(raw, source, policy, owner)
    return _placeholder_response()


def _saved_processing_image(job, raw):
    """Grant only this task's exact members; never probe the original disk for a thumbnail."""
    items = job.photo_items or job.input_manifest or job.input_candidates or []
    cached = getattr(job, "_processing_image_items", None)
    if cached is None or cached[0] is not items or cached[1] != len(items):
        cached = (items, len(items), {item["path"]: item for item in items})
        job._processing_image_items = cached
    item = cached[2].get(raw)
    if item is None or item.get("path") != raw:
        return _placeholder_response(503)
    grant = (raw, job.file_check_mode, item.get("thumb"), job.job_id)
    response = _saved_review_image((job.job_id, (), {raw: grant}), raw)
    # A successful SVG would trigger img.onload and suppress finite recovery retries.
    if response.headers.get("X-Image-Status") == "failed":
        response.status_code = 503
    return response


@app.route("/api/image")
def api_image():
    """每次都现解、不写盘缓存。SESSION 不存在时也允许（着陆页样图 / 处理页流缩略图）。"""
    JOB = _task_view("JOB", globals()["JOB"])
    SESSION = _task_view("SESSION", globals()["SESSION"])
    raw = request.args.get("path", "")
    if not raw:
        return _placeholder_response()
    snapshot = getattr(g, "review_image_snapshot", None)
    if snapshot is not None or (SESSION is not None and (SESSION.tycoon_ai or SESSION.pipeline_version)):
        # rebuild=1 只由界面的「重试」发出：受控缓存都丢失时才核对原片并补建预览。
        rebuild = request.args.get("rebuild") == "1"
        return _saved_review_image(snapshot, raw, rebuild) if snapshot else _placeholder_response()
    if JOB is not None and JOB.pipeline_version:
        return _saved_processing_image(JOB, raw)
    try:
        max_side = int(request.args.get("w", THUMB_MAX))
    except ValueError:
        max_side = THUMB_MAX
    max_side = max(64, min(max_side, THUMB_MAX))

    p = Path(raw).resolve()
    roots = [Path(s.folder).resolve() for s in list(SESSIONS.values())]
    roots += [Path(j.folder).resolve() for j in list(JOBS.values()) if j.folder]
    if SESSION is not None:
        roots.append(Path(SESSION.folder).resolve())
    if JOB is not None and JOB.folder:
        roots.append(Path(JOB.folder).resolve())
    if not any(p.is_relative_to(root) for root in roots) and _validate_path_under_folder(str(p)) is None:
        return _placeholder_response()
    preview = photo_cache.lookup(str(p))
    if preview:
        try:
            return send_file(preview["image_path"], mimetype="image/jpeg", max_age=0, conditional=True)
        except OSError:
            pass

    # 任务起点预生成的 512px 缩略图优先直接返回，避免处理页/复核页重复解码原片。
    cache_folder = SESSION.folder if SESSION is not None else (JOB.folder if JOB is not None else None)
    if cache_folder:
        cached = _thumb_file_for(cache_folder, str(p), 512)
        if cached.exists() and max_side <= 512:
            try:
                return send_file(cached, mimetype="image/jpeg",
                                 max_age=86400, conditional=True)
            except Exception:
                pass

    if not p.is_file():
        p = _validate_path_under_folder(str(p))
        if p is None:
            return _placeholder_response()

    try:
        # _safe_open_image 内部已经处理 RAW（走 rawpy.extract_thumb），
        # 这里走它能拿到统一的 PIL Image，下面缩放/编码逻辑就跟普通图一样。
        img = _safe_open_image(p)
        if img is None:
            return _placeholder_response()
        try:
            img = ImageOps.exif_transpose(img)
            if max(img.size) > max_side:
                img.thumbnail((max_side, max_side), Image.LANCZOS)
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=86)
            data_bytes = buf.getvalue()
            resp = Response(data_bytes, mimetype="image/jpeg")
            resp.headers["Cache-Control"] = "no-store"
            return resp
        finally:
            try:
                img.close()
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"图片解码失败 {p}: {e}")
        return _placeholder_response()


@app.route("/api/folder_preview")
def api_folder_preview():
    """只允许 peek_folder 签发的少量样图，独立于正在进行的任务目录。"""
    try:
        grant = _FOLDER_PREVIEW_SIGNER.loads(request.args.get("token", ""), max_age=3600)
        path, root = Path(grant["path"]).resolve(), Path(grant["folder"]).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() not in grouper.IMAGE_EXTS | grouper.RAW_EXTS:
            raise ValueError("无效预览范围")
    except (BadData, KeyError, TypeError, ValueError):
        return jsonify(error="预览授权已失效，请重新选择目录", kind="expired"), 403
    with _FOLDER_PREVIEW_SLOTS:
        if not path.is_file():
            # A move can remove the source while the saved task thumbnail is still usable.
            job = JOBS.get(grant.get("job_id"))
            if job is not None and job.folder == grant["folder"]:
                cached = _saved_processing_image(job, grant["path"])
                if cached.status_code == 200:
                    cached.headers["Cache-Control"] = "private, max-age=300"
                    return cached
            if not root.is_dir():
                return jsonify(error="照片目录不可用，请检查磁盘连接", kind="offline"), 404
            return jsonify(error="预览文件不存在或无法访问", kind="missing"), 404
        image = photo_cache.image(str(path))
        if image is None:
            image = _safe_open_image(path)
        # 仅作首页预览，不把未经配对核验的同名图片当作分析源。
        if image is None and path.suffix.lower() in grouper.RAW_EXTS:
            try:
                for companion in path.parent.iterdir():
                    if (companion.stem.lower() == path.stem.lower() and companion.suffix.lower() in grouper.IMAGE_EXTS
                            and companion.resolve().is_relative_to(root)):
                        image = _safe_open_image(companion)
                        if image is not None:
                            break
            except OSError:
                return jsonify(error="照片目录不可用，请检查磁盘连接或访问权限", kind="offline"), 404
        if image is None:
            return jsonify(error="无法解码此格式的预览，已尝试其他样图", kind="decode"), 422
        try:
            image = ImageOps.exif_transpose(image)
            image.thumbnail((300, 300), Image.Resampling.LANCZOS)
            if image.mode != "RGB":
                image = image.convert("RGB")
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=82)
            return Response(buffer.getvalue(), mimetype="image/jpeg", headers={"Cache-Control":"private, max-age=300"})
        except (OSError, ValueError):
            return jsonify(error="预览读取失败，请检查文件和磁盘连接", kind="decode"), 422
        finally:
            image.close()


@app.route("/api/image_original")
def api_image_original():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        abort(400)
    raw = request.args.get("path", "")
    if not raw:
        abort(400)
    p = _validate_path_under_folder(raw)
    if p is None:
        abort(404)
    # 浏览器/WKWebView 能直接原生渲染的格式才直接回源；其余（RAW、HIF/HEIC/HEIF、
    # TIFF、BMP 等）统一在服务端转成 JPEG，否则灯箱"查看原图"对 RAW/HIF 会显示"无法读取"。
    BROWSER_NATIVE = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
    if p.suffix.lower() not in BROWSER_NATIVE:
        img = _safe_open_image(p)
        if img is None:
            abort(500)
        try:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "P", "LA"):
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=95)
            return Response(buf.getvalue(), mimetype="image/jpeg",
                            headers={"Cache-Control": "max-age=86400"})
        finally:
            try:
                img.close()
            except Exception:
                pass
    try:
        st = p.stat()
        etag = _thumb_cache_key(p.name, st.st_mtime, st.st_size, 0)
        return send_file(p, max_age=86400, etag=etag, last_modified=st.st_mtime,
                         conditional=True)
    except Exception:
        abort(500)


# ---------------- 其它接口 ----------------

@app.route("/api/winners")
def api_winners():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    return jsonify({"winners": _result_winners(SESSION) if SESSION else []})


def _result_winners(state, *, applied_only=False):
    out = []
    for i, group in enumerate(state.groups):
        owner = _group_owner(state, group)
        applied = group.applied
        winners_in_group = ([group.winner] if group.winner else []) + list(group.extra_winners)
        if owner.tycoon_ai and owner.selection_config.get("archive_layout") == "levels_0123":
            from pic_selecter.rating_decisions_v2 import archive_level, progress
            winners_in_group = list(dict.fromkeys([p for p in group.images if (archive_level(group, p) or 0) > 0]
                                                   + list(group.manual_restored)))
            applied = progress(owner, group)["complete"]
        applied = applied or (owner.dry_run and group.finished)
        if applied_only and not applied:
            continue
        archived = {
            entry["src"]: entry["dst"] for entry in group.move_log
            if entry.get("kind") in {"winner", "score", "restored"}
            and entry.get("src") and entry.get("dst") and not entry.get("undo_status")
        }
        original_by_target = {target: source for source, target in archived.items()}
        for path in dict.fromkeys(winners_in_group):
            original = original_by_target.get(path, path)
            actual = archived.get(original, original)
            if (owner.mode in {"copy", "move"} and not owner.tycoon_ai
                    and actual == original and not Path(actual).is_file()):
                candidate = _archive_fallback_file(owner, owner.folder, original, winners_dir(owner.folder, owner))
                if candidate.is_file():
                    actual = str(candidate)
            out.append({
                "path": actual,
                "name": Path(original).name,
                "group_index": i,
                "group_id": group.id,
                "group_size": len(group.images),
                "applied": applied,
                "datetime": (state.meta.get(original) or state.meta.get(actual) or {}).get("datetime"),
            })
    return out


def _actual_auto_rejected_path(group: GroupState, original: str, folder: str) -> str:
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if Path(original).exists():
        return original
    for entry in group.move_log:
        if entry.get("src") == original and Path(entry.get("dst", "")).exists():
            return entry.get("dst", "")
    candidate = _archive_fallback_file(_group_owner(SESSION, group), folder, original, losers_dir(folder, _group_owner(SESSION, group)))
    if candidate.is_file():
        return str(candidate)
    return original


def _find_auto_rejected(group_id: str, raw_path: str) -> tuple[int, Optional[GroupState], Optional[str]]:
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return -1, None, None
    for idx, group in enumerate(SESSION.groups):
        if group.id != group_id:
            continue
        for original in group.auto_rejected:
            actual = _actual_auto_rejected_path(group, original, SESSION.folder)
            if raw_path in (original, actual):
                return idx, group, original
    return -1, None, None


def _find_prescreen_rejected(raw_path: str) -> Optional[str]:
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return None
    for original in SESSION.prescreen_rejected:
        if raw_path == original:
            return original
        candidate = _archive_fallback_file(SESSION, SESSION.folder, original, losers_dir(SESSION.folder, SESSION))
        if raw_path == str(candidate):
            return original
    return None


@app.route("/api/auto_rejected")
def api_auto_rejected():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"items": []})
    items = []
    if SESSION.prescreen_rejected:
        for original in SESSION.prescreen_rejected:
            candidate = _archive_fallback_file(SESSION, SESSION.folder, original, losers_dir(SESSION.folder, SESSION))
            actual = str(candidate) if candidate.is_file() else original
            items.append({
                "path": actual,
                "original_path": original,
                "name": Path(original).name,
                "group_index": -1,
                "group_id": "__prescreen__",
                "group_size": 1,
                "reason": SESSION.prescreen_reject_reasons.get(original, "智能初筛"),
                "restored": original in SESSION.prescreen_restored,
                "datetime": (SESSION.meta.get(original) or {}).get("datetime"),
            })
        return jsonify({"items": items})
    for i, group in enumerate(SESSION.groups):
        for original in group.auto_rejected:
            actual = _actual_auto_rejected_path(group, original, SESSION.folder)
            items.append({
                "path": actual,
                "original_path": original,
                "name": Path(original).name,
                "group_index": i,
                "group_id": group.id,
                "group_size": len(group.images),
                "reason": group.auto_reject_reasons.get(original, "智能初筛"),
                "restored": original in group.manual_restored,
                "datetime": (SESSION.meta.get(original) or {}).get("datetime"),
            })
    return jsonify({"items": items})


@file_checks.for_state
def _restore_rejected_to_selected_root(owner, group, original):
    """Persist one paired restore destination; retry its recorded sources after partial moves."""
    _validate_session_archive(owner)
    win_d = _archive_target_dir(owner.folder, original, winners_dir(owner.folder, owner))
    entry = next((e for e in group.move_log if e.get("kind") == "restored" and e.get("src") == original), None)
    if entry is None:
        main = next((e for e in reversed(group.move_log) if e.get("kind") == "loser" and e.get("src") == original), {})
        companions = list(main.get("archive_companions", []))
        companions.extend(owner.companions.get(original, []))
        # Move mode keys now point at archived primaries; receipts retain the original pair identity.
        paired = [e for e in group.move_log if e.get("kind") == "loser_companion" and
                  Path(e.get("src", "")) == Path(original).with_name(Path(original).stem + companion_suffix(e.get("src", "")))]
        companions.extend(e["src"] for e in paired)
        for path in [original, *companions]:
            sidecar = sidecar_path(path)
            if sidecar.is_file():
                companions.append(str(sidecar))
        companions = list(dict.fromkeys(companions))
        sources = []
        for path in [original, *companions]:
            receipt = main if path == original else next((e for e in reversed(paired) if e["src"] == path), {})
            actual = receipt.get("dst")
            if not actual:
                fallback = _archive_fallback_file(owner, owner.folder, path, losers_dir(owner.folder, owner))
                actual = str(fallback) if fallback.is_file() else path
            sources.append(dict(src=path, actual=actual, mode="move" if actual != path else owner.mode))
        target = _unique_target(win_d, Path(original).name, companions)
        entry = dict(src=original, dst=str(target), kind="restored", restore_sources=sources)
        group.move_log.append(entry)
        save_state(owner)
    target = Path(entry["dst"])
    if target.parent != win_d or not target.resolve().is_relative_to(Path(owner.archive_root)):
        raise ValueError("捞回记录目标与任务保存目录不一致，请保留任务记录")
    failures = []
    for index, source in enumerate(entry["restore_sources"]):
        dest = target if index == 0 else target.with_name(target.stem + companion_suffix(source["src"]))
        ok, error = _do_transfer(source["actual"], dest, source["mode"])
        if not ok:
            failures.append({"path": source["src"], "reason": error})
            if index == 0:
                break
        elif index:
            _record_companion_log(group, [(source["src"], str(dest))], "restored_companion")
    save_state(owner)
    if failures:
        raise ValueError("；".join(f["reason"] for f in failures))
    restored_sources = {item["src"] for item in entry["restore_sources"]}
    group.move_log = [e for e in group.move_log if not (e.get("src") in restored_sources and e.get("kind") in {"loser", "loser_companion"})]
    if owner.mode == "move":
        for path in {original, entry["restore_sources"][0]["actual"]}:
            owner.companions.pop(path, None)
            if path in owner.meta:
                owner.meta[str(target)] = owner.meta.pop(path)
        owner.companions[str(target)] = [str(target.with_name(target.stem + companion_suffix(item["src"]))) for item in entry["restore_sources"][1:]]
    return str(target) if owner.mode == "move" else original


@app.route("/api/restore_rejected", methods=["POST"])
def api_restore_rejected():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    data = request.get_json(force=True) or {}
    gid = data.get("group_id") or ""
    raw_path = data.get("path") or data.get("original_path") or ""
    if not gid or not raw_path:
        return jsonify({"error": "缺少 group_id 或 path"}), 400

    with _state_lock():
        original_pre = _find_prescreen_rejected(raw_path)
        if gid == "__prescreen__" and original_pre:
            if original_pre not in SESSION.prescreen_restored:
                SESSION.prescreen_restored.append(original_pre)
                save_state(SESSION)
            return jsonify({"ok": True, "restored": True})

        _, group, original = _find_auto_rejected(gid, raw_path)
        if group is None or original is None:
            return jsonify({"error": "找不到这张粗筛照片"}), 404
        if original in group.manual_restored:
            return jsonify({"ok": True, "restored": True})

        actual = _actual_auto_rejected_path(group, original, SESSION.folder)
        owner = _group_owner(SESSION, group)
        winner_path = original
        failed: Optional[str] = None
        companions = list(SESSION.companions.get(original, []))

        def _companion_actual(comp_orig: str) -> Optional[str]:
            """同 _actual_auto_rejected_path，但针对 companion 文件。"""
            if Path(comp_orig).exists():
                return comp_orig
            for entry in group.move_log:
                if entry.get("kind") == "loser_companion" and entry.get("src") == comp_orig:
                    dst = entry.get("dst", "")
                    if Path(dst).exists():
                        return dst
            candidate = losers_dir(owner.folder, owner) / Path(comp_orig).name
            if candidate.exists():
                return str(candidate)
            return None

        if not owner.dry_run and owner.archive_layout in {"selected_root_v1", "task_root_v2"}:
            try:
                winner_path = _restore_rejected_to_selected_root(owner, group, original)
            except (OSError, ValueError, RuntimeError) as exc:
                return jsonify(error=str(exc)), 500
            if owner is not SESSION:
                SESSION.companions = {p: cs for child in SESSION._part_sessions.values() for p, cs in child.companions.items()}
                SESSION.meta.update(owner.meta)
        elif not SESSION.dry_run:
            win_d = winners_dir(owner.folder, owner)
            win_d.mkdir(exist_ok=True)
            source = Path(actual)
            if not source.exists():
                failed = "文件不存在，无法捞回"
            else:
                target = _unique_target(win_d, Path(original).name)
                try:
                    if SESSION.mode == "move":
                        shutil.move(str(source), str(target))
                        winner_path = str(target)
                    else:
                        shutil.copy2(str(source), target)
                        winner_path = original
                        for entry in group.move_log:
                            if entry.get("src") == original and entry.get("kind") == "loser":
                                loser_copy = Path(entry.get("dst", ""))
                                if loser_copy.exists():
                                    try:
                                        loser_copy.unlink()
                                    except OSError:
                                        pass
                    group.move_log.append({"src": original, "dst": str(target), "kind": "restored"})
                except OSError as e:
                    failed = str(e)

                # ---- 把 companions 也救回 winners/，保持配对 ----
                # 用 winner 的最终 stem 统一命名，跟 _transfer_main_with_companions 的逻辑对称。
                if not failed:
                    final_stem = Path(target).stem
                    restored_pairs: list[tuple[str, str]] = []
                    for comp_orig in companions:
                        comp_now = _companion_actual(comp_orig)
                        if comp_now is None:
                            continue  # 找不到就放过，不阻塞主流程
                        comp_target = _unique_target(
                            win_d, final_stem + companion_suffix(comp_orig)
                        )
                        try:
                            if SESSION.mode == "move":
                                shutil.move(comp_now, str(comp_target))
                            else:
                                shutil.copy2(comp_orig, str(comp_target))
                                # 删 losers/ 里的 companion 副本（如果有）
                                for entry in group.move_log:
                                    if (entry.get("kind") == "loser_companion"
                                            and entry.get("src") == comp_orig):
                                        lc = Path(entry.get("dst", ""))
                                        if lc.exists():
                                            try:
                                                lc.unlink()
                                            except OSError:
                                                pass
                            restored_pairs.append((comp_orig, str(comp_target)))
                            group.move_log.append({
                                "src": comp_orig, "dst": str(comp_target),
                                "kind": "restored_companion",
                            })
                        except OSError as e:
                            logger.warning(f"捞回 companion {comp_orig} 失败: {e}")

                    # move 模式下 primary 路径变了，同步更新 session.companions 的 key
                    if SESSION.mode == "move" and restored_pairs:
                        if original in SESSION.companions:
                            SESSION.companions.pop(original)
                        SESSION.companions[winner_path] = [dst for _, dst in restored_pairs]
        if failed:
            return jsonify({"error": failed}), 500

        group.manual_restored.append(original)
        if winner_path not in group.extra_winners:
            group.extra_winners.append(winner_path)
        group.losers = [
            p for p in group.losers
            if p not in {original, actual, winner_path}
        ]
        if SESSION.mode == "move" and actual in SESSION.meta:
            SESSION.meta[winner_path] = SESSION.meta.pop(actual)
        save_state(SESSION)
    return jsonify({"ok": True, "restored": True})


def _run_grouping_async(accepted_infos, old_session_snapshot):
    """后台线程：运行分组 → 逐个推送到 _GROUPING → 构建 session。

    所有 session 数据从 old_session_snapshot 读取，不依赖全局 SESSION
    （分组期间用户可能已启动新任务，SESSION 可能被置 None 或替换）。
    """
    global SESSION
    state = _task_view("SESSION", SESSION)
    snap = old_session_snapshot
    jid = snap.get("job_id", "")
    _bind_thread_job(JOBS.get(jid))
    grouping = _grouping_state(jid)
    try:
        if getattr(JOBS.get(jid), "project_id", ""):
            while True:
                with PART_QUEUE.lock:
                    if PART_QUEUE.heavy is None:
                        PART_QUEUE.heavy = jid
                        break
                time.sleep(.2)
        raw_groups = group_infos(
            accepted_infos,
            threshold_near=snap["threshold_near"],
            threshold_far=snap["threshold_far"],
            near_seconds=snap["near_seconds"],
            engine=snap["engine"],
            **({"strictness":snap["selection_config"]["strictness"], "selection_config": snap["selection_config"]} if snap.get("pipeline_version") else {}),
        )

        with _state_lock():
            new_session = build_session_from_groups(
                snap["folder"],
                snap["dry_run"],
                snap["mode"],
                raw_groups,
                accepted_infos,
                snap["threshold_near"],
                snap["threshold_far"],
                snap["near_seconds"],
                prescreen_enabled=False,
                prescreen_strength=snap["prescreen_strength"],
                engine=snap["engine"],
                file_types=snap.get("file_types"),
                prefer_preview=snap.get("prefer_preview", False),
                job_id=snap.get("job_id", ""), archive_source=snap,
            )
            new_session.prescreen_enabled = snap["prescreen_enabled"]
            new_session.llm_model = snap.get("llm_model")
            new_session.pipeline_version = snap.get("pipeline_version", "")
            new_session.selection_config = copy.deepcopy(snap.get("selection_config", {}))
            if snap.get("pipeline_version"):
                _local_recommendations(new_session,raw_groups,snap["selection_config"])
            new_session.prescreen_strength = snap["prescreen_strength"]
            new_session.prescreen_rejected = list(snap["prescreen_rejected"])
            new_session.prescreen_reject_reasons = dict(snap["prescreen_reject_reasons"])
            new_session.prescreen_restored = list(snap["prescreen_restored"])
            new_session.meta.update(snap["meta"])
            INFOS_BY_JOB[jid] = accepted_infos

            restored = set(snap["prescreen_restored"])
            for path in snap["prescreen_rejected"]:
                if path in restored:
                    continue
                g = GroupState(images=[path])
                g.losers = [path]
                g.finished = True
                g.auto_selected = True
                g.auto_rejected = [path]
                g.auto_reject_reasons[path] = snap["prescreen_reject_reasons"].get(path, "智能初筛")
                new_session.groups.append(g)

            new_session.prescreen_reviewed = True
            archive_results = apply_pending_groups(new_session)
            save_state(new_session)
            _jid = old_session_snapshot.get("job_id") or ""
            if _jid and _jid in SESSIONS:
                SESSIONS[_jid] = new_session
            with _SWITCH_LOCK:
                if not _jid or ACTIVE_JOB == _jid:
                    SESSION = new_session
            failures = [failure for result in archive_results for failure in result.get("failed", [])]
            pending = [group for group in new_session.groups if group.finished and not group.applied]
            if not new_session.dry_run and (failures or pending):
                reason = (failures[0].get("reason") or failures[0].get("error")) if failures else "仍有照片未成功归档"
                raise ValueError(f"归档未完成：{reason}；原任务及记录已保留，请检查目标目录后重试")

        multi_groups = [g for g in new_session.groups if len(g.images) > 1]
        multi_groups.sort(key=lambda g: _group_earliest_dt(g) or "9999")
        for g in multi_groups[:24]:
            best = _group_best_path(g)
            ordered = list(g.images)
            if best and best in ordered:
                ordered.remove(best)
                ordered.insert(0, best)
            grouping["groups"].append({
                "id": g.id,
                "size": len(g.images),
                "samples": ordered[:4],
                "best_path": best,
            })
            time.sleep(0.05)

        grouping["total"] = len(new_session.groups)
        grouping["multi"] = len(multi_groups)
        grouping["status"] = "done"
    except Exception as e:
        logger.error(f"异步分组失败: {e}", exc_info=True)
        grouping["error"] = str(e)
        grouping["status"] = "error"
    finally:
        PART_QUEUE.local_finished(jid)
        _bind_thread_job(None)


@app.route("/api/confirm_prescreen", methods=["POST"])
def api_confirm_prescreen():
    global SESSION
    state = _task_view("SESSION", SESSION)
    if state is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    with _state_lock():
        if state.groups:
            state.prescreen_reviewed = True
            results = apply_pending_groups(state) if not state.tycoon_ai else []
            save_state(state)
            failures = [failure for result in results for failure in result.get("failed", [])]
            pending = [i for i, group in enumerate(state.groups) if group.finished and not group.applied]
            if not state.dry_run and not state.tycoon_ai and (failures or pending):
                return jsonify(error="归档未完成，任务记录已保留，请检查原目标目录后重试",
                               code="ARCHIVE_INCOMPLETE", done=False, pending_groups=pending), 409
            grouping = _grouping_state(state.job_id)
            if grouping["status"] == "error":
                grouping.update(status="done", error=None)
            return jsonify({"ok": True, "async": False})

        infos = _infos_from_memory_or_cache(state.folder)
        if not infos:
            return jsonify({"error": "缓存丢失，请重新开始"}), 400
        restored = set(state.prescreen_restored)
        rejected = set(state.prescreen_rejected)
        accepted_infos = [
            info for info in infos
            if info.path not in rejected or info.path in restored
        ]
        all_paths = [info.path for info in accepted_infos]

        grouping = _grouping_state(state.job_id)
        if grouping["status"] == "running":
            return jsonify(error="本部分正在分组，请稍候"), 409
        grouping.update(status="running", groups=[], all_paths=all_paths, total=0, multi=0, error=None)

        snapshot = {
            "job_id": state.job_id,
            "archive_parent": state.archive_parent,
            "archive_owner": state.archive_owner,
            "archive_root": state.archive_root,
            "archive_layout": state.archive_layout,
            "threshold_near": state.threshold_near,
            "threshold_far": state.threshold_far,
            "near_seconds": state.near_seconds,
            "engine": state.engine,
            "pipeline_version": state.pipeline_version,
            "selection_config": copy.deepcopy(state.selection_config),
            "file_types": list(state.file_types),
            "prefer_preview": state.prefer_preview,
            "llm_model": state.llm_model,
            "folder": state.folder,
            "dry_run": state.dry_run,
            "mode": state.mode,
            "prescreen_enabled": state.prescreen_enabled,
            "prescreen_strength": state.prescreen_strength,
            "prescreen_rejected": list(state.prescreen_rejected),
            "prescreen_reject_reasons": dict(state.prescreen_reject_reasons),
            "prescreen_restored": list(state.prescreen_restored),
            "meta": dict(state.meta),
        }

    t = threading.Thread(
        target=_run_grouping_async,
        args=(accepted_infos, snapshot),
        daemon=True,
    )
    t.start()
    return jsonify({"ok": True, "async": True, "all_paths": all_paths})


@app.route("/api/grouping_progress")
def api_grouping_progress():
    since = int(request.args.get("since", 0))
    grouping = _grouping_state(request.args.get("job_id") or ACTIVE_JOB)
    return jsonify({
        "status": grouping["status"],
        "groups": grouping["groups"][since:],
        "total": grouping["total"],
        "multi": grouping["multi"],
        "error": grouping["error"],
    })


@app.route("/api/skipped")
def api_skipped():
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"skipped": []})
    p = skipped_log_path(SESSION.folder)
    if not p.exists():
        return jsonify({"skipped": []})
    out = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                out.append({"ts": int(parts[0]), "path": parts[1], "reason": parts[2]})
    except Exception as e:
        logger.warning(f"读 skipped.log 失败: {e}")
    return jsonify({"skipped": out[-200:]})


@app.route("/api/regroup", methods=["POST"])
def api_regroup():
    """用新阈值重新分组（不重哈希）。仅在 SESSION 已存在且 LAST_INFOS 可用时有效。"""
    LAST_INFOS = _task_view("LAST_INFOS", globals()["LAST_INFOS"])
    global SESSION
    state = _task_view("SESSION", SESSION)
    data = request.get_json(force=True)
    threshold_near = int(data.get("threshold_near", THRESHOLD_NEAR))
    threshold_far = int(data.get("threshold_far", THRESHOLD_FAR))
    near_seconds = int(data.get("near_seconds", NEAR_SECONDS))

    if state is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    if any(g.applied for g in state.groups):
        return jsonify({"error": "已经开始处理，无法重新分组"}), 400

    infos = _task_view("LAST_INFOS", LAST_INFOS)
    if not infos:
        # 缓存已禁用——内存里没有就让用户重跑
        return jsonify({"error": "内存中无图片数据，请重新分组（/api/start）"}), 400
    if state.prescreen_rejected:
        rejected = set(state.prescreen_rejected)
        restored = set(state.prescreen_restored)
        infos = [
            info for info in infos
            if info.path not in rejected or info.path in restored
        ]

    if state.pipeline_version and state.tycoon_ai:
        return jsonify({"error":"深度任务的分组与已保存评分绑定；请用所选照片进入擂台，或新建任务修改参数"}),409
    raw_groups = group_infos(infos, threshold_near=threshold_near,
                             threshold_far=threshold_far, near_seconds=near_seconds,
                             engine=state.engine,
                             **({"strictness":state.selection_config["strictness"], "selection_config": state.selection_config} if state.pipeline_version else {}))
    new_session = build_session_from_groups(
        state.folder, state.dry_run, state.mode, raw_groups, infos,
        threshold_near, threshold_far, near_seconds,
        prescreen_enabled=False,
        prescreen_strength=state.prescreen_strength,
        engine=state.engine,
        job_id=state.job_id or ACTIVE_JOB or "", archive_source=state,
    )
    new_session.prescreen_enabled = state.prescreen_enabled
    new_session.pipeline_version = state.pipeline_version
    new_session.selection_config = copy.deepcopy(state.selection_config)
    if state.pipeline_version:
        _local_recommendations(new_session,raw_groups,state.selection_config)
    new_session.prescreen_strength = state.prescreen_strength
    new_session.prescreen_reviewed = state.prescreen_reviewed
    new_session.prescreen_rejected = list(state.prescreen_rejected)
    new_session.prescreen_reject_reasons = dict(state.prescreen_reject_reasons)
    new_session.prescreen_restored = list(state.prescreen_restored)
    with _state_lock():
        _jid = new_session.job_id or ACTIVE_JOB or ""
        with _SWITCH_LOCK:
            if not _jid or ACTIVE_JOB == _jid:
                SESSION = new_session
        if has_request_context() and hasattr(g, "task_view"):
            g.task_view["SESSION"] = new_session
            state = new_session
        if _jid and _jid in SESSIONS:
            SESSIONS[_jid] = new_session
    return jsonify({
        "ok": True,
        "total_groups": len(state.groups),
        "multi_groups": sum(1 for g in state.groups if len(g.images) > 1),
        "max_group_size": max((len(g.images) for g in state.groups), default=0),
    })


@app.route("/api/preview_groups")
def api_preview_groups():
    """Return all photos in session order for the visual group preview."""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if request.args.get("full") == "1":
        groups, singles = [], []
        if SESSION is not None:
            for number, group in sorted(enumerate(SESSION.groups, 1), key=lambda item: item[1].arena_number or item[0]):
                if len(group.images) > 1:
                    groups.append({"number": group.arena_number or number, "paths": list(group.images)})
                else:
                    singles.extend(group.images)
        return jsonify(groups=groups, singles=singles)
    if SESSION is None:
        return jsonify({"groups": []})
    multi_groups = [g for g in SESSION.groups if len(g.images) > 1]
    # 按拍摄时间排序而不是按大小——这样章节布局才有时间线感
    multi_groups.sort(key=lambda g: _group_earliest_dt(g) or "9999")
    multi_groups = multi_groups[:24]
    out = []
    for g in multi_groups:
        best = _group_best_path(g)
        # samples：把 best 放第一，其它跟在后面
        ordered = list(g.images)
        if best and best in ordered:
            ordered.remove(best)
            ordered.insert(0, best)
        # 估算拍摄间隔：用 EXIF datetime 极值（如有）
        dts = sorted([(SESSION.meta.get(p) or {}).get("datetime")
                      for p in g.images if (SESSION.meta.get(p) or {}).get("datetime")])
        span_seconds = None
        if len(dts) >= 2:
            try:
                from datetime import datetime as _dt
                span_seconds = (
                    _dt.fromisoformat(dts[-1]) - _dt.fromisoformat(dts[0])
                ).total_seconds()
            except (ValueError, TypeError):
                span_seconds = None
        out.append({
            "id": g.id,
            "size": len(g.images),
            "samples": ordered[:4],
            "best_path": best,
            "earliest_dt": _group_earliest_dt(g),
            "span_seconds": span_seconds,
        })
    return jsonify({
        "groups": out,
        "total": len(SESSION.groups),
        "multi": sum(1 for g in SESSION.groups if len(g.images) > 1),
    })


@app.route("/api/capabilities")
def api_capabilities():
    """前端用：探测当前后端可用的初筛能力。"""
    try:
        from pic_selecter.quality import has_face_support
        face = bool(has_face_support())
    except Exception:
        face = False
    return jsonify({"face_aware": face})


@app.route("/api/browse_folder", methods=["POST"])
def api_browse_folder():
    """调起系统原生选文件夹对话框（macOS: osascript / Win: tkinter / Linux: zenity）。"""
    try:
        if sys.platform == "darwin":
            script = (
                'tell application "System Events" to activate\n'
                'set chosen to POSIX path of (choose folder with prompt "选择要处理的照片文件夹")\n'
                'return chosen'
            )
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=120,
            )
            if proc.returncode != 0:
                # 用户取消时 osascript 返回非 0 + stderr 含 "User canceled"
                if "User canceled" in (proc.stderr or "") or "User cancelled" in (proc.stderr or ""):
                    return jsonify({"ok": True, "cancelled": True})
                return jsonify({"error": (proc.stderr or "选择失败").strip()}), 500
            chosen = (proc.stdout or "").strip().rstrip("/")
            return jsonify({"ok": True, "folder": chosen})
        elif sys.platform == "win32":
            # Windows: 通过 tkinter
            try:
                import tkinter
                from tkinter import filedialog
            except Exception:
                return jsonify({"error": "系统未安装 tkinter，无法调起选择框"}), 500
            root = tkinter.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            chosen = filedialog.askdirectory(title="选择要处理的照片文件夹")
            root.destroy()
            if not chosen:
                return jsonify({"ok": True, "cancelled": True})
            return jsonify({"ok": True, "folder": chosen})
        else:
            # Linux: 尝试 zenity
            try:
                proc = subprocess.run(
                    ["zenity", "--file-selection", "--directory", "--title=选择照片文件夹"],
                    capture_output=True, text=True, timeout=120,
                )
            except FileNotFoundError:
                return jsonify({"error": "未找到 zenity，请安装：sudo apt install zenity"}), 500
            if proc.returncode != 0:
                return jsonify({"ok": True, "cancelled": True})
            chosen = (proc.stdout or "").strip()
            return jsonify({"ok": True, "folder": chosen})
    except subprocess.TimeoutExpired:
        return jsonify({"error": "选择超时"}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/peek_folder", methods=["POST"])
def api_peek_folder():
    """轻量扫描：仅统计文件数 / 体积 / 时间跨度，不读图像内容。

    专为着陆页"路径选好的瞬间"显示快照设计——必须毫秒级返回。
    """
    data = request.get_json(force=True) or {}
    folder = (data.get("folder") or "").strip()
    if not folder:
        return jsonify({"error": "缺少 folder"}), 400
    p = Path(folder)
    count = 0
    subfolder_count = 0
    total_size = 0
    earliest: Optional[float] = None
    latest: Optional[float] = None
    hour_hist = [0] * 24
    samples_landscape: list[str] = []
    samples_portrait: list[str] = []
    raw_samples: list[str] = []
    preview_candidates: list[str] = []
    type_count = {"jpg": 0, "hif": 0, "raw": 0, "other": 0}
    recursive = bool(data.get("recursive", True))
    # 跟任务清单使用相同的格式范围。文件名模式只合并合法的 RAW／成片配对。
    allowed = grouper.allowed_exts_for(data.get("file_types"))
    check_mode = data.get("file_check_mode", "filename")
    stem_groups: dict[tuple[str, str], list[Path]] = {}
    try:
        if not p.is_dir():
            return jsonify({"ok": False, "error": "找不到文件夹", "code": "folder_not_found"})
        exclusions = archive_paths.excluded_roots(p)
        def scan_error(error):
            if Path(error.filename) == p:
                raise error
        for root, dirs, names in os.walk(p, onerror=scan_error):
            rel = Path(root).relative_to(p)
            if any(Path(root).resolve().is_relative_to(ex) for ex in exclusions):
                dirs[:] = []
                continue
            archive_paths.prune(dirs, root, exclusions)
            subfolder_count += len(dirs)
            if not recursive:
                dirs[:] = []
            if not recursive and rel.parts:
                continue
            for n in names:
                entry = Path(root) / n
                if not entry.is_file() or n.startswith("."):
                    continue
                suffix = Path(n).suffix.lower()
                if suffix not in allowed:
                    continue
                count += 1
                if suffix in grouper.JPG_EXTS:
                    type_count["jpg"] += 1
                elif suffix in grouper.HIF_EXTS:
                    type_count["hif"] += 1
                elif suffix in grouper.RAW_EXTS:
                    type_count["raw"] += 1
                else:
                    type_count["other"] += 1
                key = (str(Path(root)), Path(n).stem.lower())
                stem_groups.setdefault(key, []).append(entry)
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                total_size += st.st_size
                if len(preview_candidates) < 12 and entry.resolve().is_relative_to(p.resolve()):
                    preview_candidates.append(str(entry.resolve()))
                mt = st.st_mtime
                if earliest is None or mt < earliest:
                    earliest = mt
                if latest is None or mt > latest:
                    latest = mt
                hour_hist[time.localtime(mt).tm_hour] += 1
                if suffix in grouper.RAW_EXTS:
                    if len(raw_samples) < 3:
                        raw_samples.append(str(entry))
                elif count <= 1 or count == 50 or count == 200:
                    samples_landscape.append(str(entry))
    except PermissionError as e:
        return jsonify({"ok": False, "error": str(e), "code": "permission_denied"})
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)})

    if count == 0:
        return jsonify({"ok": True, "count": 0})

    primary_estimate = sum(1 if len(paths) > 1
                           and any(path.suffix.lower() in grouper.RAW_EXTS for path in paths)
                           and (check_mode != "filename" or file_checks.filename_pair(paths))
                           else len(paths) for paths in stem_groups.values())

    def _half_day_label() -> str:
        # 按小时分布找拍摄活跃时段
        morning = sum(hour_hist[6:11])
        noon = sum(hour_hist[11:14])
        afternoon = sum(hour_hist[14:17])
        evening = sum(hour_hist[17:20])
        night = sum(hour_hist[20:24]) + sum(hour_hist[0:6])
        parts = [("上午", morning), ("中午", noon), ("下午", afternoon),
                 ("傍晚", evening), ("夜间", night)]
        parts.sort(key=lambda x: -x[1])
        # 取占比 >= 30% 的前两段
        top = [p for p in parts if p[1] >= count * 0.3]
        if not top:
            top = parts[:1]
        return " · ".join(p[0] for p in top[:2])

    def _fmt_date(ts: Optional[float]) -> str:
        if ts is None:
            return ""
        t = time.localtime(ts)
        return f"{t.tm_year} 年 {t.tm_mon} 月 {t.tm_mday} 日"

    def _fmt_size(n: int) -> str:
        if n < 1024 * 1024:
            return f"{n / 1024:.0f} KB"
        if n < 1024 * 1024 * 1024:
            return f"{n / 1024 / 1024:.0f} MB"
        return f"{n / 1024 / 1024 / 1024:.2f} GB"

    span_days = 1
    if earliest and latest and latest > earliest:
        span_days = max(1, int((latest - earliest) / 86400) + 1)

    has_prior = (p / "winners").is_dir() or (p / "losers").is_dir() or state_path(folder).exists()

    return jsonify({
        "ok": True,
        "count": count,
        "subfolder_count": subfolder_count,
        "size_text": _fmt_size(total_size),
        "earliest": _fmt_date(earliest),
        "latest": _fmt_date(latest) if (latest and (latest - (earliest or 0)) > 86400) else "",
        "span_days": span_days,
        "active_period": _half_day_label(),
        "samples": (samples_landscape or raw_samples)[:3],
        "sample_previews": [{"name": Path(path).name, "url": "/api/folder_preview?token=" +
                            _FOLDER_PREVIEW_SIGNER.dumps({"folder":str(p.resolve()), "path":path})}
                           for path in preview_candidates],
        "has_prior": has_prior,
        "type_count": type_count,
        "primary_estimate": primary_estimate,
    })


@app.post("/api/home_estimates")
def api_home_estimates():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or type(data.get("count")) is not int or not 0 < data["count"] <= 10_000_000:
        return jsonify(estimates={})
    file_types = data.get("file_types")
    if not isinstance(file_types, list):
        return jsonify(estimates={})
    identities = set()
    try:
        from pic_selecter import provider_pool, llm_judge
        if provider_pool.path().is_file():
            configs = provider_pool.configs()
        elif isinstance(data.get("model"), str) and data["model"]:
            config = llm_judge.active_config()
            configs = [{**config, "model": data["model"]}] if config.get("api_key") else []
        else:
            configs = []
        keys = ("connection_id", "revision", "model", "provider", "base_url")
        identities = {tuple(config.get(k) for k in keys) for config in configs}
    except (OSError, ValueError):
        logger.debug("首页无法读取 API 配置，暂不估算深度模式")
    estimates = task_statistics.home_estimates(tuple(JOBS.values()), data["count"],
        file_types=grouper.normalize_file_types(file_types), check_mode=data.get("file_check_mode"),
        profile=data.get("profile"), score_side=data.get("score_side"), experiment=data.get("experiment"),
        api_identities=identities)
    return jsonify(estimates=estimates or {})


def _archive_photo_progress(session):
    """归档受阻页按张计数（基础/专家模式的复制、移动）。

    目标 = 已完成组的首选、额外胜出与落选照片（apply_group 实际归档的集合）；
    已到位 = move_log 里对应主文件的 winner/loser 记录且未被撤销。配对 RAW、XMP 随主文件一起，不另计。
    """
    if session.mode not in {"copy", "move"} or session.dry_run or session.tycoon_ai:
        return None
    targets = []
    for group in session.groups:
        if not group.finished:
            continue
        for path in ([group.winner] if group.winner else []) + list(group.extra_winners) + list(group.losers):
            if path not in targets:
                targets.append(path)
    moved = [entry for group in session.groups for entry in group.move_log
             if entry.get("kind") in {"winner", "loser"} and entry.get("undo_status") != "restored"]
    done = sum(1 for path in targets if any(path in {entry.get("src"), entry.get("dst")} for entry in moved))
    return {"total": len(targets), "done": done}


def _archive_target_state(session):
    """归档目标目录现在是否可写：writable / not_writable / missing（如外接盘已断开）。不创建目录。"""
    if session.mode not in {"copy", "move"} or session.dry_run:
        return None
    root = getattr(session, "archive_root", "") or ""
    try:
        path = Path(root) if root else _result_directory(session)
        if path.is_dir():
            return "writable" if os.access(path, os.W_OK | os.X_OK) else "not_writable"
        parent = next((item for item in path.parents if item.exists()), None)
        if parent is None or (len(path.parts) >= 3 and path.parts[:2] == ("/", "Volumes") and not Path(*path.parts[:3]).exists()):
            return "missing"
        return "writable" if os.access(parent, os.W_OK | os.X_OK) else "not_writable"
    except OSError:
        return "not_writable"


def _result_directory(state):
    if state.dry_run or state.mode == "rate":
        return Path(state.folder)
    if state.tycoon_ai:
        return _score_archive_base(state)
    return _archive_base(state)


@app.route("/api/open_folder", methods=["POST"])
def api_open_folder():
    """跨平台打开 folder 或 _pic_selecter 子目录。"""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    data = request.get_json(silent=True) or {}
    sub = data.get("sub")
    if sub == "result":
        target = _result_directory(SESSION)
        if not target.is_dir():
            return jsonify(error="结果目录暂不可用，请检查磁盘连接。"), 409
    else:
        target = pic_dir(SESSION.folder) if sub == "log" else Path(SESSION.folder)
    target = Path(target)
    if sub != "result" and not target.exists():
        try:
            target.mkdir(parents=True, exist_ok=True)
        except Exception:
            return jsonify({"error": "目录不存在"}), 400
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        elif sys.platform == "win32":
            os.startfile(str(target))  # type: ignore
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ============================================================
# 水印导出：给选出的 winners 加相机水印
# ============================================================

@dataclass
class WatermarkJobState:
    """水印批处理任务的进度。和主 JOB 分开，避免主任务的字段污染。"""
    task_id: str = ""
    status: str = "idle"        # idle | running | done | error | cancelled
    done: int = 0
    total: int = 0
    current: str = ""           # 正在处理的文件名
    out_dir: str = ""           # 输出目录
    ok: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    error: Optional[str] = None
    started_at: float = 0.0
    finished_at: float = 0.0
    cancel_requested: bool = False


WATERMARK_JOB: Optional[WatermarkJobState] = None
_WATERMARK_LOCK = threading.Lock()


def _visible_watermark_job():
    job = WATERMARK_JOB
    return job if job is not None and job.task_id == (getattr(g, "task_id", ACTIVE_JOB) or "") else None


def _winner_paths(state) -> list[str]:
    """Return confirmed results in album order, including paths on unavailable volumes."""
    return list(dict.fromkeys(item["path"] for item in _result_winners(state, applied_only=True)))


@app.route("/api/watermark/templates")
def api_watermark_templates():
    """列出可用的水印模板及其子样式。"""
    from pic_selecter.watermark import list_templates
    return jsonify({"templates": list_templates()})


@app.route("/api/watermark/preview", methods=["POST"])
def api_watermark_preview():
    """Return real photo metadata, with a composite JPEG for legacy clients."""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    winners = _winner_paths(SESSION)
    if not winners:
        return jsonify({"error": "没有胜出照片可预览。"}), 400

    from pic_selecter.watermark import WatermarkConfig, render, parse_exif, parity_caption
    cfg_dict = request.get_json(silent=True) or {}
    cfg = WatermarkConfig.from_dict(cfg_dict)

    # 允许前端用 index 指定预览的是第几张（默认第 0 张）
    try:
        idx = int(cfg_dict.get("preview_index", 0))
    except (ValueError, TypeError):
        idx = 0
    idx = max(0, min(idx, len(winners) - 1))
    src = winners[idx]

    try:
        with image_io.open_image(src, max_side=780) as image:
            exif = parse_exif(image)
            if cfg_dict.get("metadata_only") is True:
                thumbnail = io.BytesIO()
                image.convert("RGB").save(thumbnail, "JPEG", quality=84)
        if cfg_dict.get("metadata_only") is not True:
            data = render(src, cfg, preview_max_side=1400)
    except Exception as e:
        logger.exception("watermark preview failed")
        return jsonify({"error": f"{type(e).__name__}: {e}"}), 500

    camera, params = parity_caption(exif)
    result = {
        "source_path": src,
        "source_name": Path(src).name,
        "total_winners": len(winners),
        "preview_index": idx,
        "camera_caption": camera,
        "parameters_caption": params,
        "exif": {
            "make": exif.make,
            "model": exif.model,
            "lens": exif.lens,
            "focal_length": exif.focal_length,
            "f_number": exif.f_number,
            "exposure": exif.exposure,
            "iso": exif.iso,
            "datetime": exif.datetime_str,
        },
    }
    import base64
    if cfg_dict.get("metadata_only") is True:
        result["thumbnail_b64"] = base64.b64encode(thumbnail.getvalue()).decode("ascii")
    else:
        result.update(image_b64=base64.b64encode(data).decode("ascii"), size_kb=round(len(data) / 1024, 1))
    return jsonify(result)


def _run_watermark_job(job: WatermarkJobState, src_paths: list[str], dst: Path, cfg) -> None:
    from pic_selecter.watermark import batch_export

    def _progress(done: int, total: int, name: str):
        job.done = done
        job.total = total
        job.current = name

    def _cancel():
        return job.cancel_requested

    try:
        result = batch_export(src_paths, dst, cfg, progress_cb=_progress,
                              cancel_check=_cancel, create_destination=False)
        job.ok = result["ok"]
        job.failed = result["failed"]
        job.finished_at = time.time()
        if job.cancel_requested and job.done < job.total:
            job.status = "cancelled"
        elif not job.ok and job.failed:
            job.status = "error"
        else:
            job.status = "done"
        logger.info(
            f"watermark: 完成 ok={result['ok']} failed={len(result['failed'])} "
            f"out={dst}"
        )
    except Exception as e:
        logger.exception("watermark batch error")
        job.status = "error"
        job.error = f"{type(e).__name__}: {e}"
        job.finished_at = time.time()


@app.route("/api/watermark/start", methods=["POST"])
def api_watermark_start():
    """启动批量导出。"""
    SESSION = _task_view("SESSION", globals()["SESSION"])
    global WATERMARK_JOB
    if SESSION is None:
        return jsonify({"error": "尚未打开任务，请先从任务列表选择要处理的任务。"}), 400
    winners = _winner_paths(SESSION)
    if not winners:
        return jsonify({"error": "没有胜出照片可导出。"}), 400

    from pic_selecter.watermark import WatermarkConfig
    cfg_dict = request.get_json(silent=True) or {}
    cfg = WatermarkConfig.from_dict(cfg_dict)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    with _WATERMARK_LOCK:
        if WATERMARK_JOB and WATERMARK_JOB.status == "running":
            return jsonify(error="已有水印导出正在运行，请等待完成后再开始。"), 409
        root = _result_directory(SESSION)
        if not root.is_dir():
            return jsonify(error="结果目录暂不可用，请检查磁盘连接。"), 409
        if root == Path(SESSION.folder):
            try:
                root = pic_dir(SESSION.folder).parent / "水印导出"
                root.mkdir(exist_ok=True)
            except OSError:
                return jsonify(error="无法创建水印导出目录，请检查磁盘连接、写入权限和剩余空间。"), 409
        out_dir = root / f"watermarked_{stamp}"
        number = 2
        while True:
            try:
                out_dir.mkdir()
                break
            except FileExistsError:
                out_dir = root / f"watermarked_{stamp}-{number}"
                number += 1
            except OSError as exc:
                logger.warning("cannot create watermark output directory: %s", exc)
                return jsonify(error="无法创建水印导出目录，请检查磁盘连接、写入权限和剩余空间。"), 409

        job = WATERMARK_JOB = WatermarkJobState(task_id=getattr(g, "task_id", ACTIVE_JOB) or "",
                                                status="running", total=len(winners),
                                                out_dir=str(out_dir), started_at=time.time())
        threading.Thread(target=_run_watermark_job, args=(job, winners, out_dir, cfg), daemon=True).start()
    return jsonify({"ok": True, "total": len(winners), "out_dir": str(out_dir)})


@app.route("/api/watermark/status")
def api_watermark_status():
    j = _visible_watermark_job()
    if j is None:
        return jsonify({"status": "idle"})
    return jsonify({
        "status": j.status,
        "done": j.done,
        "total": j.total,
        "current": j.current,
        "out_dir": j.out_dir,
        "ok": j.ok,
        "failed_count": len(j.failed),
        "failed_sample": [
            {"name": n, "reason": r} for n, r in j.failed[:8]
        ],
        "error": j.error,
        "cancel_requested": j.cancel_requested,
        "elapsed": (j.finished_at or time.time()) - (j.started_at or time.time()),
    })


@app.route("/api/watermark/cancel", methods=["POST"])
def api_watermark_cancel():
    job = _visible_watermark_job()
    if job is None or job.status != "running":
        return jsonify({"ok": False, "error": "当前任务没有正在运行的水印导出。"}), 400
    with _WATERMARK_LOCK:
        job.cancel_requested = True
    return jsonify({"ok": True})


@app.route("/api/watermark/open_out_dir", methods=["POST"])
def api_watermark_open_out_dir():
    """打开水印输出目录。"""
    job = _visible_watermark_job()
    if job is None or not job.out_dir:
        return jsonify({"error": "当前任务没有可打开的水印导出目录。"}), 400
    target = Path(job.out_dir)
    if not target.exists():
        return jsonify({"error": "目录不存在"}), 400
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        elif sys.platform == "win32":
            os.startfile(str(target))  # type: ignore
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ---------------- 入口 ----------------

def _configure_memory_allocator():
    # macOS 会缓存已释放的大块内存；启动时关闭保留，空闲回收才能体现在系统占用中。
    if sys.platform == "darwin" and os.environ.get("MallocLargeCache") != "0":
        env = dict(os.environ, MallocLargeCache="0")
        os.execve(sys.executable, [sys.executable, *sys.argv], env)


def main():
    parser = argparse.ArgumentParser(description="本地照片擂台选片工具")
    parser.add_argument("--port", type=int, default=5073)
    parser.add_argument("--host", default="127.0.0.1",
                        help="监听地址；默认 127.0.0.1（仅本机）。"
                             "传 0.0.0.0 会暴露到局域网，慎用。")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--runtime", choices=["auto", "cpu", "gpu"], default="auto")
    args = parser.parse_args()
    app.config["LOCAL_PORT"] = args.port

    _apply_runtime_selection(args.runtime)
    setup_logger(None)
    load_jobs_registry()
    url = f"http://localhost:{args.port}"
    print(f"\n启动于 {url}")
    print(f"运行时设备偏好: {args.runtime}")
    if SCRIPT_TOKEN:
        print(f"（脚本访问 token 已启用：X-Token: {SCRIPT_TOKEN[:8]}...）")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    # 只绑本机回环：README 承诺"仅绑定 127.0.0.1"，这里兑现它。
    # 2.0桌面壳固定连接127.0.0.1:5058，并验证版本身份。
    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    _configure_memory_allocator()
    main()
